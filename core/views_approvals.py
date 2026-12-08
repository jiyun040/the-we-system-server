import base64
import binascii
import json
import uuid
from datetime import timedelta

from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.http import HttpResponse, JsonResponse
from django.utils import timezone

from .api import ApiError, endpoint, parse_json, require_fields
from .models import (
    ApprovalAttachment,
    ApprovalDocument,
    ApprovalFormTemplate,
    ApprovalHistory,
    ApprovalNotification,
    ApprovalStep,
    PortalSetting,
    User,
)
from .parsing import parse_iso_date
from .serializers import document_data, form_data
from .views_push import notify_users


def document_queryset():
    return ApprovalDocument.objects.select_related(
        "drafter", "drafter__department", "form_template"
    ).prefetch_related("steps", "histories", "attachments")


def frequent_forms_for_user(user):
    if user is None:
        return []
    return list(
        ApprovalFormTemplate.objects.filter(
            is_enabled=True,
            documents__drafter=user,
        )
        .annotate(
            user_recent_count=Count(
                "documents",
                filter=Q(documents__drafter=user),
            )
        )
        .order_by("-user_recent_count", "name")
    )


def can_read(user, document):
    if user.is_staff:
        return True
    if document.drafter_id == user.id:
        return True
    # ``document_queryset`` prefetches steps for bootstrap.  Calling
    # ``filter(...).exists()`` here bypasses that cache and runs one query per
    # document, which becomes very noticeable as the approval history grows.
    prefetched_steps = getattr(document, "_prefetched_objects_cache", {}).get("steps")
    if prefetched_steps is not None:
        if any(step.approver_id == user.id for step in prefetched_steps):
            return True
    elif document.steps.filter(approver=user).exists():
        return True
    department = user.department.name if user.department else ""
    if document.department_visible and department == document.department_name:
        return True
    labels = {user.username, user.display_name, department}
    audience = set(document.receivers + document.references + document.viewers)
    return bool(labels & audience)


def _json_string_patterns(value):
    return {json.dumps(value, ensure_ascii=False), json.dumps(value)}


def readable_documents_q(user):
    if user.is_staff:
        return None
    department = user.department.name if user.department else ""
    condition = Q(drafter_id=user.id) | Q(
        Exists(ApprovalStep.objects.filter(document=OuterRef("pk"), approver_id=user.id))
    )
    condition |= Q(department_visible=True, department_name=department)
    for label in {user.username, user.display_name, department}:
        for pattern in _json_string_patterns(label):
            for field in ("receivers", "references", "viewers"):
                condition |= Q(**{f"{field}__icontains": pattern})
    return condition


def history(document, actor, description, category="결재문서 변경"):
    return ApprovalHistory.objects.create(
        public_id=f"HIS-{uuid.uuid4().hex[:16].upper()}",
        document=document,
        category=category,
        actor=actor,
        actor_label=f"{actor.display_name} {actor.position}".strip(),
        description=description,
        snapshot=document.title,
    )


def next_public_id(prefix="APR"):
    today = timezone.localdate()
    base = f"{prefix}-{today:%y%m}-"
    latest = ApprovalDocument.objects.filter(public_id__startswith=base).order_by("public_id").last()
    try:
        number = int(latest.public_id.rsplit("-", 1)[-1]) + 1 if latest else 1
    except ValueError:
        number = ApprovalDocument.objects.filter(public_id__startswith=base).count() + 1
    while ApprovalDocument.objects.filter(public_id=f"{base}{number:03d}").exists():
        number += 1
    return f"{base}{number:03d}"


def validate_attachments(items):
    if not isinstance(items, list):
        raise ApiError("attachments는 배열이어야 합니다.", fields={"attachments": "잘못된 형식입니다."})
    cleaned = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ApiError("첨부파일 형식을 확인해 주세요.")
        name = str(item.get("name") or "").strip()
        encoded = str(item.get("base64Data") or "")
        if not name:
            raise ApiError("첨부파일 이름이 필요합니다.", fields={f"attachments.{index}.name": "필수 항목입니다."})
        if len(encoded) > 14_000_000:
            raise ApiError("첨부파일은 개별 10MB 이하만 등록할 수 있습니다.", status=413, code="file_too_large")
        try:
            if encoded:
                base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ApiError("첨부파일 데이터가 올바른 Base64가 아닙니다.") from exc
        cleaned.append({
            "name": name,
            "mime_type": str(item.get("mimeType") or "application/octet-stream"),
            "base64_data": encoded,
        })
    return cleaned


