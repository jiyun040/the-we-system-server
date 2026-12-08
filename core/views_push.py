import hashlib
import logging
import os
from concurrent.futures import ThreadPoolExecutor

from django.db import close_old_connections, connection, transaction
from django.http import JsonResponse

from .api import ApiError, endpoint, parse_json
from .models import DevicePushToken


logger = logging.getLogger(__name__)

_push_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="push")


@endpoint(["POST", "DELETE"])
def device_tokens(request):
    data = parse_json(request)
    token = str(data.get("token") or "").strip()
    if not token or len(token) > 4096:
        raise ApiError("알림 기기 토큰을 확인해 주세요.")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    platform = str(data.get("platform") or "").strip().lower()[:20]
    if request.method == "DELETE":
        DevicePushToken.objects.filter(user=request.api_user, token_hash=token_hash).delete()
        return JsonResponse({"deleted": True})
    with transaction.atomic():
        DevicePushToken.objects.update_or_create(
            token_hash=token_hash,
            defaults={"token": token, "user": request.api_user, "platform": platform},
        )
        if platform == "web":
            DevicePushToken.objects.filter(
                user=request.api_user, platform=platform
            ).exclude(token_hash=token_hash).delete()
    return JsonResponse({"registered": True})


def notify_users(user_ids, title, body, *, route="/"):
    user_ids = {user_id for user_id in user_ids if user_id}
    if not user_ids:
        return

    def send():
        credentials_path = os.getenv("FIREBASE_SERVICE_ACCOUNT", "").strip()
        if not credentials_path:
            return
        try:
            import firebase_admin
            from firebase_admin import credentials, messaging

            if not firebase_admin._apps:
                firebase_admin.initialize_app(credentials.Certificate(credentials_path))
            devices = list(
                DevicePushToken.objects.filter(
                    user_id__in=user_ids, user__is_active=True
                ).values_list("token", "platform").distinct()
            )
            if not devices:
                return
            for platform in ("web", "mobile"):
                tokens = list(dict.fromkeys(
                    token for token, device_platform in devices
                    if (device_platform == "web") == (platform == "web")
                ))
                if not tokens:
                    continue
                message = messaging.MulticastMessage(
                    notification=(None if platform == "web" else messaging.Notification(title=title, body=body)),
                    data={"route": route, "title": title, "body": body},
                    tokens=tokens,
                )
                response = messaging.send_each_for_multicast(message)
                for token, result in zip(tokens, response.responses):
                    if not result.success and isinstance(result.exception, messaging.UnregisteredError):
                        DevicePushToken.objects.filter(token=token).delete()
        except Exception:
            logger.exception("푸시 알림을 전송하지 못했습니다")

    def send_in_background():
        close_old_connections()
        try:
            send()
        finally:
            connection.close()

    def enqueue():
        try:
            _push_executor.submit(send_in_background)
        except RuntimeError:
            send()

    transaction.on_commit(enqueue)
