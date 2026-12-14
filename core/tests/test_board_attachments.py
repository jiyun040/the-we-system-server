import base64
import json
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from django.apps import apps
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings

from core.models import BoardAttachment, BoardAttachmentUpload, BoardPost, Department, SharedRoom, User


@override_settings(DEV_ALLOW_ANONYMOUS=False)
class BoardAttachmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        cls.teacher = User.objects.get(username="edu_teacher")
        cls.outsider = User.objects.create_user(
            username="board-outsider",
            password="1234",
            first_name="외부직원",
            department=Department.objects.create(name="외부팀"),
        )

    def setUp(self):
        self._media = TemporaryDirectory()
        self.addCleanup(self._media.cleanup)
        settings_override = override_settings(PRIVATE_MEDIA_ROOT=self._media.name)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.room = SharedRoom.objects.create(name="자료 방", creator=self.teacher)

    def login(self, username):
        response = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"id": username, "password": "1234"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        return {"HTTP_AUTHORIZATION": f"Bearer {response.json()['token']}"}

    def create_post(self, headers, **extra):
        response = self.client.post(
            "/api/v1/board/posts",
            data=json.dumps({"title": "자료", "content": "내용", "roomId": self.room.pk, **extra}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def upload(self, headers, post_id, name="견적서.pdf", content=b"pdf-bytes"):
        return self.client.post(
            f"/api/v1/board/posts/{post_id}/attachments",
            {"file": SimpleUploadedFile(name, content, content_type="application/pdf")},
            **headers,
        )

    def test_uploaded_file_is_listed_without_data_and_downloaded_by_members(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)

        uploaded = self.upload(headers, post["id"])
        self.assertEqual(uploaded.status_code, 201, uploaded.content)
        self.assertEqual(
            uploaded.json(),
            {"id": uploaded.json()["id"], "name": "견적서.pdf", "mimeType": "application/pdf", "size": 9},
        )

        listed = self.client.get(f"/api/v1/board/posts?roomId={self.room.pk}", **headers).json()["posts"]
        self.assertEqual(listed[0]["attachments"], [uploaded.json()])
        self.assertNotIn("base64Data", listed[0]["attachments"][0])

        stored = BoardAttachment.objects.get()
        self.assertTrue(Path(stored.file.path).resolve().is_relative_to(Path(self._media.name).resolve()))
        self.assertNotIn("견적서", stored.file.name)

        downloaded = self.client.get(f"/api/v1/board/attachments/{stored.pk}", **headers)
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(b"".join(downloaded.streaming_content), b"pdf-bytes")
        self.assertEqual(downloaded["Content-Type"], "application/pdf")

    def test_non_member_cannot_download_or_upload(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        attachment_id = self.upload(headers, post["id"]).json()["id"]
        outsider = self.login("board-outsider")

        self.assertEqual(
            self.client.get(f"/api/v1/board/attachments/{attachment_id}", **outsider).status_code, 404
        )
        self.assertEqual(self.upload(outsider, post["id"]).status_code, 403)
        self.assertEqual(
            self.client.delete(f"/api/v1/board/attachments/{attachment_id}", **outsider).status_code, 404
        )

    def test_room_member_can_download_but_only_author_can_delete(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        attachment_id = self.upload(headers, post["id"]).json()["id"]
        self.room.members.add(self.outsider)
        member = self.login("board-outsider")

        self.assertEqual(self.client.get(f"/api/v1/board/attachments/{attachment_id}", **member).status_code, 200)
        self.assertEqual(self.client.delete(f"/api/v1/board/attachments/{attachment_id}", **member).status_code, 403)

    def patch_post(self, headers, post_id, **data):
        return self.client.patch(
            f"/api/v1/board/posts/{post_id}",
            data=json.dumps({"title": "변경", "content": "변경 내용", **data}),
            content_type="application/json",
            **headers,
        )

    def test_non_author_cannot_change_post_or_attachments(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        attachment_id = self.upload(headers, post["id"]).json()["id"]
        self.room.members.add(self.outsider)
        member = self.login("board-outsider")

        responses = [
            self.patch_post(member, post["id"]),
            # 이전 앱 방식의 첨부 교체(PATCH attachments)
            self.patch_post(member, post["id"], attachments=[]),
            self.client.delete(f"/api/v1/board/posts/{post['id']}", **member),
            self.upload(member, post["id"]),
            self.start_upload(member, post["id"], 3),
            self.client.delete(f"/api/v1/board/attachments/{attachment_id}", **member),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 403, response.content)
            self.assertIn("작성자만", response.json()["error"]["message"])

        stored = BoardPost.objects.get(pk=post["id"])
        self.assertEqual((stored.title, stored.content), ("자료", "내용"))
        self.assertEqual(list(stored.attachment_files.values_list("pk", flat=True)), [int(attachment_id)])
        self.assertFalse(BoardAttachmentUpload.objects.exists())

    def test_admin_can_change_other_users_post_and_attachments(self):
        post = self.create_post(self.login("edu_teacher"))
        admin = self.login("edu_manager")

        self.assertEqual(self.patch_post(admin, post["id"]).status_code, 200)
        uploaded = self.upload(admin, post["id"])
        self.assertEqual(uploaded.status_code, 201, uploaded.content)
        self.assertEqual(self.start_upload(admin, post["id"], 3).status_code, 201)
        self.assertEqual(
            self.client.delete(f"/api/v1/board/attachments/{uploaded.json()['id']}", **admin).status_code, 204
        )
        self.assertEqual(self.client.delete(f"/api/v1/board/posts/{post['id']}", **admin).status_code, 204)

    def test_post_detail_is_limited_to_users_who_can_see_the_post(self):
        author = self.login("edu_teacher")
        room_post = self.create_post(author)
        outsider = self.login("board-outsider")

        def detail(post_id, headers):
            return self.client.get(f"/api/v1/board/posts/{post_id}", **headers)

        denied = detail(room_post["id"], outsider)
        self.assertEqual(denied.status_code, 403, denied.content)
        self.assertNotIn("content", denied.json())
        self.assertEqual(detail(room_post["id"], author).status_code, 200)
        self.assertEqual(detail(room_post["id"], self.login("edu_manager")).status_code, 200)

        self.room.members.add(self.outsider)
        self.assertEqual(detail(room_post["id"], outsider).status_code, 200)

        public_post = self.create_post(author, roomId=None)
        self.assertEqual(detail(public_post["id"], outsider).status_code, 200)

    def test_attachment_count_and_size_are_limited(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        for index in range(10):
            self.assertEqual(self.upload(headers, post["id"], name=f"{index}.pdf").status_code, 201)

        over_count = self.upload(headers, post["id"], name="11.pdf")
        self.assertEqual(over_count.status_code, 400)
        self.assertIn("10개", over_count.json()["error"]["message"])

        other = self.create_post(headers)
        with mock.patch("core.views_collaboration.BOARD_MULTIPART_MAX_BYTES", 4):
            too_large = self.upload(headers, other["id"], content=b"12345")
        self.assertEqual(too_large.status_code, 400)
        self.assertIn("100MB", too_large.json()["error"]["message"])

    def test_deleting_attachment_or_post_removes_stored_file(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        first = self.upload(headers, post["id"]).json()["id"]
        self.upload(headers, post["id"], name="second.pdf")
        paths = [Path(item.file.path) for item in BoardAttachment.objects.order_by("id")]
        self.assertTrue(all(path.exists() for path in paths))

        self.assertEqual(self.client.delete(f"/api/v1/board/attachments/{first}", **headers).status_code, 204)
        self.assertFalse(paths[0].exists())

        self.assertEqual(self.client.delete(f"/api/v1/board/posts/{post['id']}", **headers).status_code, 204)
        self.assertFalse(paths[1].exists())

    def test_legacy_base64_attachments_are_stored_as_files(self):
        headers = self.login("edu_teacher")
        encoded = base64.b64encode(b"legacy").decode()
        post = self.create_post(
            headers,
            attachments=[{"name": "이전.txt", "mimeType": "text/plain", "base64Data": encoded}],
        )
        self.assertEqual(post["attachments"][0]["name"], "이전.txt")
        self.assertEqual(post["attachments"][0]["size"], 6)

        # 이전 앱은 수정할 때 기존 첨부를 이름만 담아 보낸다.
        added = base64.b64encode(b"added").decode()
        updated = self.client.patch(
            f"/api/v1/board/posts/{post['id']}",
            data=json.dumps({
                "title": "자료",
                "content": "내용",
                "attachments": [
                    {"name": "이전.txt", "mimeType": "text/plain", "base64Data": ""},
                    {"name": "추가.txt", "mimeType": "text/plain", "base64Data": added},
                ],
            }),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual([item["name"] for item in updated.json()["attachments"]], ["이전.txt", "추가.txt"])

        removed = self.client.patch(
            f"/api/v1/board/posts/{post['id']}",
            data=json.dumps({"title": "자료", "content": "내용", "attachments": []}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(removed.json()["attachments"], [])

    def test_patch_without_attachments_keeps_uploaded_files(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        self.upload(headers, post["id"])

        updated = self.client.patch(
            f"/api/v1/board/posts/{post['id']}",
            data=json.dumps({"title": "새 제목", "content": "내용"}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(len(updated.json()["attachments"]), 1)

    def test_migration_moves_json_attachments_to_files_and_back(self):
        post = BoardPost.objects.create(
            title="기존 자료",
            content="내용",
            author=self.teacher,
            room=self.room,
            attachments=[
                {"name": "기존.txt", "mimeType": "text/plain", "base64Data": base64.b64encode(b"old").decode()},
                {"name": "깨진.txt", "mimeType": "text/plain", "base64Data": "!!"},
            ],
        )
        migration = import_module("core.migrations.0039_move_board_attachments_to_files")

        migration.move_json_attachments_to_files(apps, None)

        post.refresh_from_db()
        moved = BoardAttachment.objects.get(post=post)
        self.assertEqual((moved.name, moved.mime_type, moved.size), ("기존.txt", "text/plain", 3))
        with moved.file.open("rb") as source:
            self.assertEqual(source.read(), b"old")
        self.assertEqual([item["name"] for item in post.attachments], ["깨진.txt"])

        migration.move_files_back_to_json(apps, None)

        post.refresh_from_db()
        self.assertFalse(BoardAttachment.objects.filter(post=post).exists())
        self.assertEqual([item["name"] for item in post.attachments], ["깨진.txt", "기존.txt"])


    # ---- 나눠 올리기(크기 제한 없음) ----

    def start_upload(self, headers, post_id, size, name="도면.zip"):
        return self.client.post(
            f"/api/v1/board/posts/{post_id}/uploads",
            data=json.dumps({"name": name, "mimeType": "application/zip", "size": size}),
            content_type="application/json",
            **headers,
        )

    def put_chunk(self, headers, upload_id, offset, content):
        return self.client.put(
            f"/api/v1/board/uploads/{upload_id}?offset={offset}",
            data=content,
            content_type="application/octet-stream",
            **headers,
        )

    def test_chunked_upload_assembles_file_and_skips_resent_chunk(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        started = self.start_upload(headers, post["id"], 10)
        self.assertEqual(started.status_code, 201, started.content)
        self.assertEqual(started.json()["chunkSize"], 8 * 1024 * 1024)
        upload_id = started.json()["uploadId"]

        self.assertEqual(self.put_chunk(headers, upload_id, 0, b"012345").json()["received"], 6)
        # 응답을 못 받아 같은 조각을 다시 보내도 중복으로 붙지 않는다.
        self.assertEqual(self.put_chunk(headers, upload_id, 0, b"012345").json()["received"], 6)
        mismatch = self.put_chunk(headers, upload_id, 8, b"89")
        self.assertEqual(mismatch.status_code, 409)
        self.assertEqual(mismatch.json()["received"], 6)

        early = self.client.post(f"/api/v1/board/uploads/{upload_id}/complete", **headers)
        self.assertEqual(early.status_code, 400)

        self.assertEqual(self.put_chunk(headers, upload_id, 6, b"6789").json()["received"], 10)
        part = Path(self._media.name) / "board-uploads" / f"{upload_id}.part"
        self.assertTrue(part.exists())

        completed = self.client.post(f"/api/v1/board/uploads/{upload_id}/complete", **headers)
        self.assertEqual(completed.status_code, 201, completed.content)
        self.assertEqual(completed.json()["name"], "도면.zip")
        self.assertEqual(completed.json()["size"], 10)
        self.assertFalse(part.exists())
        self.assertFalse(BoardAttachmentUpload.objects.exists())
        stored = BoardAttachment.objects.get()
        with stored.file.open("rb") as source:
            self.assertEqual(source.read(), b"0123456789")

    def test_chunked_upload_has_no_size_limit_but_rejects_empty_files(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        self.assertEqual(self.start_upload(headers, post["id"], 50 * 1024 * 1024 * 1024).status_code, 201)
        empty = self.start_upload(headers, post["id"], 0)
        self.assertEqual(empty.status_code, 400)
        self.assertIn("빈 파일", empty.json()["error"]["message"])

    def test_chunked_upload_is_limited_to_author_and_ten_files(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        self.room.members.add(self.outsider)
        member = self.login("board-outsider")
        self.assertEqual(self.start_upload(member, post["id"], 3).status_code, 403)

        upload_id = self.start_upload(headers, post["id"], 3).json()["uploadId"]
        self.assertEqual(self.put_chunk(member, upload_id, 0, b"abc").status_code, 404)

        for index in range(10):
            self.upload(headers, post["id"], name=f"{index}.pdf")
        over = self.start_upload(headers, post["id"], 3)
        self.assertEqual(over.status_code, 400)
        self.assertIn("10개", over.json()["error"]["message"])

    def test_deleting_post_removes_unfinished_upload_part(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        upload_id = self.start_upload(headers, post["id"], 10).json()["uploadId"]
        self.put_chunk(headers, upload_id, 0, b"01234")
        part = Path(self._media.name) / "board-uploads" / f"{upload_id}.part"
        self.assertTrue(part.exists())

        self.client.delete(f"/api/v1/board/posts/{post['id']}", **headers)

        self.assertFalse(part.exists())

    # ---- 브라우저 직접 다운로드 ----

    def download_link(self, headers, attachment_id):
        return self.client.post(f"/api/v1/board/attachments/{attachment_id}/download-link", **headers)

    def test_download_link_works_without_login_header_for_visible_users_only(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        attachment_id = self.upload(headers, post["id"]).json()["id"]

        link = self.download_link(headers, attachment_id)
        self.assertEqual(link.status_code, 200, link.content)
        url = link.json()["url"]
        self.assertTrue(url.startswith(f"/board/attachments/{attachment_id}/file?token="))

        downloaded = self.client.get(f"/api/v1{url}")
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(b"".join(downloaded.streaming_content), b"pdf-bytes")
        self.assertIn("attachment", downloaded["Content-Disposition"])

        outsider = self.login("board-outsider")
        self.assertEqual(self.download_link(outsider, attachment_id).status_code, 404)

    def test_download_link_is_bound_to_attachment_and_expires(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        first = self.upload(headers, post["id"]).json()["id"]
        second = self.upload(headers, post["id"], name="b.pdf").json()["id"]
        token_url = self.download_link(headers, first).json()["url"]
        token = token_url.split("token=", 1)[1]

        self.assertEqual(self.client.get(f"/api/v1/board/attachments/{second}/file?token={token}").status_code, 403)
        self.assertEqual(self.client.get(f"/api/v1/board/attachments/{first}/file?token=bad").status_code, 403)
        with mock.patch("core.views_collaboration.BOARD_DOWNLOAD_LINK_MAX_AGE", -1):
            self.assertEqual(self.client.get(f"/api/v1{token_url}").status_code, 403)

    def test_nginx_sends_file_when_accel_redirect_is_configured(self):
        headers = self.login("edu_teacher")
        post = self.create_post(headers)
        attachment_id = self.upload(headers, post["id"]).json()["id"]
        stored = BoardAttachment.objects.get(pk=attachment_id)

        with override_settings(PRIVATE_MEDIA_ACCEL_REDIRECT="/_private-media/"):
            response = self.client.get(f"/api/v1/board/attachments/{attachment_id}", **headers)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Accel-Redirect"], f"/_private-media/{stored.file.name}")
        self.assertEqual(response.content, b"")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(response["Content-Type"], "application/pdf")
