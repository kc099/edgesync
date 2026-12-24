from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from .models import PlaySession, Player, Rig, StaffAccount

BASE = "/api/metaracing"


class MetaRacingAPITests(TestCase):
    def setUp(self):
        cache.clear()  # reset throttles
        self.client = APIClient()
        self.staff = StaffAccount(username="desk", display_name="Front Desk")
        self.staff.set_password("correct-horse-1")
        self.staff.save()
        self.rig = Rig(code="rig-1", name="Rig 1")
        self.rig_key = self.rig.set_new_key()
        self.rig.save()

    def register(self, **kw):
        body = {"name": "Asha Rao", "phone": "+91 98765 43210", "email": "Asha@Example.com", **kw}
        return self.client.post(f"{BASE}/players/", body, format="json")

    def staff_token(self):
        r = self.client.post(f"{BASE}/staff/login/", {"username": "desk", "password": "correct-horse-1"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["token"]

    # --- players

    def test_register_normalises_and_returns_token(self):
        r = self.register()
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual(body["player"]["phone"], "9876543210")
        self.assertEqual(body["player"]["email"], "asha@example.com")
        self.assertEqual(body["sessions"], [])
        self.assertTrue(body["token"])

    def test_phone_and_email_are_each_unique(self):
        self.register()
        r = self.register(email="other@example.com")
        self.assertEqual(r.status_code, 400)
        self.assertIn("phone", r.json())
        r = self.register(phone="9123456789", email="ASHA@example.com")
        self.assertEqual(r.status_code, 400)
        self.assertIn("email", r.json())
        self.assertEqual(Player.objects.count(), 1)

    def test_lookup_needs_phone_and_email_of_same_player(self):
        self.register()
        Player.objects.create(name="Other", phone="9123456789", email="other@example.com")
        ok = self.client.post(f"{BASE}/players/lookup/", {"phone": "9876543210", "email": "asha@example.com"}, format="json")
        self.assertEqual(ok.status_code, 200)
        mixed = self.client.post(f"{BASE}/players/lookup/", {"phone": "9876543210", "email": "other@example.com"}, format="json")
        self.assertEqual(mixed.status_code, 404)
        phone_only = self.client.post(f"{BASE}/players/lookup/", {"phone": "9876543210"}, format="json")
        self.assertEqual(phone_only.status_code, 400)

    def test_player_me_shows_only_own_sessions(self):
        token = self.register().json()["token"]
        other = Player.objects.create(name="Other", phone="9123456789", email="other@example.com")
        PlaySession.objects.create(player=other, source="staff", game="F1")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        r = self.client.get(f"{BASE}/players/me/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["sessions"], [])
        self.client.credentials(HTTP_AUTHORIZATION="Bearer garbage")
        self.assertEqual(self.client.get(f"{BASE}/players/me/").status_code, 401)

    # --- rigs

    def test_rig_checkin(self):
        self.register()
        body = {"phone": "9876543210", "game": "Assetto Corsa", "track": "Monza", "best_lap_ms": 107345}
        self.assertEqual(self.client.post(f"{BASE}/rig/checkins/", body, format="json").status_code, 401)
        self.client.credentials(HTTP_X_RIG_KEY=self.rig_key)
        r = self.client.post(f"{BASE}/rig/checkins/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        s = PlaySession.objects.get()
        self.assertEqual((s.rig, s.source, s.best_lap_ms), (self.rig, "rig", 107345))
        self.rig.refresh_from_db()
        self.assertIsNotNone(self.rig.last_seen_at)
        unknown = self.client.post(f"{BASE}/rig/checkins/", {"phone": "9000000000"}, format="json")
        self.assertEqual(unknown.status_code, 400)

    def test_inactive_rig_rejected(self):
        self.register()
        Rig.objects.filter(pk=self.rig.pk).update(is_active=False)
        self.client.credentials(HTTP_X_RIG_KEY=self.rig_key)
        r = self.client.post(f"{BASE}/rig/checkins/", {"phone": "9876543210"}, format="json")
        self.assertEqual(r.status_code, 401)

    # --- staff

    def test_staff_endpoints_need_staff_token(self):
        self.assertEqual(self.client.get(f"{BASE}/staff/players/").status_code, 401)
        player_token = self.register().json()["token"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {player_token}")
        self.assertEqual(self.client.get(f"{BASE}/staff/players/").status_code, 401)

    def test_django_admin_and_edgesync_logins_do_not_work_here(self):
        admin = User.objects.create_superuser("root", "root@example.com", "correct-horse-1")
        bad = self.client.post(f"{BASE}/staff/login/", {"username": "root", "password": "correct-horse-1"}, format="json")
        self.assertEqual(bad.status_code, 401)
        jwt = str(RefreshToken.for_user(admin).access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {jwt}")
        self.assertEqual(self.client.get(f"{BASE}/staff/players/").status_code, 401)

    def test_staff_token_does_not_open_edgesync_api(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.staff_token()}")
        self.assertEqual(self.client.get("/api/profile/").status_code, 401)

    def test_staff_flow(self):
        self.register()
        token = self.staff_token()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        r = self.client.post(
            f"{BASE}/staff/sessions/", {"email": "asha@example.com", "rig": "rig-1", "game": "F1 24", "notes": "walk-in"}, format="json"
        )
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["recorded_by"], "desk")

        players = self.client.get(f"{BASE}/staff/players/?q=asha").json()
        self.assertEqual(players["count"], 1)
        self.assertEqual(players["results"][0]["session_count"], 1)

        log = self.client.get(f"{BASE}/staff/sessions/?rig=rig-1").json()
        self.assertEqual(log["count"], 1)
        self.assertEqual(log["results"][0]["player"]["name"], "Asha Rao")

        stats = self.client.get(f"{BASE}/staff/stats/").json()
        self.assertEqual((stats["players_total"], stats["sessions_total"], stats["sessions_today"]), (1, 1, 1))

        pid = players["results"][0]["id"]
        detail = self.client.get(f"{BASE}/staff/players/{pid}/").json()
        self.assertEqual(len(detail["sessions"]), 1)

    def test_password_change_and_deactivation_revoke_staff_tokens(self):
        token = self.staff_token()
        self.staff.set_password("another-pass-22")
        self.staff.save()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(self.client.get(f"{BASE}/staff/me/").status_code, 401)

        self.client.credentials()
        r = self.client.post(f"{BASE}/staff/login/", {"username": "desk", "password": "another-pass-22"}, format="json")
        StaffAccount.objects.filter(pk=self.staff.pk).update(is_active=False)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {r.json()['token']}")
        self.assertEqual(self.client.get(f"{BASE}/staff/me/").status_code, 401)

    def test_wrong_staff_password(self):
        r = self.client.post(f"{BASE}/staff/login/", {"username": "desk", "password": "nope"}, format="json")
        self.assertEqual(r.status_code, 401)
