import hashlib
import secrets
import uuid
from datetime import date, timedelta

from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import AbstractUser, UserManager
from django.db import OperationalError, models
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone

from .storage import private_media_storage


def default_annual_leave_policy():
    return {"1": 15, "2": 15, "3": 16, "4": 16, "5": 17, "10": 19}


def default_enabled_apps():
    return ["approval", "attendance", "leave"]


def default_wide_document_categories():
    return ["지원", "회계", "근태", "협조"]


class EmailFreeUserManager(UserManager):
    use_in_migrations = False

    def _create_user_object(self, username, email, password, **extra_fields):
        if not username:
            raise ValueError("아이디는 필수입니다.")
        username = self.model.normalize_username(username)
        user = self.model(username=username, **extra_fields)
        user.password = make_password(password)
        return user


class Department(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.CharField(max_length=255, blank=True)
    sort_order = models.PositiveIntegerField(default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "name"]

    @classmethod
    def get_or_create_at_end(cls, name):
        existing = cls.objects.filter(name=name).first()
        if existing is not None:
            return existing, False
        current_max = cls.objects.aggregate(value=models.Max("sort_order"))["value"]
        return cls.objects.get_or_create(
            name=name,
            defaults={"sort_order": (current_max if current_max is not None else -1) + 1},
        )

    def __str__(self):
        return self.name


class User(AbstractUser):
    email = None
    objects = EmailFreeUserManager()
    department = models.ForeignKey(
        Department, null=True, blank=True, on_delete=models.PROTECT, related_name="members"
    )
    position = models.CharField(max_length=50, blank=True)
    affiliation = models.CharField(max_length=100, blank=True)
    hire_date = models.DateField(default=date.today, null=True, blank=True)
    admin_otp_hash = models.CharField(max_length=128, blank=True)
    annual_leave_days = models.DecimalField(
        max_digits=5,
        decimal_places=1,
        null=True,
        blank=True,
    )
    monthly_leave_days = models.DecimalField(
        max_digits=5,
        decimal_places=1,
        null=True,
        blank=True,
    )
    # 관리자가 직접 입력한 연차·월차가 적용되는 연도. 비어 있으면 자동 계산한다.
    annual_leave_year = models.PositiveSmallIntegerField(null=True, blank=True)
    monthly_leave_year = models.PositiveSmallIntegerField(null=True, blank=True)
    leave_balance_adjustment = models.DecimalField(
        max_digits=6,
        decimal_places=1,
        default=0,
    )
    retired_at = models.DateField(null=True, blank=True)
    retirement_reason = models.TextField(blank=True)

    @property
    def display_name(self):
        return self.get_full_name().strip() or self.username


class ApiToken(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="api_tokens")
    key_hash = models.CharField(max_length=64, unique=True)
    prefix = models.CharField(max_length=12, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def issue(cls, user, ttl_hours=168):
        raw = secrets.token_urlsafe(40)
        cls.objects.create(
            user=user,
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
            prefix=raw[:12],
            expires_at=timezone.now() + timedelta(hours=ttl_hours),
        )
        return raw

    @classmethod
    def resolve(cls, raw):
        if not raw:
            return None
        key_hash = hashlib.sha256(raw.encode()).hexdigest()
        token = cls.objects.select_related("user", "user__department").filter(
            key_hash=key_hash, expires_at__gt=timezone.now(), user__is_active=True
        ).first()
        if token:
            # Token activity is audit metadata.  SQLite may briefly be locked
            # while PDAM bulk sync runs; authentication must not fail for that.
            try:
                cls.objects.filter(pk=token.pk).update(last_used_at=timezone.now())
            except OperationalError:
                pass
        return token


class ApprovalFormTemplate(models.Model):
    slug = models.SlugField(max_length=80, unique=True)
    category = models.CharField(max_length=80)
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=255, blank=True)
    default_title = models.CharField(max_length=255)
    default_content = models.TextField(blank=True)
    receivers = models.JSONField(default=list, blank=True)
    references = models.JSONField(default=list, blank=True)
    viewers = models.JSONField(default=list, blank=True)
    public_receivers = models.JSONField(default=list, blank=True)
    cooperation_department = models.CharField(max_length=100, blank=True)
    agreement = models.CharField(max_length=255, blank=True)
    document_layout = models.CharField(max_length=30, default="basic")
    line_item_rows = models.PositiveSmallIntegerField(default=8)
    approval_lines = models.JSONField(default=list, blank=True)
    is_enabled = models.BooleanField(default=True)
    recent_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["category", "name"]


class ApprovalDocument(models.Model):
    class Status(models.TextChoices):
        DRAFT = "작성중", "작성중"
        PENDING = "결재대기", "결재대기"
        REVIEW = "검토중", "검토중"
        PROCESSING = "진행중", "진행중"
        APPROVED = "완료", "완료"
        REJECTED = "반려", "반려"
        CANCELED = "취소", "취소"

    public_id = models.CharField(max_length=40, unique=True, db_index=True)
    title = models.CharField(max_length=255)
    drafter = models.ForeignKey(User, on_delete=models.PROTECT, related_name="drafted_documents")
    department_name = models.CharField(max_length=100)
    form_template = models.ForeignKey(
        ApprovalFormTemplate, null=True, blank=True, on_delete=models.SET_NULL, related_name="documents"
    )
    form_name = models.CharField(max_length=120)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    drafted_at = models.DateField(default=date.today)
    due_date = models.DateField(default=date.today)
    progress = models.PositiveSmallIntegerField(default=0)
    document_no = models.CharField(max_length=60, blank=True)
    effective_date = models.DateField(default=date.today)
    cooperation_department = models.CharField(max_length=100, blank=True)
    agreement = models.CharField(max_length=255, blank=True)
    content = models.TextField(blank=True)
    urgent = models.BooleanField(default=False)
    received_request = models.BooleanField(default=False)
    can_cancel = models.BooleanField(default=False)
    can_reuse = models.BooleanField(default=True)
    can_edit = models.BooleanField(default=True)
    department_visible = models.BooleanField(default=False)
    receivers = models.JSONField(default=list, blank=True)
    references = models.JSONField(default=list, blank=True)
    viewers = models.JSONField(default=list, blank=True)
    public_receivers = models.JSONField(default=list, blank=True)
    linked_documents = models.JSONField(default=list, blank=True)
    document_layout = models.CharField(max_length=30, default="basic")
    form_fields = models.JSONField(default=dict, blank=True)
    line_items = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-drafted_at", "-created_at"]


class ApprovalStep(models.Model):
    document = models.ForeignKey(ApprovalDocument, on_delete=models.CASCADE, related_name="steps")
    order = models.PositiveSmallIntegerField()
    approver = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    name = models.CharField(max_length=100)
    department = models.CharField(max_length=100, blank=True)
    step_type = models.CharField(max_length=30, default="결재")
    role = models.CharField(max_length=50, blank=True)
    status = models.CharField(max_length=20, default="예정")
    approved_at = models.DateTimeField(null=True, blank=True)
    delegated_by = models.CharField(max_length=100, blank=True)
    requires_original_approval = models.BooleanField(default=False)

    class Meta:
        ordering = ["order"]
        constraints = [
            models.UniqueConstraint(fields=["document", "order"], name="unique_document_step_order")
        ]


class ApprovalHistory(models.Model):
    public_id = models.CharField(max_length=60, unique=True)
    document = models.ForeignKey(ApprovalDocument, on_delete=models.CASCADE, related_name="histories")
    category = models.CharField(max_length=80)
    occurred_at = models.DateTimeField(default=timezone.now)
    actor = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    actor_label = models.CharField(max_length=120)
    description = models.CharField(max_length=500)
    snapshot = models.TextField(blank=True)

    class Meta:
        ordering = ["-occurred_at", "-id"]


class ApprovalAttachment(models.Model):
    document = models.ForeignKey(ApprovalDocument, on_delete=models.CASCADE, related_name="attachments")
    name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=120, default="application/octet-stream")
    base64_data = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class LeaveRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "승인대기", "승인대기"
        APPROVED = "승인", "승인"
        REJECTED = "반려", "반려"
        CANCELED = "취소", "취소"

    public_id = models.CharField(max_length=40, unique=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="leave_requests")
    leave_type = models.CharField(max_length=50)
    start_date = models.DateField()
    end_date = models.DateField()
    days = models.DecimalField(max_digits=5, decimal_places=1)
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    ceo_status = models.CharField(max_length=20, default="진행중")
    approval_line = models.JSONField(default=list, blank=True)
    rejected_by = models.CharField(max_length=100, blank=True)
    rejection_reason = models.CharField(max_length=200, blank=True)
    direct_entry = models.BooleanField(default=False)
    registered_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="registered_leave_requests"
    )
    acknowledged = models.BooleanField(default=False)
    # 반려 알림을 확인해 대시보드에서 닫은 계정의 username 목록.
    rejection_acknowledged_by = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-start_date", "-created_at"]


