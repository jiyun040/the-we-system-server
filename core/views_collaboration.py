import base64
import logging
import os
import shutil
from urllib.parse import quote
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import FileResponse, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.http import content_disposition_header

from .api import ApiError, endpoint, parse_json, require_fields
from .models import BoardAttachment, BoardAttachmentUpload, BoardPost, Department, LeaveRequest, SharedCalendarEvent, SharedRoom, User
from .parsing import parse_iso_date
from .views_leave import works_saturday
from .views_push import notify_users

logger = logging.getLogger(__name__)
_holiday_key_warned = False


@endpoint(["GET"])
def calendar_holidays(request):
    year = request.GET.get("year")
    month = request.GET.get("month")
    service_key = os.environ.get("DATA_GO_KR_SERVICE_KEY", "")
    if not service_key:
        global _holiday_key_warned
        if not _holiday_key_warned:
            logger.warning("DATA_GO_KR_SERVICE_KEY가 설정되지 않아 공휴일을 조회하지 않습니다")
            _holiday_key_warned = True
        return JsonResponse({"holidays": []})
    if not year or not month:
        return JsonResponse({"holidays": []})
    params = urllib.parse.urlencode({"serviceKey": service_key, "solYear": year, "solMonth": str(month).zfill(2), "numOfRows": 100, "pageNo": 1})
    try:
        with urllib.request.urlopen("https://apis.data.go.kr/B090041/openapi/service/SpcdeInfoService/getRestDeInfo?" + params, timeout=5) as response:
            root = ET.fromstring(response.read())
        result_code = root.findtext(".//resultCode") or root.findtext(".//returnReasonCode")
        if result_code not in (None, "00"):
            logger.warning("공휴일 API 오류 응답(%s년 %s월): %s", year, month, result_code)
        holidays = []
        for item in root.findall(".//item"):
            if item.findtext("isHoliday") == "Y":
                holidays.append({"date": item.findtext("locdate", ""), "name": item.findtext("dateName", "")})
        return JsonResponse({"holidays": holidays})
    except Exception as error:
        # URL에 서비스 키가 포함되므로 예외 메시지 대신 예외 종류만 남긴다.
        logger.warning("공휴일 API 조회 실패(%s년 %s월): %s", year, month, type(error).__name__)
        return JsonResponse({"holidays": []})

def calendar_data(event):
    return {
        "id": str(event.pk),
        "date": event.event_date.isoformat(),
        "title": event.title,
        "time": event.time,
        "place": event.place,
        "colorKey": event.color_key,
        "authorId": event.author.username,
        "authorName": event.author.display_name,
        "kind": "schedule",
    }


def can_manage_calendar_event(user, event):
    return (
        event.author_id == user.pk
        or user.is_staff
        or user.is_superuser
        or user.username == "admin"
    )


def leave_calendar_dates(leave):
    """Return the workdays shown for an approved leave on the shared calendar."""
    field_team = works_saturday(leave.user)
    dates = []
    current = leave.start_date
    while current <= leave.end_date:
        if current.weekday() < 5 or (field_team and current.weekday() == 5):
            dates.append(current.isoformat())
        current += timedelta(days=1)
    return dates


@endpoint(["GET", "POST"])
def calendar_events(request):
    if request.method == "GET":
        events = [calendar_data(event) for event in SharedCalendarEvent.objects.select_related("author")]
        for leave in LeaveRequest.objects.select_related("user", "user__department").filter(status=LeaveRequest.Status.APPROVED):
            visible_dates = leave_calendar_dates(leave)
            if not visible_dates:
                continue
            events.append({
                "id": f"leave-{leave.public_id}",
                "date": leave.start_date.isoformat(),
                "endDate": leave.end_date.isoformat(),
                "visibleDates": visible_dates,
                "title": f"{leave.user.display_name} {leave.leave_type}",
                "time": "",
                "place": "",
                "colorKey": "pink",
                "authorId": leave.user.username,
                "authorName": leave.user.display_name,
                "kind": "leave",
            })
        return JsonResponse({"events": events})
    data = parse_json(request)
    require_fields(data, ["title", "date"])
    title = str(data["title"]).strip()
    if len(title) > 200:
        raise ApiError("일정 이름은 200자 이하로 입력해 주세요.")
    event = SharedCalendarEvent.objects.create(
        title=title,
        event_date=parse_iso_date(data["date"], "date"),
        time=str(data.get("time") or "09:00")[:5],
        place=str(data.get("place") or "")[:200],
        color_key=str(data.get("colorKey") or "blue")[:20],
        author=request.api_user,
    )
    return JsonResponse(calendar_data(event), status=201)


