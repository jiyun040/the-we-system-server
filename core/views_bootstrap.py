from django.db.models import Prefetch
from django.db.models.functions import Length
from django.http import JsonResponse

from .api import endpoint
from .models import (
    ApprovalAttachment,
    ApprovalFormTemplate,
    Department,
    LeaveRequest,
    PortalSetting,
    User,
)
from .serializers import (
    document_summary_data,
    form_data,
    leave_data,
    notice_data,
    settings_data,
    user_data,
)
from .views_approvals import (
    can_read,
    document_queryset,
    frequent_forms_for_user,
    readable_documents_q,
)
from .views_leave import can_view_leave, viewable_leaves_q
from .views_notices import purge_expired_drafts_periodically, visible_notices

@endpoint(["GET"])
def bootstrap(request):
    purge_expired_drafts_periodically()
    user = request.api_user
    accounts = (
        User.objects.select_related("department")
        .filter(is_active=True)
        .exclude(username="admin")
        .order_by("first_name", "username")
    )
    forms = list(ApprovalFormTemplate.objects.all())
    frequent_forms = frequent_forms_for_user(user)
    # 첨부 본문(base64)은 DB에서 읽지도 않고 길이만 계산한다.
    summary_attachments = Prefetch(
        "attachments",
        queryset=ApprovalAttachment.objects.defer("base64_data").annotate(
            data_length=Length("base64_data")
        ),
    )
    document_rows = (
        document_queryset()
        .prefetch_related(None)
        .prefetch_related("steps", "histories", summary_attachments)
    )
    # 일반 계정은 관계있을 수 있는 문서만 DB에서 먼저 고르고, 최종 판단은 can_read로 한다.
    readable = readable_documents_q(user)
    if readable is not None:
        document_rows = document_rows.filter(readable)
    documents = [document for document in document_rows if can_read(user, document)]
    leaves = LeaveRequest.objects.select_related(
        "user", "user__department", "registered_by"
    )
    viewable = viewable_leaves_q(user)
    if viewable is not None:
        leaves = leaves.filter(viewable)
    leaves = [leave for leave in leaves if can_view_leave(user, leave)]
    setting = PortalSetting.load()
    departments = list(
        Department.objects.exclude(name="시스템관리")
        .order_by("sort_order", "name")
        .values_list("name", flat=True)
    )
    return JsonResponse(
        {
            "currentUser": user_data(user),
            "accounts": [user_data(account) for account in accounts],
            "departments": departments,
            "frequentForms": [
                form_data(form, recent_count=form.user_recent_count)
                for form in frequent_forms
            ],
            "formTemplates": [form_data(form) for form in forms],
            "disabledFormTemplateIds": [form.slug for form in forms if not form.is_enabled],
            "documents": [document_summary_data(document) for document in documents],
            "restrictedDocumentIds": [
                document.public_id for document in documents if not document.department_visible
            ],
            "leaveRequests": [leave_data(leave) for leave in leaves],
            "notices": [
                notice_data(notice)
                for notice in visible_notices(user)
            ],
            "acknowledgedLeaveRequestIds": [
                leave.public_id for leave in leaves if leave.acknowledged
            ],
            "acknowledgedLeaveRejectionIds": [
                leave.public_id
                for leave in leaves
                if user.username in (leave.rejection_acknowledged_by or [])
            ],
            "settings": settings_data(setting),
        }
    )
