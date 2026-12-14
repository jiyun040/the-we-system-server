import json
from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from core.admin_access import (
    DESIGNATED_ADMIN_DEPARTMENT,
    DESIGNATED_ADMIN_NAME,
    DESIGNATED_ADMIN_POSITION,
    DESIGNATED_ADMIN_USERNAME,
)
from core.models import Department, Notice, User


class NoticeUnpublishRetentionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        department, _ = Department.objects.get_or_create(name=DESIGNATED_ADMIN_DEPARTMENT)
        User.objects.create_user(
            username=DESIGNATED_ADMIN_USERNAME,
            password="safe-password-1234",
            first_name=DESIGNATED_ADMIN_NAME,
            department=department,
            position=DESIGNATED_ADMIN_POSITION,
            is_staff=True,
        )

    def setUp(self):
        response = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"id": DESIGNATED_ADMIN_USERNAME, "password": "safe-password-1234"}),
            content_type="application/json",
        )
        self.headers = {"HTTP_AUTHORIZATION": f"Bearer {response.json()['token']}"}

    def test_unpublished_notice_survives_draft_expiry(self):
        payload = {"title": "게시 공지", "content": "내용", "isDraft": False}
        created = self.client.post(
            "/api/v1/notices", data=json.dumps(payload),
            content_type="application/json", **self.headers,
        )
        notice_id = created.json()["id"]
        # 현재 클라이언트의 '미개시' 요청 본문 그대로
        unpublished = self.client.patch(
            f"/api/v1/notices/{notice_id}",
            data=json.dumps({**payload, "isPinned": False, "isDraft": True, "isPublished": False}),
            content_type="application/json", **self.headers,
        )
        self.assertEqual(unpublished.status_code, 200, unpublished.content)
        Notice.objects.filter(pk=notice_id).update(updated_at=timezone.now() - timedelta(days=8))

        self.client.get("/api/v1/notices", **self.headers)

        self.assertTrue(Notice.objects.filter(pk=notice_id).exists())
        self.assertFalse(unpublished.json()["isDraft"])
        self.assertFalse(unpublished.json()["isPublished"])

    def test_unpublished_notice_is_hidden_from_employees_until_republished(self):
        login = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"id": "edu_teacher", "password": "1234"}),
            content_type="application/json",
        )
        employee = {"HTTP_AUTHORIZATION": f"Bearer {login.json()['token']}"}
        created = self.client.post(
            "/api/v1/notices",
            data=json.dumps({
                "title": "공지", "content": "내용",
                "attachments": [{"name": "a.txt", "mimeType": "text/plain", "base64Data": "YQ=="}],
            }),
            content_type="application/json", **self.headers,
        ).json()
        url = f"/api/v1/notices/{created['id']}"
        attachment_url = f"{url}/attachments/{created['attachments'][0]['id']}"

        def employee_ids():
            rows = self.client.get("/api/v1/bootstrap", **employee).json()["notices"]
            return [row["id"] for row in rows]

        def patch(body):
            response = self.client.patch(
                url, data=json.dumps(body), content_type="application/json", **self.headers,
            )
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()

        self.assertFalse(patch({"isDraft": False, "isPublished": False})["isPublished"])
        self.assertNotIn(created["id"], employee_ids())
        self.assertEqual(self.client.get(attachment_url, **employee).status_code, 404)
        self.assertEqual(self.client.get(attachment_url, **self.headers).status_code, 200)
        # isPublished를 생략한 수정은 미개시 상태 유지
        self.assertFalse(patch({"title": "수정"})["isPublished"])
        self.assertTrue(patch({"isDraft": False, "isPublished": True})["isPublished"])
        self.assertIn(created["id"], employee_ids())
