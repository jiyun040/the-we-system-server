import json
from datetime import date, timedelta
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from core import views_notices
from core.models import ApprovalDocument, ApprovalStep, LeaveRequest, Notice, User
from core.views_approvals import can_read, readable_documents_q
from core.views_leave import can_view_leave, viewable_leaves_q


class BootstrapPrefilterTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        cls.drafter = User.objects.get(username="edu_manager")
        cls.reader = User.objects.filter(is_staff=False, department__isnull=False).exclude(
            pk=cls.drafter.pk
        ).exclude(username="ceo").first()
        department = cls.reader.department.name

        def document(public_id, **fields):
            fields.setdefault("department_name", cls.drafter.department.name)
            return ApprovalDocument.objects.create(
                public_id=public_id, title=public_id, drafter=cls.drafter,
                form_name="업무기안", status=ApprovalDocument.Status.PENDING, **fields,
            )

        document("APR-RECEIVER", receivers=[department])
        document("APR-REFERENCE", references=[cls.reader.display_name])
        document("APR-VIEWER", viewers=[cls.reader.username])
        document("APR-DEPT-OPEN", department_name=department, department_visible=True)
        document("APR-DEPT-CLOSED", department_name=department, department_visible=False)
        document("APR-SIMILAR-NAME", receivers=[f"{department}2팀"])
        document("APR-OTHER", receivers=["관계없는부서"])
        approver_document = document("APR-APPROVER")
        ApprovalStep.objects.create(
            document=approver_document, order=0, approver=cls.reader,
            name=cls.reader.display_name, status="대기",
        )

        def leave(public_id, user, approval_line):
            return LeaveRequest.objects.create(
                public_id=public_id, user=user, leave_type="연차",
                start_date=date(2026, 12, 10), end_date=date(2026, 12, 10), days=1,
                approval_line=approval_line,
            )

        leave("LEV-OWN", cls.reader, [])
        leave("LEV-APPROVER", cls.drafter, [{"userId": cls.reader.username, "name": "결재자"}])
        leave("LEV-OTHER", cls.drafter, [{"userId": "someone_else"}])
        leave("LEV-PREFIX", cls.drafter, [{"userId": f"{cls.reader.username}_x"}])

    def _readable_ids(self, user):
        everything = [
            document.public_id
            for document in ApprovalDocument.objects.prefetch_related("steps")
            if can_read(user, document)
        ]
        rows = ApprovalDocument.objects.prefetch_related("steps")
        condition = readable_documents_q(user)
        if condition is not None:
            rows = rows.filter(condition)
        filtered = [document.public_id for document in rows if can_read(user, document)]
        return sorted(everything), sorted(filtered)

    def _viewable_ids(self, user):
        everything = [
            leave.public_id for leave in LeaveRequest.objects.all() if can_view_leave(user, leave)
        ]
        rows = LeaveRequest.objects.all()
        condition = viewable_leaves_q(user)
        if condition is not None:
            rows = rows.filter(condition)
        filtered = [leave.public_id for leave in rows if can_view_leave(user, leave)]
        return sorted(everything), sorted(filtered)

    def test_prefilter_keeps_same_documents_and_leaves_for_every_account(self):
        for user in User.objects.select_related("department"):
            with self.subTest(user=user.username):
                everything, filtered = self._readable_ids(user)
                self.assertEqual(filtered, everything)
                everything, filtered = self._viewable_ids(user)
                self.assertEqual(filtered, everything)

    def test_reader_sees_only_related_documents_and_leaves(self):
        _, documents = self._readable_ids(self.reader)
        for public_id in ("APR-RECEIVER", "APR-REFERENCE", "APR-VIEWER", "APR-DEPT-OPEN", "APR-APPROVER"):
            self.assertIn(public_id, documents)
        for public_id in ("APR-DEPT-CLOSED", "APR-SIMILAR-NAME", "APR-OTHER"):
            self.assertNotIn(public_id, documents)

        _, leaves = self._viewable_ids(self.reader)
        self.assertIn("LEV-OWN", leaves)
        self.assertIn("LEV-APPROVER", leaves)
        self.assertNotIn("LEV-OTHER", leaves)
        self.assertNotIn("LEV-PREFIX", leaves)

    def test_bootstrap_returns_same_documents_as_full_scan(self):
        login = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"id": self.reader.username, "password": "1234"}),
            content_type="application/json",
        )
        self.assertEqual(login.status_code, 200, login.content)
        response = self.client.get(
            "/api/v1/bootstrap", HTTP_AUTHORIZATION=f"Bearer {login.json()['token']}"
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        everything, _ = self._readable_ids(self.reader)
        self.assertEqual(sorted(item["id"] for item in payload["documents"]), everything)
        everything, _ = self._viewable_ids(self.reader)
        self.assertEqual(sorted(item["id"] for item in payload["leaveRequests"]), everything)


class BootstrapDraftPurgeTests(TestCase):
    def setUp(self):
        views_notices._last_bootstrap_purge = None
        self.addCleanup(setattr, views_notices, "_last_bootstrap_purge", None)

    def test_bootstrap_purges_expired_drafts_at_most_every_ten_minutes(self):
        with mock.patch.object(views_notices, "purge_expired_drafts") as purge, \
                mock.patch.object(views_notices.time, "monotonic") as monotonic:
            monotonic.return_value = 1000.0
            views_notices.purge_expired_drafts_periodically()
            monotonic.return_value = 1000.0 + 9 * 60
            views_notices.purge_expired_drafts_periodically()
            self.assertEqual(purge.call_count, 1)

            monotonic.return_value = 1000.0 + 10 * 60
            views_notices.purge_expired_drafts_periodically()
            self.assertEqual(purge.call_count, 2)

    def test_first_call_still_deletes_expired_drafts(self):
        author = User.objects.create_user(username="notice_author", password="x")
        notice = Notice.objects.create(title="임시", content="", author=author, is_draft=True)
        Notice.objects.filter(pk=notice.pk).update(
            updated_at=timezone.now() - views_notices.DRAFT_LIFETIME - timedelta(minutes=1)
        )

        views_notices.purge_expired_drafts_periodically()

        self.assertFalse(Notice.objects.filter(pk=notice.pk).exists())