@endpoint(["PATCH", "DELETE"])
def calendar_event_detail(request, event_id):
    event = SharedCalendarEvent.objects.filter(pk=event_id).first()
    if event is None:
        raise ApiError("일정을 찾을 수 없습니다.", status=404, code="not_found")
    if not can_manage_calendar_event(request.api_user, event):
        raise ApiError("작성자 또는 관리자만 일정을 수정할 수 있습니다.", status=403, code="permission_denied")
    if request.method == "DELETE":
        event.delete()
        return HttpResponse(status=204)
    data = parse_json(request)
    if "title" in data:
        event.title = str(data["title"]).strip()[:200]
        if not event.title:
            raise ApiError("일정 이름을 입력해 주세요.")
    if "date" in data:
        event.event_date = parse_iso_date(data["date"], "date")
    if "time" in data:
        event.time = str(data["time"])[:5]
    if "place" in data:
        event.place = str(data["place"])[:200]
    if "colorKey" in data:
        event.color_key = str(data["colorKey"])[:20]
    event.save()
    return JsonResponse(calendar_data(event))


BOARD_ATTACHMENT_MAX_COUNT = 10
# 한 번에 올리는 multipart 업로드(이전 앱 버전용)의 최대 크기
BOARD_MULTIPART_MAX_BYTES = 100 * 1024 * 1024
BOARD_UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
BOARD_UPLOAD_CHUNK_MAX_BYTES = 16 * 1024 * 1024
BOARD_UPLOAD_STALE_AFTER = timedelta(hours=24)
BOARD_DOWNLOAD_LINK_MAX_AGE = 300
BOARD_DOWNLOAD_SALT = "board-attachment-download"
LEGACY_BOARD_ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024


def board_attachment_data(attachment):
    return {
        "id": str(attachment.pk),
        "name": attachment.name,
        "mimeType": attachment.mime_type,
        "size": attachment.size,
    }


def board_posts_with_attachments(queryset):
    return queryset.prefetch_related(
        Prefetch("attachment_files", queryset=BoardAttachment.objects.order_by("id"))
    )


def board_data(post):
    return {
        "id": str(post.pk),
        "title": post.title,
        "content": post.content,
        "department": post.department.name if post.department else "",
        "authorId": post.author.username,
        "authorName": post.author.display_name,
        "attachments": [board_attachment_data(item) for item in post.attachment_files.all()],
        "createdAt": post.created_at.isoformat(),
        "updatedAt": post.updated_at.isoformat(),
        "roomId": post.room_id,
        "userIds": post.user_ids or [],
    }


def board_fields(data, include_user_ids=True):
    require_fields(data, ["title", "content"])
    title = str(data["title"]).strip()
    content = str(data["content"]).strip()
    if len(title) > 200:
        raise ApiError("제목은 200자 이하로 입력해 주세요.")
    department_name = str(data.get("department") or "").strip()
    department = Department.objects.filter(name=department_name).first() if department_name else None
    if department_name and department is None:
        raise ApiError("부서를 찾을 수 없습니다.")
    fields = {"title": title, "content": content, "department": department}
    if include_user_ids or "userIds" in data:
        raw_user_ids = data.get("userIds") or []
        if not isinstance(raw_user_ids, list):
            raise ApiError("userIds는 배열이어야 합니다.")
        fields["user_ids"] = [str(value).strip() for value in raw_user_ids if str(value).strip()]
    return fields


