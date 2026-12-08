import json

from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.test import TestCase

from core.models import User


class PasswordHashingTests(TestCase):
    def test_new_passwords_use_argon2(self):
        user = User.objects.create_user(username="argon-new", password="pw-1234-test")
        self.assertTrue(user.password.startswith("argon2$argon2id$"))

    def test_existing_pbkdf2_password_still_logs_in_and_is_upgraded(self):
        user = User.objects.create(username="legacy-user", is_active=True)
        user.password = PBKDF2PasswordHasher().encode("legacy-pw-1234", "legacysalt1234")
        user.save(update_fields=["password"])

        response = self.client.post(
            "/api/v1/auth/login",
            data=json.dumps({"id": "legacy-user", "password": "legacy-pw-1234"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        user.refresh_from_db()
        self.assertTrue(user.password.startswith("argon2$argon2id$"))
        self.assertTrue(user.check_password("legacy-pw-1234"))
