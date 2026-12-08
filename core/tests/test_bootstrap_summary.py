import base64
import json

from django.core.management import call_command
from django.test import TestCase

from core.models import ApprovalAttachment, ApprovalDocument, ApprovalStep, User


class BootstrapSummaryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def setUp(self):
        self.drafter = User.objects.get(username="edu_manager")
        self.document = ApprovalDocument.objects.create(
            public_id="APR-SUMMARY", title="요약 확인", drafter=self.drafter,
            department_name=self.drafter.department.name, form_name="자재구매신청서",
            status=ApprovalDocument.Status.PENDING, can_edit=False,
            form_fields={"materialPhotoBefore": "data:image/png;base64,AAAA", "note": "메모"},
        )
        ApprovalStep.objects.create(document=self.document, order=0, approver=self.drafter,
                                    name=self.drafter.display_name, status="완료")
        self.payload = base64.b64encode(b"x" * 300).decode()
        ApprovalAttachment.objects.create(
            document=self.document, name="견적서.pdf", mime_type="application/pdf",
            base64_data=self.payload,
        )
        token = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"id": "edu_manager", "password": "1234"}),
            content_type="application/json",
        ).json()["token"]
        self.headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_bootstrap_omits_attachment_payload_and_photo_data(self):
        response = self.client.get("/api/v1/bootstrap", **self.headers)
        self.assertEqual(response.status_code, 200, response.content)
        document = next(item for item in response.json()["documents"] if item["id"] == "APR-SUMMARY")
        self.assertTrue(document["detailOmitted"])
        self.assertTrue(document["updatedAt"])
        self.assertEqual(document["attachments"], [{
            "name": "견적서.pdf", "mimeType": "application/pdf", "base64Data": "", "size": 300,
        }])
        self.assertEqual(document["formFields"]["materialPhotoBefore"], "")
        self.assertEqual(document["formFields"]["note"], "메모")

    def test_document_detail_keeps_full_payload(self):
        response = self.client.get("/api/v1/approvals/documents/APR-SUMMARY", **self.headers)
        self.assertEqual(response.status_code, 200, response.content)
        document = response.json()
        self.assertNotIn("detailOmitted", document)
        self.assertEqual(document["attachments"][0]["base64Data"], self.payload)
        self.assertEqual(document["formFields"]["materialPhotoBefore"], "data:image/png;base64,AAAA")