def legacy_board_attachments(data):
    """이전 앱이 JSON에 base64로 보낸 첨부를 읽는다.

    반환값: (새로 저장할 파일 목록, base64 없이 이름만 보낸 기존 첨부 이름 집합)
    """
    raw_attachments = data.get("attachments") or []
    if not isinstance(raw_attachments, list) or len(raw_attachments) > BOARD_ATTACHMENT_MAX_COUNT:
        raise ApiError(f"첨부파일은 {BOARD_ATTACHMENT_MAX_COUNT}개까지 등록할 수 있습니다.")
    new_files = []
    kept_names = set()
    for item in raw_attachments:
        if not isinstance(item, dict):
            raise ApiError("첨부파일 형식을 확인해 주세요.")
        name = str(item.get("name") or "").strip()[:255]
        encoded = str(item.get("base64Data") or "")
        if not encoded:
            if name:
                kept_names.add(name)
            continue
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise ApiError("첨부파일을 읽을 수 없습니다.") from exc
        if not name or not decoded or len(decoded) > LEGACY_BOARD_ATTACHMENT_MAX_BYTES:
            raise ApiError("첨부파일은 각 10MB 이하로 등록해 주세요.")
        mime_type = str(item.get("mimeType") or "application/octet-stream")[:120]
        new_files.append((name, mime_type, decoded))
    return new_files, kept_names


def save_board_attachment(post, name, mime_type, content):
    attachment = BoardAttachment(post=post, name=name, mime_type=mime_type, size=content.size)
    attachment.file.save(name, content, save=False)
    attachment.save()
    return attachment


def board_post_visible_to(user, post):
    if board_can_view_all(user):
        return True
    if post.room_id:
        room = post.room
        return room.creator_id == user.pk or room.members.filter(pk=user.pk).exists()
    return (
        post.author_id == user.pk
        or user.username in (post.user_ids or [])
        or post.department_id is None
        or post.department_id == user.department_id
    )


def board_can_view_all(user):
    return bool(user.is_staff or user.is_superuser or user.username == "ceo" or "대표" in (user.position or ""))


@endpoint(["GET", "POST"])
def board_posts(request):
    if request.method == "GET":
        rows = board_posts_with_attachments(
            BoardPost.objects.select_related("author", "department", "room")
        )
        room_id = request.GET.get("roomId")
        if room_id:
            room_query = SharedRoom.objects.filter(pk=room_id)
            if not board_can_view_all(request.api_user):
                room_query = room_query.filter(Q(members=request.api_user) | Q(creator=request.api_user))
            room = room_query.first()
            if room is None:
                raise ApiError("자료공유 방을 찾을 수 없습니다.", status=403)
            rows = rows.filter(room=room)
        elif not board_can_view_all(request.api_user):
            rows = rows.filter(room__isnull=True).filter(
                Q(author=request.api_user)
                | Q(user_ids__contains=[request.api_user.username])
                | Q(department=request.api_user.department)
                | Q(department__isnull=True)
            )
        department_name = str(request.GET.get("department") or "").strip()
        if department_name == "전체":
            rows = rows.filter(department__isnull=True)
        elif department_name:
            rows = rows.filter(department__name=department_name)
        return JsonResponse({"posts": [board_data(post) for post in rows]})
    data = parse_json(request)
    room = None
    if data.get("roomId"):
        room_query = SharedRoom.objects.filter(pk=data["roomId"])
        if not request.api_user.is_staff:
            room_query = room_query.filter(Q(members=request.api_user) | Q(creator=request.api_user))
        room = room_query.first()
        if room is None:
            raise ApiError("자료공유 방에 접근할 수 없습니다.", status=403)
    fields = board_fields(data, include_user_ids=True)
    legacy_files, _ = legacy_board_attachments(data)
    with transaction.atomic():
        post = BoardPost.objects.create(author=request.api_user, room=room, **fields)
        for name, mime_type, decoded in legacy_files:
            save_board_attachment(post, name, mime_type, ContentFile(decoded))
    if room is not None:
        recipients = set(room.members.values_list("id", flat=True))
        recipients.add(room.creator_id)
        recipients.discard(request.api_user.id)
        notify_users(
            recipients,
            "새 자료 공유",
            f"{request.api_user.display_name}님이 {room.name} 방에 자료를 공유했습니다.",
            route=f"/board?roomId={room.id}&postId={post.id}",
        )
    return JsonResponse(board_data(post), status=201)


