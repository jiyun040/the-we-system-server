import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage


class PrivateMediaStorage(FileSystemStorage):
    """권한 확인 후 API로만 내려주는 파일 저장소 (PRIVATE_MEDIA_ROOT)."""

    @property
    def base_location(self):
        return self._value_or_setting(self._location, settings.PRIVATE_MEDIA_ROOT)

    @property
    def location(self):
        return os.path.abspath(self.base_location)


def private_media_storage():
    return PrivateMediaStorage()
