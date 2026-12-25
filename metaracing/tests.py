import tempfile
from contextlib import contextmanager
from datetime import date, datetime, time
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from .models import DateOverride, Game, PlaySession, Player, Rig, ScheduleBreak, StaffAccount, WeeklyHours
from .schedule import VENUE_TZ, day_plan

BASE = "/api/metaracing"


@contextmanager
def at(y, mo, d, h, mi=0):
    """Pin the venue clock."""
    now = datetime(y, mo, d, h, mi, tzinfo=VENUE_TZ)
    with mock.patch("metaracing.schedule.venue_now", return_value=now), mock.patch(
        "metaracing.views.venue_now", return_value=now
    ):
        yield now


# 2026-12-28 is a Monday
MON = (2026, 12, 28)


class ScheduleTests(TestCase):
    def test_default_hours_make_hourly_slots(self):
        plan = day_plan(datetime(*MON).date())
        self.assertEqual(len(plan["slots"]), 12)  # 09:00-21:00
        self.assertEqual((plan["slots"][0].start, plan["slots"][-1].end), (time(9), time(21)))

    def test_breaks_and_partial_last_slot(self):
        WeeklyHours.objects.filter(weekday=0).update(opens_at=time(10), closes_at=time(15, 30))
        ScheduleBreak.objects.create(weekday=0, starts_at=time(12, 30), ends_at=time(13, 0), label="Lunch")
        ScheduleBreak.objects.create(weekday=3, starts_at=time(10), ends_at=time(11))  # Thursday only
        slots = [(sl.start.strftime("%H:%M"), sl.end.strftime("%H:%M")) for sl in day_plan(datetime(*MON).date())["slots"]]
        self.assertEqual(
            slots,
            [("10:00", "11:00"), ("11:00", "12:00"), ("12:00", "12:30"), ("13:00", "14:00"), ("14:00", "15:00"), ("15:00", "15:30")],
        )

    def test_date_override(self):
        DateOverride.objects.create(date=datetime(*MON).date(), is_open=False, note="Holiday")
        plan = day_plan(datetime(*MON).date())
        self.assertFalse(plan["is_open"])
        self.assertEqual(plan["note"], "Holiday")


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
        body = {
            "name": "Asha Rao",
            "phone": "+91 98765 43210",
            "email": "Asha@Example.com",
            "city": " vijayawada ",
            "state": "Andhra Pradesh",
            "persona": "Gamer",
            "birth_years": "2000-2009",
            "games": ["VR", "Simulator Racing", "VR"],
            "heard_from": "Instagram",
            "whatsapp_updates": True,
            "duration_minutes": 30,
            **kw,
        }
        return self.client.post(f"{BASE}/players/", body, format="json")

    def login(self, identifier):
        return self.client.post(f"{BASE}/players/lookup/", {"identifier": identifier}, format="json")

    def staff_token(self):
        r = self.client.post(f"{BASE}/staff/login/", {"username": "desk", "password": "correct-horse-1"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["token"]

    def as_staff(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.staff_token()}")

    # --- players

    def test_register_counts_session_and_masks_contacts(self):
        with at(*MON, 15, 20):
            r = self.register()
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual(body["checkin"], {"status": "counted", "slot": {"date": "2026-12-28", "start": "15:00", "end": "16:00"}})
        self.assertEqual(body["player"]["phone"], "••••••3210")
        self.assertEqual(body["player"]["email"], "as•••@example.com")
        self.assertEqual(len(body["sessions"]), 1)
        p = Player.objects.get()
        self.assertEqual((p.phone, p.email), ("9876543210", "asha@example.com"))
        self.assertEqual((p.city, p.persona, p.games, p.whatsapp_updates), ("Vijayawada", "Gamer", ["Simulator Racing", "VR"], True))
        self.assertEqual(p.sessions.get().duration_minutes, 30)
        self.assertNotIn("city", body["player"])  # profile answers are staff-only

    def test_email_is_optional_and_form_answers_are_checked(self):
        with at(*MON, 15):
            r = self.register(email="")
            self.assertEqual(r.status_code, 201, r.content)
            self.assertIsNone(r.json()["player"]["email"])
            r2 = self.register(phone="9123456789", email=None)
            self.assertEqual(r2.status_code, 201, r2.content)  # two players without email don't clash
        self.assertEqual(Player.objects.filter(email__isnull=True).count(), 2)
        bad = self.register(phone="9000000001", email="", persona="Pilot", games=[], duration_minutes=45, city="")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(set(bad.json()) >= {"persona", "games", "duration_minutes", "city"}, True, bad.json())

    def test_phone_and_email_are_each_unique(self):
        with at(*MON, 23):  # venue closed: registering counts no session
            self.register()
        self.assertIn("phone", self.register(email="other@example.com").json())
        self.assertIn("email", self.register(phone="9123456789", email="ASHA@example.com").json())
        self.assertEqual(Player.objects.count(), 1)

    def checkin(self, identifier="9876543210", **kw):
        body = {"identifier": identifier, "duration_minutes": 60, "rig": "rig-1", **kw}
        return self.client.post(f"{BASE}/players/checkin/", body, format="json")

    def test_login_shows_history_but_counts_nothing(self):
        with at(*MON, 9, 30):
            self.register()
        with at(*MON, 11, 5):
            for who in ("9876543210", "+91 98765-43210", "ASHA@example.com"):
                r = self.login(who)
                self.assertEqual(r.status_code, 200)
                self.assertNotIn("checkin", r.json())
                self.assertEqual(len(r.json()["sessions"]), 1)
                self.assertFalse(r.json()["status"]["checked_in"])
        self.assertEqual(PlaySession.objects.count(), 1)

    def test_checkin_without_login_counts_once_per_slot(self):
        with at(*MON, 8):  # before opening
            self.assertEqual(self.register().json()["checkin"], {"status": "closed"})
            self.assertEqual(self.checkin().status_code, 409)
        self.assertEqual(PlaySession.objects.count(), 0)
        with at(*MON, 10, 5):
            r = self.checkin(duration_minutes=181)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json(), {
            "status": "counted", "name": "Asha Rao", "slot": {"date": "2026-12-28", "start": "10:00", "end": "11:00"},
            "duration_minutes": 181, "rig": {"code": "rig-1", "name": "Rig 1"},
        })
        with at(*MON, 10, 50):  # again: not a second session; play time and rig updated
            rig2 = Rig.objects.create(code="rig-2", name="Rig 2", key_hash="y")
            r = self.checkin("asha@example.com", duration_minutes=15, rig="rig-2")
        self.assertEqual((r.status_code, r.json()["status"]), (200, "already_counted"))
        session = PlaySession.objects.get()
        self.assertEqual((session.duration_minutes, session.rig, session.source), (15, rig2, "player"))
        with at(*MON, 11):
            self.assertEqual(self.checkin().json()["status"], "counted")
        self.assertEqual(PlaySession.objects.count(), 2)

    def test_checkin_errors_and_public_rigs(self):
        Rig.objects.create(code="old", name="Old rig", key_hash="x", is_active=False)
        self.assertEqual(self.client.get(f"{BASE}/rigs/").json(), [{"code": "rig-1", "name": "Rig 1"}])
        with at(*MON, 10):
            self.assertEqual(self.checkin("9000000000").status_code, 404)
            self.register()
            self.assertIn("identifier", self.checkin("123").json())
            self.assertIn("duration_minutes", self.checkin(duration_minutes=45).json())
            self.assertIn("duration_minutes", self.checkin(duration_minutes=None).json())
            self.assertIn("rig", self.checkin(rig="old").json())
            self.assertIn("rig", self.checkin(rig=None).json())
            self.assertIn("rig", self.checkin(rig="nope").json())

    def test_login_errors(self):
        self.assertEqual(self.login("9000000000").status_code, 404)
        self.assertEqual(self.login("nobody@example.com").status_code, 404)
        self.assertEqual(self.login("12345").status_code, 400)
        self.assertEqual(self.login("").status_code, 400)
        # old field names still accepted
        with at(*MON, 23):  # venue closed: registering counts no session
            self.register()
        self.assertEqual(self.client.post(f"{BASE}/players/lookup/", {"phone": "9876543210"}, format="json").status_code, 200)

    def test_me_shows_slot_status(self):
        with at(*MON, 8):
            token = self.register().json()["token"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        with at(*MON, 9, 30):
            me = self.client.get(f"{BASE}/players/me/").json()
            self.assertEqual(me["status"]["current_slot"]["start"], "09:00")
            self.assertFalse(me["status"]["checked_in"])
            self.checkin()
            self.assertTrue(self.client.get(f"{BASE}/players/me/").json()["status"]["checked_in"])
        self.client.credentials(HTTP_AUTHORIZATION="Bearer garbage")
        self.assertEqual(self.client.get(f"{BASE}/players/me/").status_code, 401)

    def test_public_schedule(self):
        with at(*MON, 21, 30):
            r = self.client.get(f"{BASE}/schedule/").json()
        self.assertIsNone(r["status"]["current_slot"])
        self.assertEqual(r["status"]["next_slot"], {"date": "2026-12-29", "start": "09:00", "end": "10:00"})
        self.assertEqual(len(r["slots"]), 12)

    # --- rigs

    def test_rig_games_join_the_slot_session(self):
        with at(*MON, 23):  # venue closed: registering counts no session
            self.register()
        body = {"phone": "9876543210", "game": "Assetto Corsa", "track": "Monza"}
        self.assertEqual(self.client.post(f"{BASE}/rig/checkins/", body, format="json").status_code, 401)
        self.client.credentials(HTTP_X_RIG_KEY=self.rig_key)
        with at(*MON, 14, 10):
            r1 = self.client.post(f"{BASE}/rig/checkins/", body, format="json")
            r2 = self.client.post(f"{BASE}/rig/checkins/", {"email": "asha@example.com", "game": "F1 24"}, format="json")
        self.assertEqual(r1.status_code, 201, r1.content)
        self.assertTrue(r1.json()["session_created"])
        self.assertFalse(r2.json()["session_created"])
        session = PlaySession.objects.get()
        self.assertEqual(session.source, "rig")
        self.assertEqual(session.rig, self.rig)  # first rig to report claims the session
        self.assertEqual([g.game for g in session.games.all()], ["Assetto Corsa", "F1 24"])
        with at(*MON, 22):
            self.assertEqual(self.client.post(f"{BASE}/rig/checkins/", body, format="json").status_code, 409)
        self.assertEqual(self.client.post(f"{BASE}/rig/checkins/", {"phone": "9000000000"}, format="json").status_code, 400)

    def test_inactive_rig_rejected(self):
        with at(*MON, 23):  # venue closed: registering counts no session
            self.register()
        Rig.objects.filter(pk=self.rig.pk).update(is_active=False)
        self.client.credentials(HTTP_X_RIG_KEY=self.rig_key)
        self.assertEqual(self.client.post(f"{BASE}/rig/checkins/", {"phone": "9876543210"}, format="json").status_code, 401)

    # --- staff auth

    def test_staff_endpoints_need_staff_token(self):
        self.assertEqual(self.client.get(f"{BASE}/staff/players/").status_code, 401)
        player_token = self.register().json()["token"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {player_token}")
        self.assertEqual(self.client.get(f"{BASE}/staff/players/").status_code, 401)
        self.assertEqual(self.client.get(f"{BASE}/staff/schedule/").status_code, 401)

    def test_django_admin_and_edgesync_logins_do_not_work_here(self):
        admin = User.objects.create_superuser("root", "root@example.com", "correct-horse-1")
        bad = self.client.post(f"{BASE}/staff/login/", {"username": "root", "password": "correct-horse-1"}, format="json")
        self.assertEqual(bad.status_code, 401)
        jwt = str(RefreshToken.for_user(admin).access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {jwt}")
        self.assertEqual(self.client.get(f"{BASE}/staff/players/").status_code, 401)

    def test_staff_token_does_not_open_edgesync_api(self):
        self.as_staff()
        self.assertEqual(self.client.get("/api/profile/").status_code, 401)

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

    # --- staff features

    def test_staff_checkin_log_stats_and_delete(self):
        with at(*MON, 8):
            self.register()
        self.as_staff()
        with at(*MON, 16, 45):
            r = self.client.post(
                f"{BASE}/staff/sessions/", {"identifier": "asha@example.com", "rig": "rig-1", "game": "F1 24", "notes": "walk-in"}, format="json"
            )
            self.assertEqual(r.status_code, 201, r.content)
            again = self.client.post(f"{BASE}/staff/sessions/", {"identifier": "9876543210", "game": "Dirt Rally"}, format="json")
            self.assertEqual(again.status_code, 200)
            self.assertFalse(again.json()["session_created"])
            stats = self.client.get(f"{BASE}/staff/stats/").json()
        self.assertEqual((stats["sessions_today"], stats["games_today"], stats["in_current_slot"]), (1, 2, 1))
        self.assertEqual(stats["status"]["current_slot"]["start"], "16:00")

        log = self.client.get(f"{BASE}/staff/sessions/?rig=rig-1").json()
        self.assertEqual(log["count"], 1)
        row = log["results"][0]
        self.assertEqual((row["slot_start"], row["slot_end"], row["recorded_by"]), ("16:00", "17:00", "desk"))
        self.assertEqual([g["game"] for g in row["games"]], ["F1 24", "Dirt Rally"])
        self.assertEqual(row["player"]["phone"], "9876543210")  # staff see full details
        self.assertEqual(row["rig"], {"code": "rig-1", "name": "Rig 1"})

        players = self.client.get(f"{BASE}/staff/players/?q=asha").json()
        self.assertEqual(players["results"][0]["session_count"], 1)

        self.assertEqual(self.client.delete(f"{BASE}/staff/sessions/{row['id']}/").status_code, 204)
        self.assertEqual((PlaySession.objects.count(), Game.objects.count()), (0, 0))

        with at(*MON, 23):
            closed = self.client.post(f"{BASE}/staff/sessions/", {"identifier": "9876543210"}, format="json")
        self.assertEqual(closed.status_code, 409)

    def test_session_rig_shows_in_player_history(self):
        rig2 = Rig(code="rig-2", name="Rig 2")
        rig2.set_new_key()
        rig2.save()
        with at(*MON, 10, 5):
            token = self.register().json()["token"]
            self.as_staff()
            r = self.client.post(f"{BASE}/staff/sessions/", {"identifier": "9876543210", "rig": "rig-2"}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(Game.objects.count(), 0)  # a rig alone assigns the session, logs no game
            sid = r.json()["id"]
            moved = self.client.patch(f"{BASE}/staff/sessions/{sid}/", {"rig": "rig-1"}, format="json")
            self.assertEqual(moved.status_code, 200, moved.content)
            self.assertEqual(moved.json()["rig"]["code"], "rig-1")
            self.assertEqual(self.client.patch(f"{BASE}/staff/sessions/{sid}/", {"rig": "nope"}, format="json").status_code, 400)
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
            me = self.client.get(f"{BASE}/players/me/").json()
        self.assertEqual(me["sessions"][0]["rig"], {"code": "rig-1", "name": "Rig 1"})
        self.assertEqual(me["status"]["rig"], {"code": "rig-1", "name": "Rig 1"})
        self.assertTrue(me["status"]["checked_in"])

    def test_staff_adds_and_deletes_rigs(self):
        self.assertEqual(self.client.post(f"{BASE}/staff/rigs/", {"name": "Rig X"}, format="json").status_code, 401)
        self.as_staff()
        r = self.client.post(f"{BASE}/staff/rigs/", {"name": "Cockpit Two"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        new = r.json()
        self.assertEqual(new["rig"]["code"], "rig-2")  # rig-1 is taken
        self.assertTrue(new["key"].startswith("mr_rig_"))
        self.assertEqual(self.client.post(f"{BASE}/staff/rigs/", {"name": "Dup", "code": "rig-1"}, format="json").status_code, 400)

        # the issued key works for the rig API
        with at(*MON, 23):  # venue closed: registering counts no session
            self.register()
        self.client.credentials(HTTP_X_RIG_KEY=new["key"])
        with at(*MON, 12):
            self.assertEqual(self.client.post(f"{BASE}/rig/checkins/", {"phone": "9876543210"}, format="json").status_code, 201)

        self.as_staff()
        rotated = self.client.post(f"{BASE}/staff/rigs/{new['rig']['id']}/rotate-key/").json()
        self.assertNotEqual(rotated["key"], new["key"])
        self.assertEqual(self.client.delete(f"{BASE}/staff/rigs/{new['rig']['id']}/").status_code, 204)
        self.assertEqual(self.client.delete(f"{BASE}/staff/rigs/{new['rig']['id']}/").status_code, 404)
        session = PlaySession.objects.get()  # history survives, without the rig
        self.assertIsNone(session.rig)
        self.assertEqual([r["code"] for r in self.client.get(f"{BASE}/staff/rigs/").json()], ["rig-1"])

    def test_import_google_form_responses(self):
        header = [
            "Timestamp", "Full name", "Mobile number", "City", "State", "Who are you?", "DOB (Year)",
            "Date of your visit", "What games you are playing?", "What time you are booking?",
            "Slot time that you are booking for?", "Is this your first time at MetaRacing?",
            "How did you hear about us?", "Email Address",
            "Are you interested to receive more updates via our Whatsapp group?",
        ]
        rows = [
            ["11/22/2026 18:55:32", "Ravi K", "9876500001", "Vijayawada ", "Andhra Pradesh", "Gamer", "2000-2009",
             "11/22/2026", "Simulator Racing, VR", "5:00 PM – 6:00 PM", "0.5hr", "Yes", "Instagram", "", "Yes"],
            # same person again, birthday typed as the visit date, newer answers
            ["11/25/2026 16:10:00", "Ravi Kumar", "+91 98765 00001", "Vijayawada", "Andhra Pradesh", "Racer", "2000-2009",
             "08/25/2006", "Simulator Racing", "4:00 PM – 5:00 PM", "1hr", "No", "YouTube ", "", "No"],
            # exact double submission
            ["11/25/2026 16:11:00", "Ravi Kumar", "9876500001", "Vijayawada", "Andhra Pradesh", "Racer", "",
             "11/25/2026", "Simulator Racing", "4:00 PM – 5:00 PM", "1hr", "No", "YouTube", "", ""],
            ["11/26/2026 12:00:00", "Bad Number", "73053179", "Ongole", "Andhra Pradesh", "Gamer", "",
             "11/26/2026", "VR", "1:00 PM – 2:00 PM", "1hr", "Yes", "Events", "", "Yes"],
            # already registered on the website: keeps their details, gets empty ones filled
            ["11/27/2026 19:00:00", "Asha From Form", "9876543210", "Guntur", "Andhra Pradesh", "Racer", "1990-99",
             "11/27/2026", "RC Car", "7:00 PM – 8:00 PM", "2hr", "No", "Referral - Friend / Family", "", "Yes"],
        ]
        with at(*MON, 23):  # venue closed: registering counts no session
            self.register(city="Vijayawada", birth_years="")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "responses.csv"
            import csv
            with path.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows([header, *rows])
            out = StringIO()
            call_command("mr_import_registrations", str(path), "--dry-run", stdout=out)
            self.assertIn("Dry run", out.getvalue())
            self.assertEqual(Player.objects.count(), 1)
            out = StringIO()
            call_command("mr_import_registrations", str(path), stdout=out)
            call_command("mr_import_registrations", str(path), stdout=StringIO())  # rerun adds nothing
        text = out.getvalue()
        self.assertIn("Players: 1 new, 1 already registered", text)
        self.assertIn("Sessions: 3 new, 1 already there", text)
        self.assertIn("row 5 (Bad Number)", text)

        ravi = Player.objects.get(phone="9876500001")
        self.assertEqual((ravi.name, ravi.persona, ravi.heard_from, ravi.whatsapp_updates), ("Ravi Kumar", "Racer", "YouTube", False))
        self.assertIsNone(ravi.email)
        self.assertEqual(ravi.created_at.astimezone(VENUE_TZ).date(), date(2026, 11, 22))
        visits = list(ravi.sessions.order_by("slot_date").values_list("slot_date", "slot_start", "duration_minutes", "source"))
        self.assertEqual(visits, [
            (date(2026, 11, 22), time(17), 30, "import"),
            (date(2026, 11, 25), time(16), 60, "import"),  # birthday replaced by the submission date
        ])
        asha = Player.objects.get(phone="9876543210")
        self.assertEqual((asha.name, asha.city, asha.persona, asha.birth_years), ("Asha Rao", "Vijayawada", "Gamer", "1990-99"))
        self.assertEqual(asha.sessions.filter(source="import").get().slot_start, time(19))
        self.assertEqual(PlaySession.objects.count(), 3)  # registered while closed, so only the 3 imported visits

    def test_staff_edits_schedule(self):
        self.as_staff()
        sched = self.client.get(f"{BASE}/staff/schedule/").json()
        self.assertEqual(len(sched["weekly"]), 7)

        weekly = [{**d, "opens_at": "11:00", "closes_at": "20:00"} for d in sched["weekly"]]
        weekly[6]["is_open"] = False  # Sunday closed
        r = self.client.put(f"{BASE}/staff/schedule/weekly/", weekly, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(WeeklyHours.objects.get(weekday=0).opens_at, time(11))
        self.assertFalse(WeeklyHours.objects.get(weekday=6).is_open)

        bad = [{**weekly[0], "opens_at": "20:00", "closes_at": "11:00"}]
        self.assertEqual(self.client.put(f"{BASE}/staff/schedule/weekly/", bad, format="json").status_code, 400)

        r = self.client.post(f"{BASE}/staff/schedule/breaks/", {"weekday": None, "starts_at": "14:00", "ends_at": "15:00", "label": "Lunch"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        brk = r.json()["breaks"][0]
        with at(*MON, 14, 30):
            self.assertIsNone(self.client.get(f"{BASE}/schedule/").json()["status"]["current_slot"])
        self.client.delete(f"{BASE}/staff/schedule/breaks/{brk['id']}/")
        self.assertFalse(ScheduleBreak.objects.exists())

        r = self.client.post(f"{BASE}/staff/schedule/overrides/", {"date": "2026-12-31", "is_open": True, "opens_at": "18:00", "closes_at": "23:00", "note": "NYE"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        r = self.client.post(f"{BASE}/staff/schedule/overrides/", {"date": "2026-12-31", "is_open": False, "note": "Closed after all"}, format="json")
        self.assertEqual(DateOverride.objects.get().note, "Closed after all")
        self.assertIsNone(DateOverride.objects.get().opens_at)