@endpoint(["GET", "PATCH", "DELETE"])
def board_post_detail(request, post_id):
    post = board_posts_with_attachments(
        BoardPost.objects.select_related("author", "department", "room")
    ).filter(pk=post_id).first()
    if post is None:
        raise ApiError("게시글을 찾을 수 없습니다.", status=404, code="not_found")
    if request.method == "GET":
        if not board_post_visible_to(request.api_user, post):
            raise ApiError("게시글을 볼 권한이 없습니다.", status=403, code="permission_denied")
        return JsonResponse(board_data(post))
    if post.author_id != request.api_user.pk and not request.api_user.is_staff:
        raise ApiError("작성자만 게시글을 변경할 수 있습니다.", status=403, code="permission_denied")
    if request.method == "DELETE":
        post.delete()
        return HttpResponse(status=204)
    data = parse_json(request)
    fields = board_fields(data, include_user_ids=False)
    with transaction.atomic():
        for key, value in fields.items():
            setattr(post, key, value)
        post.save()
        if "attachments" in data:
            # 이전 앱 호환: 이름만 남긴 기존 첨부는 유지하고, 빠진 첨부는 지우고, base64는 새로 저장한다.
            legacy_files, kept_names = legacy_board_attachments(data)
            existing = list(post.attachment_files.all())
            kept_count = sum(1 for item in existing if item.name in kept_names)
            if kept_count + len(legacy_files) > BOARD_ATTACHMENT_MAX_COUNT:
                raise ApiError(f"첨부파일은 {BOARD_ATTACHMENT_MAX_COUNT}개까지 등록할 수 있습니다.")
            for item in existing:
                if item.name not in kept_names:
                    item.delete()
            for name, mime_type, decoded in legacy_files:
                save_board_attachment(post, name, mime_type, ContentFile(decoded))
    post = board_posts_with_attachments(
        BoardPost.objects.select_related("author", "department")
    ).get(pk=post.pk)
    return JsonResponse(board_data(post))


@endpoint(["POST"])
def board_post_attachments(request, post_id):
    post = BoardPost.objects.filter(pk=post_id).first()
    if post is None:
        raise ApiError("게시글을 찾을 수 없습니다.", status=404, code="not_found")
    if post.author_id != request.api_user.pk and not request.api_user.is_staff:
        raise ApiError("작성자만 첨부파일을 등록할 수 있습니다.", status=403, code="permission_denied")
    uploaded = request.FILES.get("file")
    if not uploaded:
        raise ApiError("첨부파일을 선택해 주세요.", fields={"file": "필수 항목입니다."})
    if uploaded.size <= 0 or uploaded.size > BOARD_MULTIPART_MAX_BYTES:
        raise ApiError("첨부파일은 각 100MB 이하로 등록해 주세요.")
    if post.attachment_files.count() >= BOARD_ATTACHMENT_MAX_COUNT:
        raise ApiError(f"첨부파일은 {BOARD_ATTACHMENT_MAX_COUNT}개까지 등록할 수 있습니다.")
    name = (str(request.POST.get("name") or uploaded.name or "").strip() or "첨부파일")[:255]
    mime_type = str(
        request.POST.get("mimeType") or uploaded.content_type or "application/octet-stream"
    )[:120]
    attachment = save_board_attachment(post, name, mime_type, uploaded)
    return JsonResponse(board_attachment_data(attachment), status=201)