def replace_attachments(document, items):
    cleaned = validate_attachments(items)
    document.attachments.all().delete()
    ApprovalAttachment.objects.bulk_create(
        [ApprovalAttachment(document=document, **item) for item in cleaned]
    )


def replace_steps(document, supplied, drafter):
    document.steps.all().delete()
    if not supplied:
        approver = User.objects.filter(is_active=True).exclude(pk=drafter.pk).filter(
            Q(username="ceo") | Q(position__contains="대표")
        ).first()
        if approver is None:
            approver = User.objects.filter(is_active=True, is_staff=True).exclude(pk=drafter.pk).first()
        if approver is None and not drafter.is_staff:
            approver = User.objects.filter(is_active=True).exclude(pk=drafter.pk).first()
        supplied = [{
            "name": drafter.display_name,
            "department": drafter.department.name if drafter.department else "",
            "type": "신청",
            "role": drafter.position,
            "status": "완료",
            "approverId": drafter.username,
        }]
        if approver:
            supplied.append({
                "name": approver.display_name,
                "department": approver.department.name if approver.department else "",
                "type": "승인",
                "role": approver.position,
                "status": "결재 예정",
                "approverId": approver.username,
            })
    rows = []
    for index, item in enumerate(supplied):
        if not isinstance(item, dict):
            raise ApiError("결재선 형식을 확인해 주세요.")
        approver_id = str(item.get("approverId") or "")
        approver = User.objects.filter(username=approver_id).first() if approver_id else None
        rows.append(ApprovalStep(
            document=document,
            order=index,
            approver=approver,
            name=str(item.get("name") or (approver.display_name if approver else "")),
            department=str(item.get("department") or (approver.department.name if approver and approver.department else "")),
            step_type=str(item.get("type") or "결재"),
            role=str(item.get("role") or (approver.position if approver else "")),
            status=str(item.get("status") or ("완료" if index == 0 else "예정")),
            delegated_by=str(item.get("delegatedBy") or ""),
            requires_original_approval=bool(item.get("requiresOriginalApproval", False)),
        ))
    ApprovalStep.objects.bulk_create(rows)


def set_progress(document):
    steps = list(document.steps.all())
    document.progress = round(sum(step.status == "완료" for step in steps) / len(steps) * 100) if steps else 0


@endpoint(["PATCH"], dev_fallback=True)
def material_photos(request, document_id):
    with transaction.atomic():
        document = ApprovalDocument.objects.select_for_update().filter(public_id=document_id).first()
        if document is None:
            raise ApiError("결재 문서를 찾을 수 없습니다.", status=404, code="not_found")
        if document.form_name != "자재구매신청서" or document.status not in (ApprovalDocument.Status.APPROVED, ApprovalDocument.Status.PENDING) or document.form_fields.get("_materialApprovalStage") not in (None, "awaiting_photos"):
            raise ApiError("사진을 수정할 수 없는 단계입니다.", status=409, code="invalid_state")
        if document.drafter_id != request.api_user.id and not request.api_user.is_staff:
            raise ApiError("사진을 수정할 권한이 없습니다.", status=403, code="permission_denied")
        data = parse_json(request)
        if not data or set(data) - {"materialPhotoBefore", "materialPhotoAfter"}:
            raise ApiError("사진 항목만 수정할 수 있습니다.")
        fields = dict(document.form_fields)
        for key, value in data.items():
            if not isinstance(value, str) or (value and not value.startswith("data:image/")) or len(value) > 2_100_000:
                raise ApiError("사진 데이터가 올바르지 않습니다.")
            fields[key] = value
        fields["_materialPhotoUpdated"] = "true"
        document.form_fields = fields
        document.save(update_fields=["form_fields", "updated_at"])
        history(document, request.api_user, "2차 승인용 자재 사진 변경")
    return JsonResponse(document_data(document_queryset().get(pk=document.pk)))


