import json
import base64
from datetime import date, timedelta
from importlib import import_module

from django.apps import apps
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from core.admin_access import (
    DESIGNATED_ADMIN_DEPARTMENT,
    DESIGNATED_ADMIN_NAME,
    DESIGNATED_ADMIN_POSITION,
    DESIGNATED_ADMIN_USERNAME,
)
from core.models import (
    ApprovalDocument,
    ApprovalStep,
    ApprovalFormTemplate,
    Department,
    DevicePushToken,
    LeaveRequest,
    Notice,
    PortalSetting,
    SalesLedgerRecord,
    BoardPost,
    SharedRoom,
    User,
)
from core.views_collaboration import leave_calendar_dates


@override_settings(DEV_ALLOW_ANONYMOUS=True, DEV_DEFAULT_USERNAME="edu_manager")
class ApiFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def login(self, username="edu_manager", password="1234"):
        response = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"id": username, "password": password}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["token"]

    def headers(self, token):
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_material_purchase_requires_second_final_approval_after_photo_change(self):
        drafter = User.objects.get(username="edu_manager")
        approver = User.objects.get(username="edu_teacher")
        document = ApprovalDocument.objects.create(
            public_id="APR-MATERIAL-TWO-STAGE", title="자재구매", drafter=drafter,
            department_name=drafter.department.name, form_name="자재구매신청서",
            status=ApprovalDocument.Status.PENDING, can_edit=False,
            form_fields={},
        )
        ApprovalStep.objects.create(document=document, order=0, approver=drafter,
                                    name=drafter.display_name, status="완료")
        ApprovalStep.objects.create(document=document, order=1, approver=approver,
                                    name=approver.display_name, status="진행중")
        base = "/api/v1/approvals/documents/APR-MATERIAL-TWO-STAGE"
        approved = self.client.post(
            "/api/v1/approvals/APR-MATERIAL-TWO-STAGE/approve",
            data="{}", content_type="application/json",
            **self.headers(self.login(approver.username)),
        )
        self.assertEqual(approved.status_code, 200, approved.content)
        self.assertEqual(approved.json()["status"], "결재대기")
        self.assertEqual(approved.json()["formFields"]["_materialApprovalStage"], "awaiting_photos")
        drafter_headers = self.headers(self.login(drafter.username))
        self.assertEqual(self.client.post(
            base + "/material-final-approval", data="{}",
            content_type="application/json", **drafter_headers,
        ).status_code, 400)
        changed = self.client.patch(
            base + "/material-photos",
            data=json.dumps({"materialPhotoAfter": "data:image/jpeg;base64,YQ=="}),
            content_type="application/json", **drafter_headers,
        )
        self.assertEqual(changed.status_code, 200, changed.content)
        requested = self.client.post(base + "/material-final-approval", data="{}",
                                     content_type="application/json", **drafter_headers)
        self.assertEqual(requested.status_code, 200, requested.content)
        self.assertEqual([step["status"] for step in requested.json()["steps"]],
                         ["완료", "완료", "진행중"])
        self.assertEqual(requested.json()["steps"][-1]["name"], approver.display_name)
        self.assertEqual(self.client.patch(
            base + "/material-photos", data=json.dumps({"materialPhotoAfter": ""}),
            content_type="application/json", **drafter_headers,
        ).status_code, 409)
        second_approved = self.client.post(
            "/api/v1/approvals/APR-MATERIAL-TWO-STAGE/approve",
            data="{}", content_type="application/json",
            **self.headers(self.login(approver.username)),
        )
        self.assertEqual(second_approved.status_code, 200, second_approved.content)
        self.assertEqual(second_approved.json()["formFields"]["_materialApprovalStage"], "complete")
        self.assertEqual(second_approved.json()["status"], "완료")

    def test_document_without_approval_line_defaults_to_ceo(self):
        ceo = User.objects.get(username="ceo")
        created = self.client.post(
            "/api/v1/approvals/documents",
            data=json.dumps({"formId": "business-draft", "title": "기본 결재"}),
            content_type="application/json",
            **self.headers(self.login("edu_manager")),
        )
        self.assertEqual(created.status_code, 201, created.content)
        steps = created.json()["steps"]
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[1]["name"], ceo.display_name)

    def test_device_token_registration_replaces_rotated_token_per_platform(self):
        token = self.login()
        endpoint = "/api/v1/notifications/devices"
        first = self.client.post(
            endpoint,
            data=json.dumps({"token": "web-token-old", "platform": "web"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(first.status_code, 200, first.content)
        second = self.client.post(
            endpoint,
            data=json.dumps({"token": "web-token-new", "platform": "WEB"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(
            list(DevicePushToken.objects.filter(user__username="edu_manager").values_list("token", flat=True)),
            ["web-token-new"],
        )
        for mobile_token in ("phone-one", "phone-two"):
            response = self.client.post(
                endpoint,
                data=json.dumps({"token": mobile_token, "platform": "android"}),
                content_type="application/json",
                **self.headers(token),
            )
            self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            set(DevicePushToken.objects.filter(user__username="edu_manager").values_list("token", flat=True)),
            {"web-token-new", "phone-one", "phone-two"},
        )

    def test_sales_ledger_includes_monthly_carry_and_enforces_billing_rules(self):
        carry = SalesLedgerRecord.objects.create(
            source_id="pdam-100", project_name="복합동공구", contractor="금호건설",
            partner="우창건설", elevator="1호기", start_date=date(2026, 8, 1),
            supply_amount=1790000, installment=1,
        )
        franchise = SalesLedgerRecord.objects.create(
            source_id="pdam-200", project_name="가맹 현장", elevator="2호기",
            start_date=date(2026, 9, 5), category="가맹", supply_amount=100000,
        )
        token = self.login()
        ledger = self.client.get(
            "/api/v1/sales/ledger?month=2026-09", **self.headers(token)
        )
        self.assertEqual(ledger.status_code, 200, ledger.content)
        self.assertEqual([item["id"] for item in ledger.json()["items"]], [str(carry.pk), str(franchise.pk)])
        self.assertEqual(ledger.json()["summary"]["unbilledCount"], 2)
        saved = self.client.patch(
            f"/api/v1/sales/ledger/{carry.pk}",
            data=json.dumps({"installment": 2, "status": "진행", "supplyAmount": 2000000, "category": "본사", "billingDate": "2026-09-01"}),
            content_type="application/json", **self.headers(token),
        )
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(saved.json()["status"], "진행")
        completed = self.client.patch(
            f"/api/v1/sales/ledger/{carry.pk}",
            data=json.dumps({"status": "종료", "installment": 2}),
            content_type="application/json", **self.headers(token),
        )
        self.assertEqual(completed.status_code, 200, completed.content)
        self.assertEqual(completed.json()["category"], "본사")

    def test_admin_can_decide_out_of_turn_leave_and_share_rejection_reason(self):
        teacher = User.objects.get(username="edu_teacher")
        setting = PortalSetting.load()
        setting.leave_approval_lines = {teacher.department.name: ["edu_manager", "ceo"]}
        setting.save(update_fields=["leave_approval_lines", "updated_at"])
        created = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "type": "연차", "startDate": "2026-10-06", "endDate": "2026-10-06",
                "days": 1, "reason": "개인 일정",
            }),
            content_type="application/json",
            **self.headers(self.login("edu_teacher")),
        )
        self.assertEqual(created.status_code, 201, created.content)
        leave_id = created.json()["id"]
        admin = User.objects.create_user(
            username="leave_admin", password="1234", first_name="관리자",
            department=teacher.department, is_staff=True,
        )
        admin_token = self.login(admin.username)
        rejected = self.client.post(
            f"/api/v1/leave/requests/{leave_id}/reject",
            data=json.dumps({"rejectionReason": "일정 조정 필요"}),
            content_type="application/json",
            **self.headers(admin_token),
        )
        self.assertEqual(rejected.status_code, 200, rejected.content)
        self.assertEqual(rejected.json()["rejectionReason"], "일정 조정 필요")
        final_bootstrap = self.client.get(
            "/api/v1/bootstrap", **self.headers(self.login("ceo"))
        ).json()
        final_leave = next(item for item in final_bootstrap["leaveRequests"] if item["id"] == leave_id)
        self.assertEqual(final_leave["rejectionReason"], "일정 조정 필요")
        self.assertEqual(final_leave["reason"], "개인 일정")
        another = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "type": "반차", "startDate": "2026-10-08", "endDate": "2026-10-08",
                "days": 0.5, "reason": "개인 일정",
            }),
            content_type="application/json",
            **self.headers(self.login("edu_teacher")),
        )
        self.assertEqual(another.status_code, 201, another.content)
        approved = self.client.post(
            f"/api/v1/leave/requests/{another.json()['id']}/approve",
            data="{}", content_type="application/json", **self.headers(admin_token),
        )
        self.assertEqual(approved.status_code, 200, approved.content)
        self.assertEqual(approved.json()["approvalLine"][1]["status"], "진행중")

    def test_shared_calendar_and_department_board_are_visible_to_other_user(self):
        author_token = self.login("edu_teacher")
        event = self.client.post(
            "/api/v1/calendar/events",
            data=json.dumps({"title": "회의", "date": "2026-10-07", "time": "10:00"}),
            content_type="application/json",
            **self.headers(author_token),
        )
        self.assertEqual(event.status_code, 201, event.content)
        super_admin = User.objects.create_user(
            username="admin", password="1234", first_name="슈퍼관리자"
        )
        super_admin_token = self.login(super_admin.username)
        self.assertTrue(
            self.client.get("/api/v1/auth/me", **self.headers(super_admin_token))
            .json()["user"]["isAdmin"]
        )
        updated_event = self.client.patch(
            f"/api/v1/calendar/events/{event.json()['id']}",
            data=json.dumps({"title": "관리자 수정 회의"}),
            content_type="application/json",
            **self.headers(super_admin_token),
        )
        self.assertEqual(updated_event.status_code, 200, updated_event.content)
        self.assertEqual(updated_event.json()["title"], "관리자 수정 회의")
        department = User.objects.get(username="edu_teacher").department.name
        post = self.client.post(
            "/api/v1/board/posts",
            data=json.dumps({"title": "자료 공유", "content": "참고해 주세요", "department": department}),
            content_type="application/json",
            **self.headers(author_token),
        )
        self.assertEqual(post.status_code, 201, post.content)
        reader_token = self.login("ceo")
        events = self.client.get("/api/v1/calendar/events", **self.headers(reader_token)).json()["events"]
        posts = self.client.get("/api/v1/board/posts", **self.headers(reader_token)).json()["posts"]
        self.assertIn(event.json()["id"], {item["id"] for item in events})
        self.assertIn(post.json()["id"], {item["id"] for item in posts})

    def test_shared_calendar_leave_dates_follow_department_weekend_rules(self):
        field_department = Department.objects.create(name="현장팀")
        office_department = Department.objects.create(name="사무팀")
        field_user = User.objects.create_user(
            username="field-calendar", password="1234", first_name="현장직원",
            department=field_department,
        )
        office_user = User.objects.create_user(
            username="office-calendar", password="1234", first_name="사무직원",
            department=office_department,
        )
        field_leave = LeaveRequest.objects.create(
            public_id="FIELD-CALENDAR-WEEKEND",
            user=field_user, leave_type="연차", start_date=date(2026, 9, 4),
            end_date=date(2026, 9, 6), days=2, status=LeaveRequest.Status.APPROVED,
        )
        office_leave = LeaveRequest.objects.create(
            public_id="OFFICE-CALENDAR-WEEKEND",
            user=office_user, leave_type="연차", start_date=date(2026, 9, 4),
            end_date=date(2026, 9, 6), days=1, status=LeaveRequest.Status.APPROVED,
        )

        self.assertEqual(
            leave_calendar_dates(field_leave), ["2026-09-04", "2026-09-05"]
        )
        self.assertEqual(leave_calendar_dates(office_leave), ["2026-09-04"])

    def test_shared_calendar_shows_saturday_leave_for_field_operation_team(self):
        field_department = Department.objects.create(name="현장 운영팀")
        field_user = User.objects.create_user(
            username="field-operation-calendar", password="1234",
            first_name="현장운영직원", department=field_department,
        )
        LeaveRequest.objects.create(
            public_id="FIELD-OPERATION-SATURDAY",
            user=field_user, leave_type="연차", start_date=date(2026, 9, 5),
            end_date=date(2026, 9, 5), days=1, status=LeaveRequest.Status.APPROVED,
        )
        token = self.login("field-operation-calendar")

        events = self.client.get(
            "/api/v1/calendar/events", **self.headers(token)
        ).json()["events"]

        leave = next(item for item in events if item["id"] == "leave-FIELD-OPERATION-SATURDAY")
        self.assertEqual(leave["visibleDates"], ["2026-09-05"])

    def test_health_and_current_flutter_compatibility_endpoint(self):
        self.assertEqual(self.client.get("/api/v1/health").json(), {"status": "ok"})
        response = self.client.get("/approvals/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertIn("processingDocuments", response.json())
        self.assertGreaterEqual(response.json()["pendingCount"], 1)

    def test_flutter_web_origin_receives_cors_headers(self):
        response = self.client.options(
            "/api/v1/approvals/dashboard",
            HTTP_ORIGIN="http://localhost:8080",
        )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["Access-Control-Allow-Origin"], "http://localhost:8080")

    def test_login_and_me(self):
        token = self.login()
        response = self.client.get("/api/v1/auth/me", **self.headers(token))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["id"], "edu_manager")
        self.assertNotIn("password", response.json()["user"])
        self.assertNotIn("email", response.json()["user"])

    def test_direct_registration_rejects_unregistered_employee(self):
        user_count = User.objects.count()
        department_count = Department.objects.count()
        payload = {
            "id": "direct_signup",
            "password": "safe-password-1234",
            "name": "직접가입",
            "department": "외부생성부서",
            "position": "사원",
        }

        response = self.client.post(
            "/api/v1/auth/register",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "registration_not_allowed")

        self.assertEqual(User.objects.count(), user_count)
        self.assertEqual(Department.objects.count(), department_count)
        self.assertFalse(User.objects.filter(username="direct_signup").exists())

    def test_registered_employee_can_sign_up_without_receiving_a_token(self):
        response = self.client.post(
            "/api/v1/auth/register",
            data=json.dumps({
                "id": "kim_hyeonjeong",
                "password": "safe-password-1234",
                "name": "김현정",
                "department": "공무",
                "position": "대리",
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertNotIn("token", response.json())
        user = User.objects.get(username="kim_hyeonjeong")
        self.assertEqual(user.first_name, "김현정")
        self.assertEqual(user.department.name, "공무")
        self.assertTrue(user.check_password("safe-password-1234"))

    def test_designated_account_receives_server_admin_permission(self):
        response = self.client.post(
            "/api/v1/auth/register",
            data=json.dumps({
                "id": DESIGNATED_ADMIN_USERNAME,
                "password": "safe-password-1234",
                "name": DESIGNATED_ADMIN_NAME,
                "department": DESIGNATED_ADMIN_DEPARTMENT,
                "position": DESIGNATED_ADMIN_POSITION,
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.json()["user"]["isAdmin"])
        self.assertTrue(response.json()["user"]["canChangeAdminOtp"])
        user = User.objects.get(username=DESIGNATED_ADMIN_USERNAME)
        self.assertTrue(user.is_staff)
        self.assertFalse(user.is_superuser)

        token = self.login(DESIGNATED_ADMIN_USERNAME, "safe-password-1234")
        setting = PortalSetting.load()
        setting.admin_otp_enabled = False
        setting.save(update_fields=["admin_otp_enabled"])
        invalid_otp = self.client.post(
            "/api/v1/admin/verify-otp",
            data=json.dumps({"otp": "000000"}),
            content_type="application/json",
            **self.headers(token),
        )
        otp = self.client.post(
            "/api/v1/admin/verify-otp",
            data=json.dumps({"otp": "123456"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertFalse(invalid_otp.json()["valid"])
        self.assertEqual(otp.status_code, 200, otp.content)
        self.assertTrue(otp.json()["valid"])

        wrong_current = self.client.post(
            "/api/v1/admin/change-otp",
            data=json.dumps({"currentOtp": "000000", "newOtp": "654321"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(wrong_current.status_code, 400, wrong_current.content)
        self.assertEqual(
            wrong_current.json()["error"]["code"],
            "invalid_current_otp",
        )

        changed = self.client.post(
            "/api/v1/admin/change-otp",
            data=json.dumps({"currentOtp": "123456", "newOtp": "654321"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertTrue(changed.json()["changed"])
        user.refresh_from_db()
        self.assertTrue(user.admin_otp_hash)
        self.assertNotEqual(user.admin_otp_hash, "654321")

        old_otp = self.client.post(
            "/api/v1/admin/verify-otp",
            data=json.dumps({"otp": "123456"}),
            content_type="application/json",
            **self.headers(token),
        )
        new_otp = self.client.post(
            "/api/v1/admin/verify-otp",
            data=json.dumps({"otp": "654321"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertFalse(old_otp.json()["valid"])
        self.assertTrue(new_otp.json()["valid"])

    def test_super_admin_otp_remains_fixed(self):
        department, _ = Department.objects.get_or_create(name="시스템관리")
        User.objects.create_superuser(
            username="admin",
            password="admin-password",
            first_name="시스템 관리자",
            department=department,
            position="관리자",
        )
        token = self.login("admin", "admin-password")

        me = self.client.get("/api/v1/auth/me", **self.headers(token))
        self.assertFalse(me.json()["user"]["canChangeAdminOtp"])

        fixed_otp = self.client.post(
            "/api/v1/admin/verify-otp",
            data=json.dumps({"otp": "123456"}),
            content_type="application/json",
            **self.headers(token),
        )
        other_otp = self.client.post(
            "/api/v1/admin/verify-otp",
            data=json.dumps({"otp": "654321"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertTrue(fixed_otp.json()["valid"])
        self.assertFalse(other_otp.json()["valid"])

        change = self.client.post(
            "/api/v1/admin/change-otp",
            data=json.dumps({"currentOtp": "123456", "newOtp": "654321"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(change.status_code, 403, change.content)
        self.assertEqual(
            change.json()["error"]["code"],
            "admin_otp_change_not_allowed",
        )

    def test_designated_admin_and_super_admin_can_manage_notices(self):
        department, _ = Department.objects.get_or_create(
            name=DESIGNATED_ADMIN_DEPARTMENT
        )
        User.objects.create_user(
            username=DESIGNATED_ADMIN_USERNAME,
            password="safe-password-1234",
            first_name=DESIGNATED_ADMIN_NAME,
            department=department,
            position=DESIGNATED_ADMIN_POSITION,
            is_staff=True,
        )
        token = self.login(DESIGNATED_ADMIN_USERNAME, "safe-password-1234")

        created = self.client.post(
            "/api/v1/notices",
            data=json.dumps({
                "title": "테스트 공지",
                "content": "공지 내용입니다.",
                "isPinned": True,
            }),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(created.status_code, 201, created.content)
        notice_id = created.json()["id"]
        self.assertTrue(created.json()["isPinned"])

        bootstrap = self.client.get(
            "/api/v1/bootstrap",
            **self.headers(self.login("edu_teacher")),
        )
        self.assertEqual(bootstrap.status_code, 200, bootstrap.content)
        self.assertEqual(bootstrap.json()["notices"][0]["title"], "테스트 공지")

        updated = self.client.patch(
            f"/api/v1/notices/{notice_id}",
            data=json.dumps({"title": "수정 공지", "isPinned": False}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.json()["title"], "수정 공지")

        system_department, _ = Department.objects.get_or_create(name="시스템관리")
        User.objects.create_superuser(
            username="admin",
            password="admin-password",
            first_name="시스템 관리자",
            department=system_department,
            position="관리자",
        )
        super_created = self.client.post(
            "/api/v1/notices",
            data=json.dumps({"title": "슈퍼어드민 공지", "content": "관리 가능"}),
            content_type="application/json",
            **self.headers(self.login("admin", "admin-password")),
        )
        self.assertEqual(super_created.status_code, 201, super_created.content)
        self.assertEqual(super_created.json()["title"], "슈퍼어드민 공지")

        deleted = self.client.delete(
            f"/api/v1/notices/{notice_id}",
            **self.headers(token),
        )
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(Notice.objects.filter(pk=notice_id).exists())

    def test_notice_draft_attachment_publish_and_seven_day_expiry(self):
        department, _ = Department.objects.get_or_create(name=DESIGNATED_ADMIN_DEPARTMENT)
        User.objects.create_user(
            username=DESIGNATED_ADMIN_USERNAME,
            password="safe-password-1234",
            first_name=DESIGNATED_ADMIN_NAME,
            department=department,
            position=DESIGNATED_ADMIN_POSITION,
            is_staff=True,
        )
        admin_token = self.login(DESIGNATED_ADMIN_USERNAME, "safe-password-1234")
        employee_token = self.login("edu_teacher")
        created = self.client.post(
            "/api/v1/notices",
            data=json.dumps({
                "title": "",
                "content": "",
                "isDraft": True,
                "attachments": [{
                    "name": "sample.png",
                    "mimeType": "image/png",
                    "base64Data": base64.b64encode(b"sample image bytes").decode(),
                }],
            }),
            content_type="application/json",
            **self.headers(admin_token),
        )
        self.assertEqual(created.status_code, 201, created.content)
        notice_id = created.json()["id"]
        attachment_id = created.json()["attachments"][0]["id"]
        self.assertTrue(created.json()["isDraft"])
        self.assertNotIn("base64Data", created.json()["attachments"][0])

        employee_bootstrap = self.client.get("/api/v1/bootstrap", **self.headers(employee_token))
        self.assertNotIn(notice_id, [row["id"] for row in employee_bootstrap.json()["notices"]])
        hidden = self.client.get(
            f"/api/v1/notices/{notice_id}/attachments/{attachment_id}",
            **self.headers(employee_token),
        )
        self.assertEqual(hidden.status_code, 404)
        downloaded = self.client.get(
            f"/api/v1/notices/{notice_id}/attachments/{attachment_id}",
            **self.headers(admin_token),
        )
        self.assertEqual(downloaded.content, b"sample image bytes")

        published = self.client.patch(
            f"/api/v1/notices/{notice_id}",
            data=json.dumps({
                "title": "게시 공지",
                "content": "내용",
                "isDraft": False,
                "attachments": [{"id": attachment_id}],
            }),
            content_type="application/json",
            **self.headers(admin_token),
        )
        self.assertEqual(published.status_code, 200, published.content)
        self.assertFalse(published.json()["isDraft"])
        self.assertIn(notice_id, [row["id"] for row in self.client.get(
            "/api/v1/bootstrap", **self.headers(employee_token),
        ).json()["notices"]])

        another = Notice.objects.create(
            title="임시저장", content="내용", author=User.objects.get(username=DESIGNATED_ADMIN_USERNAME), is_draft=True,
        )
        Notice.objects.filter(pk=another.pk).update(updated_at=timezone.now() - timedelta(days=8))
        self.client.get("/api/v1/notices", **self.headers(admin_token))
        self.assertFalse(Notice.objects.filter(pk=another.pk).exists())

    def test_designated_admin_migration_updates_matching_account_only(self):
        department, _ = Department.objects.get_or_create(
            name=DESIGNATED_ADMIN_DEPARTMENT
        )
        target = User.objects.create_user(
            username=DESIGNATED_ADMIN_USERNAME,
            password="safe-password-1234",
            first_name=DESIGNATED_ADMIN_NAME,
            department=department,
            position=DESIGNATED_ADMIN_POSITION,
            is_staff=False,
        )
        other = User.objects.create_user(
            username="non-designated-account",
            password="safe-password-1234",
            first_name=DESIGNATED_ADMIN_NAME,
            department=department,
            position=DESIGNATED_ADMIN_POSITION,
            is_staff=False,
        )
        migration = import_module(
            "core.migrations.0006_grant_designated_admin_access"
        )

        migration.grant_designated_admin_access(apps, None)

        target.refresh_from_db()
        other.refresh_from_db()
        self.assertTrue(target.is_staff)
        self.assertFalse(target.is_superuser)
        self.assertFalse(other.is_staff)

    def test_designated_admin_permission_is_restored_on_login(self):
        department, _ = Department.objects.get_or_create(
            name=DESIGNATED_ADMIN_DEPARTMENT
        )
        user = User.objects.create_user(
            username=DESIGNATED_ADMIN_USERNAME,
            password="safe-password-1234",
            first_name=DESIGNATED_ADMIN_NAME,
            department=department,
            position=DESIGNATED_ADMIN_POSITION,
            is_staff=False,
        )

        response = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({
                "id": DESIGNATED_ADMIN_USERNAME,
                "password": "safe-password-1234",
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["user"]["isAdmin"])
        user.refresh_from_db()
        self.assertTrue(user.is_staff)

        bootstrap = self.client.get(
            "/api/v1/bootstrap",
            **self.headers(response.json()["token"]),
        )
        self.assertEqual(bootstrap.status_code, 200, bootstrap.content)
        self.assertTrue(bootstrap.json()["currentUser"]["isAdmin"])
        account = next(
            item
            for item in bootstrap.json()["accounts"]
            if item["id"] == DESIGNATED_ADMIN_USERNAME
        )
        self.assertTrue(account["isAdmin"])

    def test_only_designated_kim_hyomin_admin_can_manage_notices(self):
        department, _ = Department.objects.get_or_create(name="경리부")
        user = User.objects.create_user(
            username="we81049",
            password="safe-password-1234",
            first_name="김효민",
            department=department,
            position="대리",
            is_staff=False,
        )

        token = self.login(user.username, "safe-password-1234")
        created = self.client.post(
            "/api/v1/notices",
            data=json.dumps({"title": "관리자 공지", "content": "권한 확인"}),
            content_type="application/json",
            **self.headers(token),
        )

        self.assertEqual(created.status_code, 201, created.content)
        self.assertTrue(self.client.get("/api/v1/auth/me", **self.headers(token)).json()["user"]["canChangeAdminOtp"])

    def test_bootstrap_restores_remote_application_state(self):
        token = self.login()
        response = self.client.get("/api/v1/bootstrap", **self.headers(token))
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["currentUser"]["id"], "edu_manager")
        self.assertGreaterEqual(len(body["accounts"]), 2)
        self.assertGreaterEqual(len(body["formTemplates"]), 1)
        self.assertGreaterEqual(len(body["documents"]), 1)
        self.assertIn("enabledAppIds", body["settings"])
        self.assertIn("departments", body)

    def test_frequent_forms_are_counted_per_actual_user_usage(self):
        ApprovalDocument.objects.all().delete()
        manager = User.objects.get(username="edu_manager")
        teacher = User.objects.get(username="edu_teacher")
        business = ApprovalFormTemplate.objects.get(slug="business-draft")
        expense = ApprovalFormTemplate.objects.get(slug="expense-slip")

        def create_document(public_id, drafter, form):
            return ApprovalDocument.objects.create(
                public_id=public_id,
                title=public_id,
                drafter=drafter,
                department_name=drafter.department.name,
                form_template=form,
                form_name=form.name,
            )

        create_document("FREQ-MANAGER-1", manager, business)
        create_document("FREQ-MANAGER-2", manager, business)
        create_document("FREQ-MANAGER-3", manager, expense)
        create_document("FREQ-TEACHER-1", teacher, expense)
        create_document("FREQ-TEACHER-2", teacher, expense)
        create_document("FREQ-TEACHER-3", teacher, expense)

        manager_response = self.client.get(
            "/api/v1/bootstrap",
            **self.headers(self.login("edu_manager")),
        )
        teacher_response = self.client.get(
            "/api/v1/bootstrap",
            **self.headers(self.login("edu_teacher")),
        )

        self.assertEqual(
            [
                (form["id"], form["recentCount"])
                for form in manager_response.json()["frequentForms"]
            ],
            [("business-draft", 2), ("expense-slip", 1)],
        )
        self.assertEqual(
            [
                (form["id"], form["recentCount"])
                for form in teacher_response.json()["frequentForms"]
            ],
            [("expense-slip", 3)],
        )

    def test_default_form_restore_preserves_custom_forms_and_portal_settings(self):
        customized = ApprovalFormTemplate.objects.get(slug="business-draft")
        customized.name = "내가 수정한 업무기안"
        customized.default_title = "커스텀 제목"
        customized.save(update_fields=["name", "default_title"])
        custom_form = ApprovalFormTemplate.objects.create(
            slug="my-custom-form",
            category="사용자 정의",
            name="내 커스텀 양식",
            default_title="직접 만든 제목",
        )
        ApprovalFormTemplate.objects.filter(slug="payroll-draft").delete()

        settings = PortalSetting.load()
        settings.portal_name = "커스텀 포털명"
        settings.monthly_leave_per_month = 2
        settings.enabled_app_ids = ["approval"]
        settings.save(
            update_fields=[
                "portal_name",
                "monthly_leave_per_month",
                "enabled_app_ids",
            ]
        )

        migration = import_module(
            "core.migrations.0003_restore_default_approval_forms"
        )
        migration.restore_default_approval_forms(apps, None)

        customized.refresh_from_db()
        custom_form.refresh_from_db()
        settings.refresh_from_db()
        self.assertEqual(customized.name, "내가 수정한 업무기안")
        self.assertEqual(customized.default_title, "커스텀 제목")
        self.assertEqual(custom_form.name, "내 커스텀 양식")
        self.assertTrue(
            ApprovalFormTemplate.objects.filter(slug="payroll-draft").exists()
        )
        self.assertEqual(settings.portal_name, "커스텀 포털명")
        self.assertEqual(settings.monthly_leave_per_month, 2)
        self.assertEqual(settings.enabled_app_ids, ["approval"])

    def test_form_approval_lines_round_trip(self):
        token = self.login()
        response = self.client.patch(
            "/api/v1/approval-forms/business-draft",
            data=json.dumps({
                "approvalLines": [
                    {
                        "id": "standard-line",
                        "name": "기본 결재라인",
                        "userIds": ["edu_manager", "lee_jaeo"],
                    },
                    {
                        "id": "executive-line",
                        "name": "임원 결재라인",
                        "userIds": ["director", "ceo"],
                    },
                ],
            }),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["approvalLines"][1]["name"], "임원 결재라인")

        bootstrap = self.client.get(
            "/api/v1/bootstrap",
            **self.headers(token),
        )
        business = next(
            form
            for form in bootstrap.json()["formTemplates"]
            if form["id"] == "business-draft"
        )
        self.assertEqual(
            business["approvalLines"][0]["userIds"],
            ["edu_manager", "lee_jaeo"],
        )

    def test_document_access_settings_persist_as_one_snapshot(self):
        token = self.login()
        payload = {
            "organizationWideDocumentCategories": ["회계"],
            "documentCategoryViewerIds": {
                "지원": ["edu_teacher"],
                "회계": [],
                "근태": ["lee_jaeo", "edu_teacher"],
            },
        }
        response = self.client.patch(
            "/api/v1/settings",
            data=json.dumps(payload),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(response.status_code, 200, response.content)

        bootstrap = self.client.get(
            "/api/v1/bootstrap",
            **self.headers(token),
        ).json()["settings"]
        self.assertEqual(
            bootstrap["organizationWideDocumentCategories"],
            ["회계"],
        )
        self.assertEqual(
            bootstrap["documentCategoryViewerIds"],
            payload["documentCategoryViewerIds"],
        )

    def test_intern_can_be_created_without_hire_date(self):
        headers = self.headers(self.login())
        response = self.client.post(
            "/api/v1/organization/employees",
            data=json.dumps({
                "id": "intern_member",
                "password": "safe-password-1234",
                "name": "실습직원",
                "department": "신규부서",
                "position": "실습",
                "hireDate": "",
                "annualLeaveDays": 0,
                "monthlyLeaveDays": 0,
                "leaveBalanceAdjustment": 0,
            }),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["user"]["hireDate"], "")
        self.assertIsNone(User.objects.get(username="intern_member").hire_date)

    def test_department_and_employee_crud(self):
        token = self.login()
        headers = self.headers(token)
        created_department = self.client.post(
            "/api/v1/organization/departments",
            data=json.dumps({"name": "신규부서"}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(created_department.status_code, 201, created_department.content)
        department_id = created_department.json()["id"]

        created_employee = self.client.post(
            "/api/v1/organization/employees",
            data=json.dumps({
                "id": "new_member",
                "password": "safe-password-1234",
                "name": "신규직원",
                "department": "신규부서",
                "position": "사원",
                "hireDate": "2026-08-31",
                "annualLeaveDays": 18,
                "monthlyLeaveDays": 4.5,
                "leaveBalanceAdjustment": -1.5,
            }),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(created_employee.status_code, 201, created_employee.content)
        self.assertNotIn("email", created_employee.json()["user"])
        self.assertEqual(created_employee.json()["user"]["annualLeaveDays"], 18.0)
        self.assertEqual(created_employee.json()["user"]["monthlyLeaveDays"], 4.5)
        self.assertEqual(
            created_employee.json()["user"]["leaveBalanceAdjustment"],
            -1.5,
        )
        original_user_pk = User.objects.get(username="new_member").pk
        setting = PortalSetting.load()
        setting.document_category_viewer_ids = {
            "지원": ["new_member", "edu_teacher"],
        }
        setting.leave_approval_lines = {
            "신규부서": ["new_member", "edu_teacher"],
        }
        setting.save(update_fields=[
            "document_category_viewer_ids",
            "leave_approval_lines",
        ])
        template = ApprovalFormTemplate.objects.first()
        template.viewers = ["new_member"]
        template.approval_lines = [
            {
                "id": "employee-line",
                "name": "직원 결재라인",
                "userIds": ["new_member", "edu_teacher"],
            },
        ]
        template.save(update_fields=["viewers", "approval_lines"])
        document = ApprovalDocument.objects.first()
        document.references = ["new_member"]
        document.save(update_fields=["references"])

        updated_employee = self.client.patch(
            "/api/v1/organization/employees/new_member",
            data=json.dumps({
                "id": "renamed_member",
                "name": "수정직원",
                "annualLeaveDays": 20,
                "monthlyLeaveDays": 6,
                "leaveBalanceAdjustment": 2.5,
            }),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(updated_employee.status_code, 200, updated_employee.content)
        self.assertEqual(updated_employee.json()["user"]["id"], "renamed_member")
        self.assertEqual(updated_employee.json()["user"]["name"], "수정직원")
        self.assertEqual(updated_employee.json()["user"]["annualLeaveDays"], 20.0)
        self.assertEqual(updated_employee.json()["user"]["monthlyLeaveDays"], 6.0)
        self.assertEqual(
            updated_employee.json()["user"]["leaveBalanceAdjustment"],
            2.5,
        )
        renamed_user = User.objects.get(username="renamed_member")
        self.assertEqual(renamed_user.pk, original_user_pk)
        self.assertFalse(User.objects.filter(username="new_member").exists())
        setting.refresh_from_db()
        template.refresh_from_db()
        document.refresh_from_db()
        self.assertEqual(
            setting.document_category_viewer_ids["지원"],
            ["renamed_member", "edu_teacher"],
        )
        self.assertEqual(
            setting.leave_approval_lines["신규부서"],
            ["renamed_member", "edu_teacher"],
        )
        self.assertEqual(template.viewers, ["renamed_member"])
        self.assertEqual(
            template.approval_lines[0]["userIds"],
            ["renamed_member", "edu_teacher"],
        )
        self.assertEqual(document.references, ["renamed_member"])

        duplicate_id = self.client.patch(
            "/api/v1/organization/employees/renamed_member",
            data=json.dumps({"id": "edu_teacher"}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(duplicate_id.status_code, 400, duplicate_id.content)
        self.assertEqual(
            duplicate_id.json()["error"]["code"],
            "username_conflict",
        )

        nonempty_delete = self.client.delete(
            f"/api/v1/organization/departments/{department_id}", **headers
        )
        self.assertEqual(nonempty_delete.status_code, 409)

        deleted_employee = self.client.delete(
            "/api/v1/organization/employees/renamed_member", **headers
        )
        self.assertEqual(deleted_employee.status_code, 204)
        self.assertFalse(User.objects.get(username="renamed_member").is_active)

        deleted_department = self.client.delete(
            f"/api/v1/organization/departments/{department_id}", **headers
        )
        self.assertEqual(deleted_department.status_code, 204)
        self.assertFalse(Department.objects.filter(pk=department_id).exists())

    def test_department_order_is_saved_and_returned_by_bootstrap(self):
        token = self.login()
        headers = self.headers(token)
        denied = self.client.patch(
            "/api/v1/organization/departments/reorder",
            data=json.dumps({"departments": []}),
            content_type="application/json",
            **self.headers(self.login("edu_teacher")),
        )
        self.assertEqual(denied.status_code, 403)
        current = self.client.get(
            "/api/v1/organization/departments",
            **headers,
        ).json()["departments"]
        reordered = [item["name"] for item in reversed(current)]

        response = self.client.patch(
            "/api/v1/organization/departments/reorder",
            data=json.dumps({"departments": reordered}),
            content_type="application/json",
            **headers,
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["departments"], reordered)
        bootstrap = self.client.get(
            "/api/v1/bootstrap",
            **headers,
        ).json()
        self.assertEqual(bootstrap["departments"], reordered)

    def test_department_order_migration_uses_requested_default_order(self):
        requested = ["대표이사", "기술부", "연구소", "관리부", "공무", "경리부"]
        for name in reversed(requested):
            Department.objects.get_or_create(name=name)
        migration = import_module("core.migrations.0005_department_sort_order")

        migration.initialize_department_sort_order(apps, None)

        ordered = list(
            Department.objects.order_by("sort_order", "name").values_list(
                "name",
                flat=True,
            )
        )
        self.assertEqual(ordered[:6], requested)

    def test_super_admin_is_hidden_from_employee_and_organization_data(self):
        department = Department.objects.create(name="시스템관리")
        User.objects.create_superuser(
            username="admin",
            password="admin0630",
            first_name="슈퍼어드민",
            department=department,
            position="시스템 관리자",
        )
        token = self.login("admin", "admin0630")

        bootstrap = self.client.get(
            "/api/v1/bootstrap", **self.headers(token)
        ).json()
        self.assertEqual(bootstrap["currentUser"]["id"], "admin")
        self.assertNotIn("admin", [item["id"] for item in bootstrap["accounts"]])

        employees = self.client.get(
            "/api/v1/organization/employees", **self.headers(token)
        ).json()["employees"]
        self.assertNotIn("admin", [item["id"] for item in employees])

        departments = self.client.get(
            "/api/v1/organization/departments", **self.headers(token)
        ).json()["departments"]
        self.assertNotIn("시스템관리", [item["name"] for item in departments])

        detail = self.client.patch(
            "/api/v1/organization/employees/admin",
            data=json.dumps({"position": "노출되면 안 됨"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(detail.status_code, 404)

    def test_password_otp_and_settings_round_trip(self):
        token = self.login()
        password = self.client.post(
            "/api/v1/auth/verify-password",
            data=json.dumps({"password": "1234"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertTrue(password.json()["valid"])
        otp = self.client.post(
            "/api/v1/admin/verify-otp",
            data=json.dumps({"otp": "123456"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertTrue(otp.json()["valid"])
        updated = self.client.patch(
            "/api/v1/settings",
            data=json.dumps({
                "portalName": "연동 테스트 포털",
                "enabledAppIds": ["approval", "leave"],
                "organizationWideDocumentCategories": ["지원"],
                "documentCategoryViewerIds": {"회계": ["edu_teacher"]},
                "leaveApprovalLines": {"교육관리팀": ["edu_manager", "ceo"]},
            }),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.json()["portalName"], "연동 테스트 포털")
        self.assertEqual(
            updated.json()["leaveApprovalLines"],
            {"교육관리팀": ["edu_manager", "ceo"]},
        )
        bootstrap = self.client.get("/api/v1/bootstrap", **self.headers(token)).json()
        self.assertEqual(bootstrap["settings"]["enabledAppIds"], ["approval", "leave"])

    def test_approval_advances_to_next_step(self):
        token = self.login()
        response = self.client.post(
            "/api/v1/approvals/APR-2608-001/approve",
            data=json.dumps({"opinion": "확인했습니다."}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["steps"][1]["status"], "완료")
        self.assertEqual(body["steps"][2]["status"], "진행중")
        self.assertFalse(body["canCancel"])

    def test_create_and_submit_draft(self):
        token = self.login("edu_teacher")
        created = self.client.post(
            "/api/v1/approvals/documents",
            data=json.dumps({"formId": "business-draft", "title": "새 기안", "content": "본문"}),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(created.status_code, 201, created.content)
        draft_id = created.json()["id"]
        submitted = self.client.post(
            f"/api/v1/approvals/documents/{draft_id}/submit",
            data="{}",
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(submitted.status_code, 200, submitted.content)
        self.assertTrue(submitted.json()["id"].startswith("APR-"))
        self.assertEqual(submitted.json()["status"], "결재대기")

    def test_leave_request_and_admin_approval(self):
        user_token = self.login("edu_teacher")
        response = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "type": "연차", "startDate": "2026-09-01", "endDate": "2026-09-01",
                "days": 1, "reason": "개인 일정",
            }),
            content_type="application/json",
            **self.headers(user_token),
        )
        self.assertEqual(response.status_code, 201, response.content)
        leave_id = response.json()["id"]
        admin_token = self.login("ceo")
        approved = self.client.post(
            f"/api/v1/leave/requests/{leave_id}/approve",
            data="{}",
            content_type="application/json",
            **self.headers(admin_token),
        )
        self.assertEqual(approved.status_code, 200, approved.content)
        self.assertEqual(approved.json()["status"], "승인")
        self.assertEqual(LeaveRequest.objects.get(public_id=leave_id).status, "승인")

    def test_leave_request_creates_ceo_approval_document(self):
        user_token = self.login("edu_teacher")
        response = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "type": "반차", "startDate": "2026-09-02", "endDate": "2026-09-02",
                "days": 0.5, "reason": "병원 방문",
            }),
            content_type="application/json",
            **self.headers(user_token),
        )
        self.assertEqual(response.status_code, 201, response.content)
        leave_id = response.json()["id"]
        document_id = f"LEAVE-DOC-{leave_id}"
        self.assertTrue(ApprovalDocument.objects.filter(public_id=document_id).exists())

        ceo_token = self.login("ceo")
        bootstrap = self.client.get(
            "/api/v1/bootstrap", **self.headers(ceo_token)
        ).json()
        self.assertIn(document_id, {item["id"] for item in bootstrap["documents"]})
        approved = self.client.post(
            f"/api/v1/leave/requests/{leave_id}/approve",
            data="{}",
            content_type="application/json",
            **self.headers(ceo_token),
        )
        self.assertEqual(approved.status_code, 200, approved.content)
        self.assertEqual(
            ApprovalDocument.objects.get(public_id=document_id).status,
            ApprovalDocument.Status.APPROVED,
        )

    def test_half_day_is_always_recorded_as_point_five_days(self):
        response = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "type": "반차",
                "startDate": "2026-09-03",
                "endDate": "2026-09-03",
                "days": 1,
                "reason": "오후 반차",
            }),
            content_type="application/json",
            **self.headers(self.login("edu_teacher")),
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["days"], 0.5)
        self.assertEqual(
            LeaveRequest.objects.get(public_id=response.json()["id"]).days,
            0.5,
        )

    def test_leave_days_exclude_weekends(self):
        response = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "type": "연차",
                "startDate": "2026-09-04",
                "endDate": "2026-09-07",
                "days": 4,
                "reason": "주말 포함 휴가",
            }),
            content_type="application/json",
            **self.headers(self.login("edu_teacher")),
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["days"], 2)

    def test_field_operations_team_can_request_saturday_only(self):
        field_department, _ = Department.objects.get_or_create(name="현장운영팀")
        employee = User.objects.get(username="edu_teacher")
        employee.department = field_department
        employee.save(update_fields=["department"])

        response = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "type": "연차",
                "startDate": "2026-09-05",
                "endDate": "2026-09-05",
                "days": 1,
                "reason": "토요일 현장 휴가",
            }),
            content_type="application/json",
            **self.headers(self.login("edu_teacher")),
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["days"], 1)

    def test_admin_can_register_saturday_only_for_field_operations_team(self):
        field_department, _ = Department.objects.get_or_create(name="현장운영팀")
        employee = User.objects.get(username="edu_teacher")
        employee.department = field_department
        employee.save(update_fields=["department"])

        response = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "userId": "edu_teacher",
                "type": "연차",
                "startDate": "2026-09-05",
                "endDate": "2026-09-05",
                "days": 1,
                "reason": "관리자 토요일 직접 등록",
                "directEntry": True,
            }),
            content_type="application/json",
            **self.headers(self.login()),
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["days"], 1)

    def test_admin_can_update_and_delete_employee_leave(self):
        created = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "type": "연차",
                "startDate": "2026-09-07",
                "endDate": "2026-09-08",
                "days": 2,
                "reason": "수정 전",
            }),
            content_type="application/json",
            **self.headers(self.login("edu_teacher")),
        )
        self.assertEqual(created.status_code, 201, created.content)
        leave_id = created.json()["id"]
        document_id = f"LEAVE-DOC-{leave_id}"
        admin_headers = self.headers(self.login("edu_manager"))

        updated = self.client.patch(
            f"/api/v1/leave/requests/{leave_id}",
            data=json.dumps({
                "type": "반차",
                "startDate": "2026-09-09",
                "endDate": "2026-09-09",
                "days": 1,
                "reason": "수정 후",
            }),
            content_type="application/json",
            **admin_headers,
        )

        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.json()["type"], "반차")
        self.assertEqual(updated.json()["days"], 0.5)
        document = ApprovalDocument.objects.get(public_id=document_id)
        self.assertEqual(document.title, "교육강사 반차 신청")
        self.assertIn("사용 일수: 0.5일", document.content)
        self.assertIn("신청 사유: 수정 후", document.content)

        deleted = self.client.delete(
            f"/api/v1/leave/requests/{leave_id}",
            **admin_headers,
        )

        self.assertEqual(deleted.status_code, 200, deleted.content)
        self.assertFalse(LeaveRequest.objects.filter(public_id=leave_id).exists())
        self.assertFalse(ApprovalDocument.objects.filter(public_id=document_id).exists())

    def test_regular_user_cannot_update_or_delete_leave(self):
        leave = LeaveRequest.objects.create(
            public_id="LEAVE-ADMIN-ONLY",
            user=User.objects.get(username="edu_teacher"),
            leave_type="연차",
            start_date=date(2026, 9, 10),
            end_date=date(2026, 9, 10),
            days=1,
            reason="권한 확인",
        )
        user_headers = self.headers(self.login("edu_teacher"))
        payload = json.dumps({
            "type": "반차",
            "startDate": "2026-09-10",
            "endDate": "2026-09-10",
            "days": 0.5,
            "reason": "권한 없음",
        })

        updated = self.client.patch(
            f"/api/v1/leave/requests/{leave.public_id}",
            data=payload,
            content_type="application/json",
            **user_headers,
        )
        deleted = self.client.delete(
            f"/api/v1/leave/requests/{leave.public_id}",
            **user_headers,
        )

        self.assertEqual(updated.status_code, 403)
        self.assertEqual(deleted.status_code, 403)
        self.assertTrue(LeaveRequest.objects.filter(pk=leave.pk).exists())

    def test_department_leave_approval_line_is_applied_in_order(self):
        teacher = User.objects.select_related("department").get(username="edu_teacher")
        setting = PortalSetting.load()
        setting.leave_approval_lines = {
            teacher.department.name: ["edu_manager", "ceo"],
        }
        setting.save(update_fields=["leave_approval_lines", "updated_at"])

        response = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "type": "연차",
                "startDate": "2026-09-04",
                "endDate": "2026-09-04",
                "days": 1,
                "reason": "부서별 결재 테스트",
            }),
            content_type="application/json",
            **self.headers(self.login("edu_teacher")),
        )
        self.assertEqual(response.status_code, 201, response.content)
        leave_id = response.json()["id"]
        self.assertEqual(
            [step["userId"] for step in response.json()["approvalLine"]],
            ["edu_manager", "ceo"],
        )

        early_final = self.client.post(
            f"/api/v1/leave/requests/{leave_id}/approve",
            data="{}",
            content_type="application/json",
            **self.headers(self.login("ceo")),
        )
        self.assertEqual(early_final.status_code, 403, early_final.content)

        first = self.client.post(
            f"/api/v1/leave/requests/{leave_id}/approve",
            data="{}",
            content_type="application/json",
            **self.headers(self.login("edu_manager")),
        )
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["status"], "승인대기")
        self.assertEqual(
            [step["status"] for step in first.json()["approvalLine"]],
            ["완료", "진행중"],
        )

        final = self.client.post(
            f"/api/v1/leave/requests/{leave_id}/approve",
            data="{}",
            content_type="application/json",
            **self.headers(self.login("ceo")),
        )
        self.assertEqual(final.status_code, 200, final.content)
        self.assertEqual(final.json()["status"], "승인")
        self.assertEqual(
            [step["status"] for step in final.json()["approvalLine"]],
            ["완료", "완료"],
        )

    def test_leave_summary_uses_completed_service_years(self):
        teacher = User.objects.get(username="edu_teacher")
        teacher.hire_date = date(date.today().year - 5, 1, 1)
        teacher.save(update_fields=["hire_date"])
        setting = PortalSetting.load()
        setting.annual_leave_by_year = {"1": 15, "5": 17, "6": 18, "10": 20}
        setting.save(update_fields=["annual_leave_by_year", "updated_at"])

        response = self.client.get(
            "/api/v1/leave/summary",
            **self.headers(self.login("edu_teacher")),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["serviceYear"], 5)
        self.assertEqual(response.json()["entitlement"], 17)

    def test_leave_summary_resets_usage_on_january_first(self):
        teacher = User.objects.get(username="edu_teacher")
        teacher.leave_requests.all().delete()
        today = date.today()
        teacher.hire_date = date(today.year - 5, 1, 1)
        teacher.save(update_fields=["hire_date"])
        setting = PortalSetting.load()
        setting.annual_leave_by_year = {"1": 15, "5": 17}
        setting.save(update_fields=["annual_leave_by_year", "updated_at"])
        LeaveRequest.objects.create(
            public_id="LEAVE-LAST-YEAR",
            user=teacher,
            leave_type="연차",
            start_date=date(today.year - 1, 12, 31),
            end_date=date(today.year - 1, 12, 31),
            days=2,
            status=LeaveRequest.Status.APPROVED,
        )
        LeaveRequest.objects.create(
            public_id="LEAVE-THIS-YEAR",
            user=teacher,
            leave_type="연차",
            start_date=date(today.year, 1, 1),
            end_date=date(today.year, 1, 1),
            days=1,
            status=LeaveRequest.Status.PENDING,
        )

        response = self.client.get(
            "/api/v1/leave/summary",
            **self.headers(self.login("edu_teacher")),
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["used"], 0)
        self.assertEqual(response.json()["pending"], 1)
        self.assertEqual(response.json()["remaining"], 16)

    def test_leave_summary_uses_monthly_leave_before_first_anniversary(self):
        teacher = User.objects.get(username="edu_teacher")
        teacher.leave_requests.all().delete()
        today = date.today()
        teacher.hire_date = date(today.year, 1, 1)
        teacher.save(update_fields=["hire_date"])
        setting = PortalSetting.load()
        setting.monthly_leave_per_month = 2
        setting.save(update_fields=["monthly_leave_per_month", "updated_at"])

        response = self.client.get(
            "/api/v1/leave/summary",
            **self.headers(self.login("edu_teacher")),
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["serviceYear"], 1)
        self.assertEqual(response.json()["entitlement"], (today.month - 1) * 2)
        self.assertEqual(response.json()["remaining"], (today.month - 1) * 2)

    def test_manual_leave_applies_only_to_its_year(self):
        teacher = User.objects.get(username="edu_teacher")
        teacher.leave_requests.all().delete()
        today = date.today()
        teacher.hire_date = date(today.year - 3, 1, 1)
        teacher.save(update_fields=["hire_date"])
        admin = self.headers(self.login("edu_manager"))
        url = "/api/v1/organization/employees/edu_teacher"

        def patch(body):
            response = self.client.patch(
                url, data=json.dumps(body), content_type="application/json", **admin
            )
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()["user"]

        def entitlement():
            response = self.client.get(
                "/api/v1/leave/summary", **self.headers(self.login("edu_teacher"))
            )
            return response.json()["entitlement"]

        automatic = entitlement()
        patch({
            "annualLeaveDays": 21, "annualLeaveYear": today.year,
            "monthlyLeaveDays": 2.5, "monthlyLeaveYear": today.year,
        })
        self.assertEqual(entitlement(), 23.5)

        # 연도 없이 보내는 이전 버전 앱은 직접 입력값을 바꾸지 못한다.
        self.assertEqual(patch({"annualLeaveDays": 15})["annualLeaveDays"], 21.0)

        patch({"annualLeaveYear": today.year - 1, "annualLeaveDays": 21,
               "monthlyLeaveDays": None, "monthlyLeaveYear": None})
        self.assertEqual(entitlement(), automatic)

    def test_regular_user_cannot_self_approve_direct_leave(self):
        token = self.login("edu_teacher")
        response = self.client.post(
            "/api/v1/leave/requests",
            data=json.dumps({
                "type": "연차", "startDate": "2026-09-03", "endDate": "2026-09-03",
                "days": 1, "reason": "개인 일정", "directEntry": True,
            }),
            content_type="application/json",
            **self.headers(token),
        )
        self.assertEqual(response.status_code, 403)

    def test_board_room_admin_can_update_members_and_regular_user_cannot(self):
        admin = User.objects.get(username="edu_manager")
        teacher = User.objects.get(username="edu_teacher")
        room = SharedRoom.objects.create(name="기존 방", creator=admin)
        room.members.add(teacher)
        denied = self.client.patch(
            f"/api/v1/board/rooms/{room.pk}", data=json.dumps({"name": "변경"}),
            content_type="application/json", **self.headers(self.login(teacher.username)),
        )
        self.assertEqual(denied.status_code, 403)
        updated = self.client.patch(
            f"/api/v1/board/rooms/{room.pk}",
            data=json.dumps({"name": "변경된 방", "userIds": [teacher.username]}),
            content_type="application/json", **self.headers(self.login(admin.username)),
        )
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.json(), {"id": room.pk, "name": "변경된 방"})
        self.assertEqual(list(room.members.values_list("username", flat=True)), [teacher.username])

    def test_admin_can_list_all_room_posts_and_open_any_room(self):
        admin = User.objects.get(username="edu_manager")
        teacher = User.objects.get(username="edu_teacher")
        room = SharedRoom.objects.create(name="관리자 전용 방", creator=admin)
        BoardPost.objects.create(title="방 자료", content="내용", author=teacher, room=room)

        response = self.client.get(
            "/api/v1/board/posts", **self.headers(self.login(admin.username)),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([post["title"] for post in response.json()["posts"]], ["방 자료"])

        response = self.client.get(
            f"/api/v1/board/posts?roomId={room.pk}",
            **self.headers(self.login(admin.username)),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["posts"][0]["roomId"], room.pk)

    def test_board_room_delete_cascades_posts_and_forbids_regular_user(self):
        admin = User.objects.get(username="edu_manager")
        teacher = User.objects.get(username="edu_teacher")
        room = SharedRoom.objects.create(name="삭제 방", creator=admin)
        room.members.add(teacher)
        post = BoardPost.objects.create(title="자료", content="내용", author=teacher, room=room)
        denied = self.client.delete(
            f"/api/v1/board/rooms/{room.pk}", **self.headers(self.login(teacher.username)),
        )
        self.assertEqual(denied.status_code, 403)
        deleted = self.client.delete(
            f"/api/v1/board/rooms/{room.pk}", **self.headers(self.login(admin.username)),
        )
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(SharedRoom.objects.filter(pk=room.pk).exists())
        self.assertFalse(BoardPost.objects.filter(pk=post.pk).exists())
        self.assertEqual(self.client.get(f"/api/v1/board/posts/{post.pk}", **self.headers(self.login(admin.username))).status_code, 404)

    @override_settings(DEV_ALLOW_ANONYMOUS=False)
    def test_protected_endpoint_rejects_anonymous_requests(self):
        response = self.client.get("/api/v1/organization/employees")
        self.assertEqual(response.status_code, 401)


class EmployeeAffiliationAndMonthlyAttendanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def setUp(self):
        response = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"id": "edu_manager", "password": "1234"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.headers = {"HTTP_AUTHORIZATION": f"Bearer {response.json()['token']}"}

    def test_affiliation_update_persists_in_bootstrap(self):
        response = self.client.patch(
            "/api/v1/organization/employees/edu_teacher",
            data=json.dumps({"affiliation": "현장직"}),
            content_type="application/json",
            **self.headers,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["user"]["affiliation"], "현장직")
        bootstrap = self.client.get("/api/v1/bootstrap", **self.headers).json()
        account = next(a for a in bootstrap["accounts"] if a["id"] == "edu_teacher")
        self.assertEqual(account["affiliation"], "현장직")

    def test_monthly_attendance_group_filters_by_affiliation(self):
        User.objects.filter(username="edu_teacher").update(affiliation="현장직")
        for employee_id in ("edu_teacher", "edu_manager"):
            saved = self.client.put(
                "/api/v1/attendance/monthly",
                data=json.dumps({
                    "year": 2026, "month": 3, "employeeId": employee_id,
                    "day": 2, "code": "연",
                }),
                content_type="application/json",
                **self.headers,
            )
            self.assertEqual(saved.status_code, 200, saved.content)
        response = self.client.get(
            "/api/v1/attendance/monthly",
            {"year": 2026, "month": 3, "group": "현장직"},
            **self.headers,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            [record["employeeId"] for record in response.json()["records"]],
            ["edu_teacher"],
        )


class AttendanceArchiveTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def login(self, username):
        response = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"id": username, "password": "1234"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        return {"HTTP_AUTHORIZATION": f"Bearer {response.json()['token']}"}

    def snapshot(self, code="사"):
        return {
            "employees": [{"id": "edu_teacher", "name": "교사", "position": "사원"}],
            "months": {"1": {"days": 2, "codes": {"edu_teacher": [code, "휴"]}}},
        }

    def test_archive_create_list_detail_overwrite_and_delete(self):
        headers = self.login("edu_manager")
        created = self.client.post(
            "/api/v1/attendance/archives",
            data=json.dumps({"year": 2026, "group": "전체", "snapshot": self.snapshot()}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(created.status_code, 201, created.content)
        archive_id = created.json()["id"]

        overwritten = self.client.post(
            "/api/v1/attendance/archives",
            data=json.dumps({"year": 2026, "group": "전체", "snapshot": self.snapshot("연")}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(overwritten.status_code, 200, overwritten.content)
        self.assertEqual(overwritten.json()["id"], archive_id)

        listed = self.client.get("/api/v1/attendance/archives", **headers).json()["items"]
        self.assertEqual([(item["year"], item["group"]) for item in listed], [(2026, "전체")])
        self.assertNotIn("snapshot", listed[0])

        detail = self.client.get(f"/api/v1/attendance/archives/{archive_id}", **headers)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["snapshot"]["months"]["1"]["codes"]["edu_teacher"], ["연", "휴"])

        deleted = self.client.delete(f"/api/v1/attendance/archives/{archive_id}", **headers)
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.client.get("/api/v1/attendance/archives", **headers).json()["items"], [])

    def test_archive_requires_manager_and_valid_snapshot(self):
        employee = self.login("edu_teacher")
        self.assertEqual(self.client.get("/api/v1/attendance/archives", **employee).status_code, 403)
        manager = self.login("edu_manager")
        invalid = self.client.post(
            "/api/v1/attendance/archives",
            data=json.dumps({"year": 2026, "snapshot": {"months": {"13": {}}, "employees": []}}),
            content_type="application/json",
            **manager,
        )
        self.assertEqual(invalid.status_code, 400, invalid.content)