@endpoint(["GET", "DELETE"])
def board_attachment_detail(request, attachment_id):
    attachment = BoardAttachment.objects.select_related("post", "post__room").filter(pk=attachment_id).first()
    if attachment is None or not board_post_visible_to(request.api_user, attachment.post):
        raise ApiError("첨부파일을 찾을 수 없습니다.", status=404, code="not_found")
    if request.method == "DELETE":
        if attachment.post.author_id != request.api_user.pk and not request.api_user.is_staff:
            raise ApiError("작성자만 첨부파일을 삭제할 수 있습니다.", status=403, code="permission_denied")
        attachment.delete()
        return HttpResponse(status=204)
    return board_attachment_file_response(attachment)


def board_attachment_file_response(attachment):
    accel_prefix = settings.PRIVATE_MEDIA_ACCEL_REDIRECT
    if accel_prefix:
        # 파일 전송은 nginx가 맡아서 큰 파일도 앱 서버 작업자를 오래 잡지 않는다.
        if not attachment.file.storage.exists(attachment.file.name):
            raise ApiError("첨부파일을 찾을 수 없습니다.", status=404, code="not_found")
        response = HttpResponse(content_type=attachment.mime_type)
        response["X-Accel-Redirect"] = accel_prefix.rstrip("/") + "/" + quote(attachment.file.name)
        response["Content-Disposition"] = content_disposition_header(True, attachment.name)
        return response
    try:
        source = attachment.file.open("rb")
    except FileNotFoundError as exc:
        raise ApiError("첨부파일을 찾을 수 없습니다.", status=404, code="not_found") from exc
    return FileResponse(
        source,
        as_attachment=True,
        filename=attachment.name,
        content_type=attachment.mime_type,
    )


@endpoint(["POST"])
def board_attachment_download_link(request, attachment_id):
    """브라우저가 앱 메모리를 거치지 않고 바로 받도록 5분짜리 다운로드 주소를 만든다."""
    attachment = BoardAttachment.objects.select_related("post", "post__room").filter(pk=attachment_id).first()
    if attachment is None or not board_post_visible_to(request.api_user, attachment.post):
        raise ApiError("첨부파일을 찾을 수 없습니다.", status=404, code="not_found")
    token = signing.dumps({"a": attachment.pk, "u": request.api_user.pk}, salt=BOARD_DOWNLOAD_SALT)
    return JsonResponse({
        "url": f"/board/attachments/{attachment.pk}/file?token={quote(token)}",
        "expiresIn": BOARD_DOWNLOAD_LINK_MAX_AGE,
    })


@endpoint(["GET"], auth=False)
def board_attachment_file(request, attachment_id):
    try:
        payload = signing.loads(
            request.GET.get("token") or "", salt=BOARD_DOWNLOAD_SALT, max_age=BOARD_DOWNLOAD_LINK_MAX_AGE
        )
    except signing.BadSignature as exc:
        raise ApiError("다운로드 주소가 만료되었습니다. 다시 시도해 주세요.", status=403, code="permission_denied") from exc
    if payload.get("a") != attachment_id:
        raise ApiError("다운로드 주소가 올바르지 않습니다.", status=403, code="permission_denied")
    user = User.objects.filter(pk=payload.get("u"), is_active=True).first()
    attachment = BoardAttachment.objects.select_related("post", "post__room").filter(pk=attachment_id).first()
    if user is None or attachment is None or not board_post_visible_to(user, attachment.post):
        raise ApiError("첨부파일을 찾을 수 없습니다.", status=404, code="not_found")
    return board_attachment_file_response(attachment)


def board_upload_for(request, upload_id):
    upload = BoardAttachmentUpload.objects.select_related("post").filter(pk=upload_id).first()
    if upload is None or upload.created_by_id != request.api_user.pk:
        raise ApiError("업로드 정보를 찾을 수 없습니다. 파일을 다시 올려 주세요.", status=404, code="not_found")
    return upload