@endpoint(["POST"], dev_fallback=True)
def material_final_approval(request, document_id):
    with transaction.atomic():
        document = ApprovalDocument.objects.select_for_update().filter(public_id=document_id).first()
        if document is None:
            raise ApiError("결재 문서를 찾을 수 없습니다.", status=404, code="not_found")
        if document.form_name != "자재구매신청서" or document.status not in (ApprovalDocument.Status.PENDING, ApprovalDocument.Status.APPROVED) or document.form_fields.get("_materialApprovalStage") not in (None, "awaiting_photos"):
            raise ApiError("2차 승인을 요청할 수 없는 단계입니다.", status=409, code="invalid_state")
        if document.drafter_id != request.api_user.id and not request.api_user.is_staff:
            raise ApiError("2차 승인을 요청할 권한이 없습니다.", status=403, code="permission_denied")
        if not document.form_fields.get("materialPhotoAfter") or document.form_fields.get("_materialPhotoUpdated") != "true":
            raise ApiError("반입 후 사진을 새로 등록해 주세요.")
        last = document.steps.order_by("order").last()
        if last is None or last.order == 0:
            raise ApiError("최종 승인자를 찾을 수 없습니다.", status=409, code="invalid_state")
        if document.steps.filter(status__in=["진행중", "결재 예정", "예정"]).exists():
            raise ApiError("1차 결재가 모두 완료되지 않았습니다.", status=409, code="invalid_state")
        step = ApprovalStep.objects.create(
            document=document, order=last.order + 1, approver=last.approver,
            name=last.name, department=last.department, step_type="최종승인",
            role=last.role, status="진행중",
        )
        fields = dict(document.form_fields)
        fields["_materialApprovalStage"] = "second_pending"
        document.form_fields = fields
        document.status = ApprovalDocument.Status.PENDING
        set_progress(document)
        document.save(update_fields=["form_fields", "status", "progress", "updated_at"])
        history(document, request.api_user, "2차 최종승인 요청")
        if step.approver_id:
            notify_users([step.approver_id], "새 결재 요청", "자재구매신청서 2차 최종승인을 확인해 주세요.")
    return JsonResponse(document_data(document_queryset().get(pk=document.pk)))


@endpoint(["GET"], auth=False, dev_fallback=True)
def dashboard(request):
    user = request.api_user
    forms = frequent_forms_for_user(user)
    if user is None:
        return JsonResponse({
            "pendingCount": 0, "receivedCount": 0, "referenceCount": 0, "scheduledCount": 0,
            "frequentForms": [
                form_data(form, recent_count=form.user_recent_count)
                for form in forms
            ],
            "processingDocuments": [], "waitingDocuments": [],
        })
    documents = list(document_queryset().exclude(status=ApprovalDocument.Status.DRAFT))
    readable = [doc for doc in documents if can_read(user, doc)]
    waiting = []
    processing = []
    for doc in readable:
        active = next((step for step in doc.steps.all() if step.status == "진행중"), None)
        if active and (active.approver_id == user.id or active.name == user.display_name):
            waiting.append(doc)
        else:
            processing.append(doc)
    labels = {user.username, user.display_name}
    reference_count = sum(bool(labels & set(doc.references)) for doc in readable)
    scheduled_count = sum(
        any((step.approver_id == user.id or step.name == user.display_name) and step.status == "예정" for step in doc.steps.all())
        for doc in readable
    )
    return JsonResponse({
        "pendingCount": len(waiting),
        "receivedCount": sum(doc.received_request for doc in readable),
        "referenceCount": reference_count,
        "scheduledCount": scheduled_count,
        "frequentForms": [
            form_data(form, recent_count=form.user_recent_count)
            for form in forms
        ],
        "processingDocuments": [document_data(doc) for doc in processing],
        "waitingDocuments": [document_data(doc) for doc in waiting],
    })