class Notice(models.Model):
    title = models.CharField(max_length=200)
    content = models.TextField()
    author = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="notices",
    )
    is_pinned = models.BooleanField(default=False)
    is_draft = models.BooleanField(default=False)
    # 미개시 여부, 임시저장(is_draft)과 달리 자동 폐기 대상 아님
    is_published = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_pinned", "-created_at", "-id"]


class NoticeAttachment(models.Model):
    notice = models.ForeignKey(Notice, on_delete=models.CASCADE, related_name="attachments")
    name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=150, default="application/octet-stream")
    size = models.PositiveIntegerField()
    base64_data = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)


class SharedCalendarEvent(models.Model):
    title = models.CharField(max_length=200)
    event_date = models.DateField()
    time = models.CharField(max_length=5, default="09:00")
    place = models.CharField(max_length=200, blank=True)
    color_key = models.CharField(max_length=20, default="blue")
    author = models.ForeignKey(User, on_delete=models.PROTECT, related_name="calendar_events")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["event_date", "time", "id"]


class BoardPost(models.Model):
    title = models.CharField(max_length=200)
    content = models.TextField()
    department = models.ForeignKey(
        Department, null=True, blank=True, on_delete=models.SET_NULL, related_name="board_posts"
    )
    author = models.ForeignKey(User, on_delete=models.PROTECT, related_name="board_posts")
    room = models.ForeignKey("SharedRoom", null=True, blank=True, on_delete=models.CASCADE, related_name="posts")
    attachments = models.JSONField(default=list, blank=True)
    user_ids = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]


