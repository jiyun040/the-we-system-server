import base64
import binascii
import uuid

from django.core.files.base import ContentFile
from django.db import migrations


def move_json_attachments_to_files(apps, schema_editor):
    """게시글 JSON 칸의 base64 첨부를 BoardAttachment 파일로 옮긴다."""
    BoardPost = apps.get_model("core", "BoardPost")
    BoardAttachment = apps.get_model("core", "BoardAttachment")
    for post in BoardPost.objects.exclude(attachments=[]).iterator():
        remaining = []
        for item in post.attachments or []:
            if not isinstance(item, dict):
                continue
            try:
                decoded = base64.b64decode(str(item.get("base64Data") or ""), validate=True)
            except (ValueError, binascii.Error):
                decoded = b""
            if not decoded:
                # 읽을 수 없는 항목은 지우지 않고 남겨 둔다.
                remaining.append(item)
                continue
            attachment = BoardAttachment(
                post_id=post.pk,
                name=(str(item.get("name") or "").strip() or "첨부파일")[:255],
                mime_type=str(item.get("mimeType") or "application/octet-stream")[:120],
                size=len(decoded),
            )
            # 마이그레이션 모델에서는 upload_to 함수 대신 경로를 직접 정한다.
            attachment.file.save(
                f"board-attachments/{post.pk}/{uuid.uuid4().hex}",
                ContentFile(decoded),
                save=False,
            )
            attachment.save()
        post.attachments = remaining
        post.save(update_fields=["attachments"])


def move_files_back_to_json(apps, schema_editor):
    BoardPost = apps.get_model("core", "BoardPost")
    BoardAttachment = apps.get_model("core", "BoardAttachment")
    for post in BoardPost.objects.filter(attachment_files__isnull=False).distinct().iterator():
        restored = list(post.attachments or [])
        for attachment in BoardAttachment.objects.filter(post_id=post.pk).order_by("id"):
            with attachment.file.open("rb") as source:
                encoded = base64.b64encode(source.read()).decode("ascii")
            restored.append({
                "name": attachment.name,
                "mimeType": attachment.mime_type,
                "base64Data": encoded,
            })
            attachment.file.delete(save=False)
            attachment.delete()
        post.attachments = restored
        post.save(update_fields=["attachments"])


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0038_boardattachment"),
    ]

    operations = [
        migrations.RunPython(move_json_attachments_to_files, move_files_back_to_json),
    ]
