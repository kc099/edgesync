from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from rest_framework.test import APIClient

from .models import MosquittoACL, MosquittoUser


class MqttAuthOnSqliteTests(TestCase):
    """MQTT credentials/ACL endpoints write the tables mosquitto-go-auth reads."""

    def setUp(self):
        self.user = User.objects.create_user("iot", "iot@example.com", "pw-123456789")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def set_password(self, username="iot_user", password="secret-pass-1"):
        return self.client.post("/api/mqtt/set-password/", {"username": username, "password": password}, format="json")

    def go_auth(self, sql, params):
        # The exact queries from mosquitto_server.conf
        with connection.cursor() as c:
            c.execute(sql.replace("?", "%s"), params)
            return c.fetchall()

    def test_credentials_acls_and_cleanup(self):
        r = self.set_password()
        self.assertEqual(r.status_code, 200, r.content)
        rows = self.go_auth("SELECT password FROM mosquitto_users WHERE username = ? LIMIT 1", ["iot_user"])
        self.assertTrue(rows[0][0].startswith("PBKDF2$sha512$100000$"))
        self.assertEqual(MosquittoUser.objects.get().user, self.user)

        # password change updates in place
        old = rows[0][0]
        self.assertEqual(self.set_password(password="another-pass-2").status_code, 200)
        self.assertNotEqual(MosquittoUser.objects.get().password, old)
        self.assertEqual(MosquittoUser.objects.count(), 1)

        r = self.client.post("/api/acls/", {"topicPattern": "iot/iot_user/#", "accessType": 3}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.client.get("/api/acls/").json(), [
            {"id": "iot_user:iot/iot_user/#", "topicPattern": "iot/iot_user/#", "accessType": 3}
        ])
        self.assertEqual(
            self.go_auth("SELECT topic FROM mosquitto_acls WHERE username = ? AND rw = ?", ["iot_user", 3]),
            [("iot/iot_user/#",)],
        )

        info = self.client.get("/api/mqtt/user-info/").json()
        self.assertEqual((info["username"], info["hasPassword"]), ("iot_user", True))

        self.assertEqual(self.client.delete("/api/acls/iot_user:iot/iot_user/%23/").status_code, 204)
        self.assertEqual(MosquittoACL.objects.count(), 0)

        r = self.client.delete("/api/mqtt/delete-hosted/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["deleted"]["user"], 1)
        self.assertFalse(MosquittoUser.objects.exists())

    def test_username_taken_by_someone_else(self):
        self.set_password()
        other = User.objects.create_user("other", "o@example.com", "pw-123456789")
        self.client.force_authenticate(other)
        r = self.set_password()
        self.assertEqual(r.status_code, 400)
        self.assertIn("already exists", r.json()["error"])