@endpoint(["GET", "POST"], dev_fallback=True)
def documents(request):
    user = request.api_user
    if request.method == "GET":
        status = request.GET.get("status")
        queryset = document_queryset()
        if status:
            queryset = queryset.filter(status=status)
        rows = [document_data(doc) for doc in queryset if can_read(user, doc)]
        return JsonResponse({"documents": rows})

    data = parse_json(request)
    require_fields(data, ["formId", "title"])
    form = ApprovalFormTemplate.objects.filter(slug=data["formId"], is_enabled=True).first()
    if form is None:
        raise ApiError("사용 가능한 양식을 찾을 수 없습니다.", status=404, code="form_not_found")
    today = timezone.localdate()
    public_id = next_public_id("DRAFT")
    with transaction.atomic():
        document = ApprovalDocument.objects.create(
            public_id=public_id,
            title=str(data["title"]).strip(),
            drafter=user,
            department_name=user.department.name if user.department else "",
            form_template=form,
            form_name=form.name,
            drafted_at=parse_iso_date(
                data.get("draftedAt"), "draftedAt", default=today
            ),
            due_date=parse_iso_date(data.get("dueDate"), "dueDate", default=today),
            effective_date=parse_iso_date(
                data.get("effectiveDate"), "effectiveDate", default=today
            ),
            document_no="임시저장",
            cooperation_department=form.cooperation_department,
            agreement=form.agreement,
            content=str(data.get("content") or form.default_content),
            urgent=bool(data.get("urgent", False)),
            department_visible=False,
            receivers=data.get("receivers", form.receivers),
            references=data.get("references", form.references),
            viewers=data.get("viewers", form.viewers),
            public_receivers=data.get("publicReceivers", form.public_receivers),
            linked_documents=data.get("linkedDocuments", []),
            document_layout=str(data.get("documentLayout") or form.document_layout),
            form_fields=data.get("formFields", {}),
            line_items=data.get("lineItems", []),
        )
        replace_steps(document, data.get("steps"), user)
        replace_attachments(document, data.get("attachments", []))
        history(document, user, "새 기안 문서를 임시 저장")
    return JsonResponse(document_data(document_queryset().get(pk=document.pk)), status=201)


@endpoint(["GET", "PATCH", "DELETE"], dev_fallback=True)
def document_detail(request, document_id):
    document = document_queryset().filter(public_id=document_id).first()
    if document is None:
        raise ApiError("결재 문서를 찾을 수 없습니다.", status=404, code="not_found")
    if not can_read(request.api_user, document):
        raise ApiError("문서를 열람할 권한이 없습니다.", status=403, code="permission_denied")
    if request.method == "GET":
        return JsonResponse(document_data(document))
    if request.method == "DELETE":
        if document.status != ApprovalDocument.Status.DRAFT:
            raise ApiError("임시 저장 문서만 삭제할 수 있습니다.", status=409, code="invalid_state")
        if document.drafter_id != request.api_user.id and not request.api_user.is_staff:
            raise ApiError("문서를 삭제할 권한이 없습니다.", status=403, code="permission_denied")
        document.delete()
        return HttpResponse(status=204)
    if not document.can_edit or (document.drafter_id != request.api_user.id and not request.api_user.is_staff):
        raise ApiError("문서를 수정할 수 없습니다.", status=409, code="invalid_state")
    data = parse_json(request)
    simple_fields = {
        "title": "title", "content": "content", "urgent": "urgent",
        "receivers": "receivers",
        "references": "references", "viewers": "viewers",
        "publicReceivers": "public_receivers", "linkedDocuments": "linked_documents",
        "formFields": "form_fields", "lineItems": "line_items",
    }
    updated = []
    for external, internal in simple_fields.items():
        if external in data:
            setattr(document, internal, data[external])
            updated.append(internal)
    if document.department_visible:
        document.department_visible = False
        updated.append("department_visible")
    for external, internal in (("draftedAt", "drafted_at"), ("dueDate", "due_date"), ("effectiveDate", "effective_date")):
        if external in data:
            setattr(document, internal, parse_iso_date(data[external], external))
            updated.append(internal)
    with transaction.atomic():
        if updated:
            document.save(update_fields=updated + ["updated_at"])
        if "attachments" in data:
            replace_attachments(document, data["attachments"])
        if "steps" in data:
            replace_steps(document, data["steps"], document.drafter)
        history(document, request.api_user, "기안 문서 수정")
    return JsonResponse(document_data(document_queryset().get(pk=document.pk)))