def board_upload_data(upload):
    return {
        "uploadId": str(upload.pk),
        "received": upload.received,
        "size": upload.size,
        "chunkSize": BOARD_UPLOAD_CHUNK_BYTES,
    }


@endpoint(["POST"])
def board_post_uploads(request, post_id):
    """큰 첨부파일을 나눠 올리기 위한 업로드 세션을 만든다."""
    post = BoardPost.objects.filter(pk=post_id).first()
    if post is None:
        raise ApiError("게시글을 찾을 수 없습니다.", status=404, code="not_found")
    if post.author_id != request.api_user.pk and not request.api_user.is_staff:
        raise ApiError("작성자만 첨부파일을 등록할 수 있습니다.", status=403, code="permission_denied")
    data = parse_json(request)
    try:
        size = int(data.get("size") or 0)
    except (TypeError, ValueError) as exc:
        raise ApiError("파일 크기를 확인해 주세요.", fields={"size": "숫자여야 합니다."}) from exc
    if size <= 0:
        raise ApiError("빈 파일은 첨부할 수 없습니다.")
    if post.attachment_files.count() >= BOARD_ATTACHMENT_MAX_COUNT:
        raise ApiError(f"첨부파일은 {BOARD_ATTACHMENT_MAX_COUNT}개까지 등록할 수 있습니다.")
    # 끝내지 못하고 버려진 업로드 조각을 정리한다.
    for stale in BoardAttachmentUpload.objects.filter(updated_at__lt=timezone.now() - BOARD_UPLOAD_STALE_AFTER):
        stale.delete()
    upload = BoardAttachmentUpload.objects.create(
        post=post,
        created_by=request.api_user,
        name=(str(data.get("name") or "").strip() or "첨부파일")[:255],
        mime_type=str(data.get("mimeType") or "application/octet-stream")[:120],
        size=size,
    )
    return JsonResponse(board_upload_data(upload), status=201)


@endpoint(["PUT", "DELETE"])
def board_upload_detail(request, upload_id):
    upload = board_upload_for(request, upload_id)
    if request.method == "DELETE":
        upload.delete()
        return HttpResponse(status=204)
    try:
        offset = int(request.GET.get("offset", ""))
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError as exc:
        raise ApiError("offset과 Content-Length를 확인해 주세요.") from exc
    if length <= 0 or length > BOARD_UPLOAD_CHUNK_MAX_BYTES:
        raise ApiError("파일 조각 크기를 확인해 주세요.")
    if offset + length <= upload.received:
        # 응답을 받지 못해 다시 보낸 조각은 이미 받았으므로 건너뛴다.
        return JsonResponse(board_upload_data(upload))
    if offset != upload.received or offset + length > upload.size:
        payload = {"error": {"code": "upload_offset_mismatch", "message": "업로드 위치가 맞지 않습니다."}}
        payload.update(board_upload_data(upload))
        return JsonResponse(payload, status=409)
    storage = BoardAttachment._meta.get_field("file").storage
    part_path = storage.path(upload.part_name)
    os.makedirs(os.path.dirname(part_path), exist_ok=True)
    written = 0
    with open(part_path, "ab") as target:
        target.truncate(upload.received)
        while written < length:
            chunk = request.read(min(1024 * 1024, length - written))
            if not chunk:
                break
            target.write(chunk)
            written += len(chunk)
    if written != length:
        with open(part_path, "ab") as target:
            target.truncate(upload.received)
        raise ApiError("파일 조각을 끝까지 받지 못했습니다. 다시 시도해 주세요.")
    upload.received += written
    upload.save(update_fields=["received", "updated_at"])
    return JsonResponse(board_upload_data(upload))


