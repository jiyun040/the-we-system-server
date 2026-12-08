import json
from datetime import date

from django.core.management import call_command
from django.test import TestCase

from core.models import LeaveRequest, User


class LeaveRejectionAcknowledgeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        cls.requester = User.objects.get(username="edu_teacher")
        cls.final_approver = User.objects.get(username="edu_manager")
        cls.leave = LeaveRequest.objects.create(
            public_id="LEV-REJECTED", user=cls.requester, leave_type="연차",
            start_date=date(2026, 12, 15), end_date=date(2026, 12, 15), days=1,
            status=LeaveRequest.Status.REJECTED, rejection_reason="테스트 결재",
            approval_line=[{"userId": cls.final_approver.username, "name": "최종 결재자"}],
        )

    def _headers(self, username):
        token = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"id": username, "password": "1234"}),
            content_type="application/json",
        ).json()["token"]
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def _acknowledged_ids(self, headers):
        response = self.client.get("/api/v1/bootstrap", **headers)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["acknowledgedLeaveRejectionIds"]

    def test_final_approver_acknowledges_rejection_only_for_own_account(self):
        approver = self._headers(self.final_approver.username)
        self.assertEqual(self._acknowledged_ids(approver), [])

        for _ in range(2):
            response = self.client.post(
                "/api/v1/leave/requests/LEV-REJECTED/acknowledge-rejection", **approver
            )
            self.assertEqual(response.status_code, 200, response.content)

        self.assertEqual(self._acknowledged_ids(approver), ["LEV-REJECTED"])
        self.leave.refresh_from_db()
        self.assertEqual(self.leave.rejection_acknowledged_by, [self.final_approver.username])
        self.assertFalse(self.leave.acknowledged)
        self.assertEqual(self._acknowledged_ids(self._headers(self.requester.username)), [])

    def test_unrelated_account_cannot_acknowledge(self):
        outsider = User.objects.filter(is_staff=False).exclude(
            username__in=[self.requester.username, self.final_approver.username, "ceo"]
        ).first()
        outsider.set_password("1234")
        outsider.save()
        response = self.client.post(
            "/api/v1/leave/requests/LEV-REJECTED/acknowledge-rejection",
            **self._headers(outsider.username),
        )
        self.assertEqual(response.status_code, 404, response.content)
        self.leave.refresh_from_db()
        self.assertEqual(self.leave.rejection_acknowledged_by, [])

    def test_only_rejected_leave_can_be_acknowledged(self):
        LeaveRequest.objects.filter(pk=self.leave.pk).update(status=LeaveRequest.Status.PENDING)
        response = self.client.post(
            "/api/v1/leave/requests/LEV-REJECTED/acknowledge-rejection",
            **self._headers(self.final_approver.username),
        )
        self.assertEqual(response.status_code, 400, response.content)