@endpoint(["POST"], dev_fallback=True)
def submit_document(request, document_id):
    data = parse_json(request)
    with transaction.atomic():
        document = ApprovalDocument.objects.select_for_update().filter(public_id=document_id).first()
        if document is None:
            raise ApiError("결재 문서를 찾을 수 없습니다.", status=404, code="not_found")
        if document.drafter_id != request.api_user.id and not request.api_user.is_staff:
            raise ApiError("문서를 상신할 권한이 없습니다.", status=403, code="permission_denied")
        if document.status != ApprovalDocument.Status.DRAFT:
            raise ApiError("작성 중인 문서만 상신할 수 있습니다.", status=409, code="invalid_state")
        steps = list(document.steps.select_for_update().order_by("order"))
        for index, step in enumerate(steps):
            if index == 0:
                step.status = "완료"
                step.approved_at = step.approved_at or timezone.now()
            elif index == 1:
                step.status = "진행중"
                step.approved_at = None
            else:
                step.status = "결재 예정"
                step.approved_at = None
            step.save(update_fields=["status", "approved_at"])
        next_step = steps[1] if len(steps) > 1 else None
        if next_step:
            document.status = ApprovalDocument.Status.PENDING
        else:
            document.status = ApprovalDocument.Status.APPROVED
        document.public_id = next_public_id("APR")
        document.document_no = document.public_id
        document.received_request = True
        document.can_cancel = document.status != ApprovalDocument.Status.APPROVED
        document.can_edit = False
        document.due_date = parse_iso_date(
            data.get("dueDate"),
            "dueDate",
            default=timezone.localdate() + timedelta(days=3),
        )
        document.effective_date = parse_iso_date(
            data.get("effectiveDate"),
            "effectiveDate",
            default=document.due_date,
        )
        set_progress(document)
        document.save()
        history(document, request.api_user, "결재 요청 상신")
        if next_step and next_step.approver_id:
            _, created = ApprovalNotification.objects.get_or_create(
                document=document,
                approval_step=next_step,
                recipient_id=next_step.approver_id,
                notification_type="approval_requested",
            )
            if created:
                notify_users([next_step.approver_id], "새 결재 요청", "앱에서 결재 문서를 확인해 주세요.")
    return JsonResponse(document_data(document_queryset().get(pk=document.pk)))


