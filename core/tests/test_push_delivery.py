from unittest import mock

from django.test import TestCase

from core import views_push


class PushDeliveryTests(TestCase):
    def test_push_is_queued_after_commit_instead_of_sent_in_request(self):
        with mock.patch.object(views_push._push_executor, "submit") as submit:
            with self.captureOnCommitCallbacks(execute=True):
                views_push.notify_users([1], "결재 승인", "앱에서 처리 결과를 확인해 주세요.")
            submit.assert_called_once()

    def test_no_push_is_queued_without_recipients(self):
        with mock.patch.object(views_push._push_executor, "submit") as submit:
            with self.captureOnCommitCallbacks(execute=True):
                views_push.notify_users([None], "결재 승인", "본문")
            submit.assert_not_called()