def board_attachment_upload_to(instance, filename):
    # 원본 파일명은 name 필드에 두고, 저장 경로는 추측할 수 없는 이름을 쓴다.
    return f"board-attachments/{instance.post_id}/{uuid.uuid4().hex}"


class BoardAttachment(models.Model):
    post = models.ForeignKey(BoardPost, on_delete=models.CASCADE, related_name="attachment_files")
    name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=120, default="application/octet-stream")
    size = models.PositiveBigIntegerField(default=0)
    file = models.FileField(upload_to=board_attachment_upload_to, storage=private_media_storage, max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]


@receiver(post_delete, sender=BoardAttachment)
def delete_board_attachment_file(sender, instance, **kwargs):
    if instance.file:
        instance.file.delete(save=False)


class BoardAttachmentUpload(models.Model):
    """나눠서 올리는 중인 첨부파일. 조각은 private-media/board-uploads/<id>.part에 이어 붙인다."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    post = models.ForeignKey(BoardPost, on_delete=models.CASCADE, related_name="attachment_uploads")
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name="board_attachment_uploads")
    name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=120, default="application/octet-stream")
    size = models.PositiveBigIntegerField()
    received = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def part_name(self):
        return f"board-uploads/{self.pk}.part"


@receiver(post_delete, sender=BoardAttachmentUpload)
def delete_board_attachment_upload_part(sender, instance, **kwargs):
    storage = private_media_storage()
    if storage.exists(instance.part_name):
        storage.delete(instance.part_name)


class AttendanceRecord(models.Model):
    year = models.PositiveSmallIntegerField()
    month = models.PositiveSmallIntegerField()
    employee = models.ForeignKey(User, on_delete=models.PROTECT, related_name="attendance_records")
    day = models.PositiveSmallIntegerField()
    code = models.CharField(max_length=50)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["employee__first_name", "employee__username", "day"]
        constraints = [models.UniqueConstraint(fields=["year", "month", "employee", "day"], name="unique_attendance_monthly_record")]


class AttendanceArchive(models.Model):
    """연간 근태관리 기록부 보관본. 보관 시점의 직원·근태 코드를 그대로 저장한다."""

    year = models.PositiveSmallIntegerField()
    group = models.CharField(max_length=50, default="전체")
    snapshot = models.JSONField(default=dict)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_archives",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-year", "group"]
        constraints = [models.UniqueConstraint(fields=["year", "group"], name="unique_attendance_archive_year_group")]


class SharedRoom(models.Model):
    name = models.CharField(max_length=100)
    creator = models.ForeignKey(User, on_delete=models.PROTECT, related_name="shared_rooms_created")
    members = models.ManyToManyField(User, related_name="shared_rooms", blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class DevicePushToken(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="push_tokens")
    token = models.TextField()
    token_hash = models.CharField(max_length=64, unique=True)
    platform = models.CharField(max_length=20, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class ApprovalNotification(models.Model):
    """Idempotency record for an approval notification event."""
    document = models.ForeignKey("ApprovalDocument", on_delete=models.CASCADE, related_name="notifications")
    approval_step = models.ForeignKey("ApprovalStep", on_delete=models.CASCADE, related_name="notifications")
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name="approval_notifications")
    notification_type = models.CharField(max_length=30)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["document", "approval_step", "recipient", "notification_type"],
                name="unique_approval_notification_event",
            )
        ]


class SalesLedgerRecord(models.Model):
    """ERP-managed fields over a PDAM equipment record.

    The source columns remain in PDAM and are refreshed at read time; only fields
    the accounting team owns live in this database.
    """

    source_id = models.CharField(max_length=100, unique=True, db_index=True)
    project_name = models.CharField(max_length=255, db_index=True)
    contractor = models.CharField(max_length=120, blank=True)
    partner = models.CharField(max_length=120, blank=True)
    elevator = models.CharField(max_length=100, blank=True)
    start_date = models.DateField()
    # First date a PDAM work record was entered; separate from usage start.
    record_date = models.DateField(null=True, blank=True, db_index=True)
    end_date = models.DateField(null=True, blank=True)
    pdam_status = models.CharField(max_length=40, blank=True)
    source_category = models.CharField(max_length=40, blank=True)
    source_deleted = models.BooleanField(default=False)
    category = models.CharField(max_length=20, blank=True)
    billing_date = models.DateField(null=True, blank=True)
    invoice_issuer = models.CharField(max_length=120, default="협력사")
    invoice_date = models.DateField(null=True, blank=True)
    deposit_date = models.DateField(null=True, blank=True)
    supply_amount = models.PositiveBigIntegerField(default=0)
    adjustment_amount = models.PositiveBigIntegerField(default=0)
    adjustment_reason = models.CharField(max_length=500, blank=True)
    installment = models.PositiveSmallIntegerField(default=1)
    status = models.CharField(max_length=20, default="신규")
    note = models.CharField(max_length=500, blank=True)
    source_updated_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["project_name", "elevator", "id"]


class SalesLedgerMonth(models.Model):
    """Accounting values and usage dates for one device in one billing month."""
    record = models.ForeignKey(SalesLedgerRecord, on_delete=models.CASCADE, related_name="months")
    month = models.DateField()
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    billing_date = models.DateField(null=True, blank=True)
    invoice_date = models.DateField(null=True, blank=True)
    deposit_date = models.DateField(null=True, blank=True)
    invoice_issuer = models.CharField(max_length=120, default="협력사")
    supply_amount = models.PositiveBigIntegerField(default=0)
    adjustment_amount = models.PositiveBigIntegerField(default=0)
    adjustment_reason = models.CharField(max_length=500, blank=True)
    installment = models.PositiveSmallIntegerField(default=1)
    status = models.CharField(max_length=20, blank=True)
    note = models.CharField(max_length=500, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["record", "month"], name="unique_sales_record_month")]


class SalesLedgerArchive(models.Model):
    year = models.PositiveSmallIntegerField(unique=True, db_index=True)
    file = models.FileField(upload_to="sales-ledger-archives/")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class SalesPartnerName(models.Model):
    """PDAM의 업체명을 사업자등록증 상호로 바꿔 보여주는 대응표.

    PDAM 동기화가 원본 이름을 덮어쓰므로 저장값은 두고 응답에서만 바꾼다.
    """

    source_name = models.CharField("PDAM 업체명", max_length=120, unique=True)
    legal_name = models.CharField("정식 상호", max_length=120)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "상호 대응"
        verbose_name_plural = "상호 대응표"

    def __str__(self):
        return f"{self.source_name} → {self.legal_name}"


class PortalSetting(models.Model):
    singleton_key = models.PositiveSmallIntegerField(default=1, unique=True, editable=False)
    portal_name = models.CharField(max_length=100, default="우리기술 ERP")
    annual_leave_by_year = models.JSONField(default=default_annual_leave_policy)
    monthly_leave_per_month = models.PositiveSmallIntegerField(default=1)
    admin_otp_enabled = models.BooleanField(default=True)
    settings_password_enabled = models.BooleanField(default=True)
    admin_document_access_enabled = models.BooleanField(default=True)
    custom_logo_base64 = models.TextField(blank=True)
    custom_logo_file_name = models.CharField(max_length=255, blank=True)
    enabled_app_ids = models.JSONField(default=default_enabled_apps)
    organization_wide_document_categories = models.JSONField(
        default=default_wide_document_categories
    )
    document_category_viewer_ids = models.JSONField(default=dict, blank=True)
    leave_approval_lines = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(singleton_key=1)
        return obj