@endpoint(["POST"], dev_fallback=True)
def act_on_document(request, document_id, action):
    data = parse_json(request)
    reject = action == "reject" or str(data.get("action") or "") == "반려"
    decision_comment = str(
        data.get("rejectionReason") if reject else data.get("opinion") or ""
    ).strip()
    if reject and not decision_comment:
        raise ApiError("반려 사유를 입력해 주세요.", fields={"rejectionReason": "필수 항목입니다."})
    if len(decision_comment) > 200:
        raise ApiError("반려 사유는 200자 이하로 입력해 주세요." if reject else "의견은 200자 이하로 입력해 주세요.")
    with transaction.atomic():
        document = ApprovalDocument.objects.select_for_update().filter(public_id=document_id).first()
        if document is None:
            raise ApiError("결재 문서를 찾을 수 없습니다.", status=404, code="not_found")
        steps = list(document.steps.select_for_update().order_by("order"))
        active_index = next((index for index, step in enumerate(steps) if step.status == "진행중"), -1)
        if active_index < 0:
            raise ApiError("현재 처리할 결재 단계가 없습니다.", status=409, code="invalid_state")
        active = steps[active_index]
        setting = PortalSetting.load()
        admin_override = request.api_user.is_staff and setting.admin_document_access_enabled
        if not admin_override and active.approver_id != request.api_user.id and active.name != request.api_user.display_name:
            raise ApiError("현재 결재를 처리할 권한이 없습니다.", status=403, code="permission_denied")
        active.status = "반려" if reject else "완료"
        active.approved_at = timezone.now()
        active.save(update_fields=["status", "approved_at"])
        if reject:
            document.status = ApprovalDocument.Status.REJECTED
            document.can_edit = True
            document.can_cancel = False
        elif active_index + 1 < len(steps):
            following = steps[active_index + 1]
            following.status = "진행중"
            following.save(update_fields=["status"])
            document.status = ApprovalDocument.Status.PENDING
            document.can_cancel = False
        else:
            document.status = (
                ApprovalDocument.Status.PENDING
                if document.form_name == "자재구매신청서" and document.form_fields.get("_materialApprovalStage") != "second_pending"
                else ApprovalDocument.Status.APPROVED
            )
            document.can_cancel = False
            if document.form_name == "자재구매신청서":
                fields = dict(document.form_fields)
                fields["_materialApprovalStage"] = (
                    "complete" if fields.get("_materialApprovalStage") == "second_pending"
                    else "awaiting_photos"
                )
                if fields["_materialApprovalStage"] == "awaiting_photos":
                    fields["_materialPhotoUpdated"] = "false"
                document.form_fields = fields
        set_progress(document)
        document.save(update_fields=["status", "can_edit", "can_cancel", "progress", "form_fields", "updated_at"])
        verb = "반려" if reject else "승인"
        history(document, request.api_user, f"{verb}: {decision_comment}" if decision_comment else verb)
        recipients = [document.drafter_id]
        if not reject and active_index + 1 < len(steps) and steps[active_index + 1].approver_id:
            recipients.append(steps[active_index + 1].approver_id)
        # Record each event before enqueueing push delivery. The unique constraint
        # makes retries of the same document/step/recipient/type idempotent.
        notification_type = "approval_rejected" if reject else "approval_approved"
        if not reject and active_index == len(steps) - 1:
            admin_ids = list(
                User.objects.filter(username__iexact="admin", is_active=True).values_list("id", flat=True)
            )
            recipients.extend(admin_ids)
        unique_recipients = {recipient_id for recipient_id in recipients if recipient_id}
        new_recipients = []
        for recipient_id in unique_recipients:
            _, created = ApprovalNotification.objects.get_or_create(
                document=document,
                approval_step=active,
                recipient_id=recipient_id,
                notification_type=notification_type,
            )
            if created:
                new_recipients.append(recipient_id)
        notify_users(new_recipients, f"결재 {verb}", "앱에서 처리 결과를 확인해 주세요.")
    return JsonResponse(document_data(document_queryset().get(pk=document.pk)))


@endpoint(["POST"], dev_fallback=True)
def cancel_document(request, document_id):
    with transaction.atomic():
        document = ApprovalDocument.objects.select_for_update().filter(public_id=document_id).first()
        if document is None:
            raise ApiError("결재 문서를 찾을 수 없습니다.", status=404, code="not_found")
        if document.drafter_id != request.api_user.id and not request.api_user.is_staff:
            raise ApiError("상신을 취소할 권한이 없습니다.", status=403, code="permission_denied")
        if not document.can_cancel:
            raise ApiError("이미 결재가 진행되어 상신을 취소할 수 없습니다.", status=409, code="invalid_state")
        if document.steps.exclude(order=0).filter(status="완료").exists():
            raise ApiError("승인 완료 단계가 있어 취소할 수 없습니다.", status=409, code="invalid_state")
        document.status = ApprovalDocument.Status.DRAFT
        document.progress = 0
        document.received_request = False
        document.can_cancel = False
        document.can_edit = True
        document.document_no = "임시저장"
        document.steps.exclude(order=0).update(status="예정", approved_at=None)
        document.save()
        history(document, request.api_user, "상신 취소")
    return JsonResponse(document_data(document_queryset().get(pk=document.pk)))