@endpoint(["POST"])
def board_upload_complete(request, upload_id):
    upload = board_upload_for(request, upload_id)
    if upload.received != upload.size:
        raise ApiError("파일을 아직 다 받지 못했습니다. 다시 시도해 주세요.")
    post = upload.post
    if post.attachment_files.count() >= BOARD_ATTACHMENT_MAX_COUNT:
        upload.delete()
        raise ApiError(f"첨부파일은 {BOARD_ATTACHMENT_MAX_COUNT}개까지 등록할 수 있습니다.")
    storage = BoardAttachment._meta.get_field("file").storage
    attachment = BoardAttachment(post=post, name=upload.name, mime_type=upload.mime_type, size=upload.size)
    final_name = BoardAttachment._meta.get_field("file").generate_filename(attachment, upload.name)
    final_path = storage.path(final_name)
    os.makedirs(os.path.dirname(final_path), exist_ok=True)
    shutil.move(storage.path(upload.part_name), final_path)
    attachment.file.name = final_name
    attachment.save()
    upload.delete()
    return JsonResponse(board_attachment_data(attachment), status=201)


@endpoint(["GET", "POST"])
def board_rooms(request):
    if request.method == "GET":
        department_names = set(Department.objects.values_list("name", flat=True))
        if request.api_user.is_staff and request.GET.get("includeDepartments") == "true":
            rows = SharedRoom.objects.all()
        else:
            rows = SharedRoom.objects.exclude(
                name__in=department_names
            ).union(SharedRoom.objects.filter(name="경영지원팀"))
        can_access_all = bool(request.api_user.is_staff)
        accessible_ids = set(
            SharedRoom.objects.filter(
                Q(members=request.api_user) | Q(creator=request.api_user)
            ).values_list("id", flat=True)
        )
        return JsonResponse({"rooms": [{
            "id": room.id,
            "name": room.name,
            "canAccess": can_access_all or room.id in accessible_ids,
            "members": [{
                "id": member.username,
                "name": member.display_name,
                "department": member.department.name if member.department else "",
            } for member in room.members.select_related("department").all()],
        } for room in rows]})
    if not request.api_user.is_staff:
        raise ApiError("관리자만 자료공유 방을 만들 수 있습니다.", status=403)
    data = parse_json(request)
    name = str(data.get("name") or "").strip()
    if not name:
        raise ApiError("방 이름을 입력해 주세요.")
    member_ids = data.get("userIds") or []
    if data.get("departments"):
        member_ids = list(User.objects.filter(department__name__in=data["departments"], is_active=True).values_list("username", flat=True)) + list(member_ids)
    elif data.get("department"):
        member_ids = list(User.objects.filter(department__name=data["department"], is_active=True).values_list("username", flat=True))
    members = list(User.objects.filter(username__in=member_ids, is_active=True))
    if not members:
        raise ApiError("부서 또는 직원을 선택해 주세요.")
    room = SharedRoom.objects.create(name=name, creator=request.api_user)
    room.members.set(members)
    return JsonResponse({"id": room.id, "name": room.name}, status=201)

@endpoint(["PATCH", "DELETE"])
def board_room_detail(request, room_id):
    if not request.api_user.is_staff:
        raise ApiError("관리자만 자료공유 방을 관리할 수 있습니다.", status=403)
    room = SharedRoom.objects.filter(pk=room_id).first()
    if room is None:
        raise ApiError("자료공유 방을 찾을 수 없습니다.", status=404)
    if request.method == "DELETE":
        room.delete()
        return HttpResponse(status=204)
    data = parse_json(request)
    if "name" in data:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ApiError("방 이름을 입력해 주세요.")
        room.name = name[:100]
    if "department" in data or "departments" in data or "userIds" in data:
        departments = data.get("departments") or ([data["department"]] if data.get("department") else [])
        user_ids = data.get("userIds") or []
        if not isinstance(departments, list) or not isinstance(user_ids, list):
            raise ApiError("departments와 userIds는 배열이어야 합니다.")
        department_users = User.objects.filter(
            department__name__in=departments, is_active=True
        )
        room.members.set(
            User.objects.filter(
                Q(pk__in=department_users.values("pk")) | Q(username__in=user_ids),
                is_active=True,
            )
        )
    if "name" in data:
        room.save(update_fields=["name"])
    return JsonResponse({"id": room.id, "name": room.name})
