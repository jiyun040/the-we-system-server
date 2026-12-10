import base64
import logging
import os
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import timedelta

from django.http import HttpResponse, JsonResponse
from django.db.models import Q

from .api import ApiError, endpoint, parse_json, require_fields
from .models import BoardPost, Department, LeaveRequest, SharedCalendarEvent, SharedRoom, User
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


def board_data(post):
    return {
        "id": str(post.pk),
        "title": post.title,
        "content": post.content,
        "department": post.department.name if post.department else "",
        "authorId": post.author.username,
        "authorName": post.author.display_name,
        "attachments": post.attachments,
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
    raw_attachments = data.get("attachments") or []
    if not isinstance(raw_attachments, list) or len(raw_attachments) > 5:
        raise ApiError("첨부파일은 5개까지 등록할 수 있습니다.")
    attachments = []
    for item in raw_attachments:
        if not isinstance(item, dict):
            raise ApiError("첨부파일 형식을 확인해 주세요.")
        name = str(item.get("name") or "").strip()[:255]
        encoded = str(item.get("base64Data") or "")
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise ApiError("첨부파일을 읽을 수 없습니다.") from exc
        if not name or not decoded or len(decoded) > 10 * 1024 * 1024:
            raise ApiError("첨부파일은 각 10MB 이하로 등록해 주세요.")
        attachments.append({"name": name, "base64Data": encoded, "mimeType": str(item.get("mimeType") or "application/octet-stream")[:120]})
    fields = {"title": title, "content": content, "department": department, "attachments": attachments}
    if include_user_ids or "userIds" in data:
        raw_user_ids = data.get("userIds") or []
        if not isinstance(raw_user_ids, list):
            raise ApiError("userIds는 배열이어야 합니다.")
        fields["user_ids"] = [str(value).strip() for value in raw_user_ids if str(value).strip()]
    return fields


def board_can_view_all(user):
    return bool(user.is_staff or user.is_superuser or user.username == "ceo" or "대표" in (user.position or ""))


@endpoint(["GET", "POST"])
def board_posts(request):
    if request.method == "GET":
        rows = BoardPost.objects.select_related("author", "department", "room")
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
    post = BoardPost.objects.create(author=request.api_user, room=room, **board_fields(data, include_user_ids=True))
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
    post = BoardPost.objects.select_related("author", "department").filter(pk=post_id).first()
    if post is None:
        raise ApiError("게시글을 찾을 수 없습니다.", status=404, code="not_found")
    if request.method == "GET":
        return JsonResponse(board_data(post))
    if post.author_id != request.api_user.pk and not request.api_user.is_staff:
        raise ApiError("작성자만 게시글을 변경할 수 있습니다.", status=403, code="permission_denied")
    if request.method == "DELETE":
        post.delete()
        return HttpResponse(status=204)
    fields = board_fields(parse_json(request), include_user_ids=False)
    for key, value in fields.items():
        setattr(post, key, value)
    post.save()
    return JsonResponse(board_data(post))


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
