"""
MetaRacing venue data: players, rigs, play sessions and venue staff.

Kept apart from EdgeSync's IoT models on purpose:
- Player is not a django.contrib.auth User, so a racer never gets an
  EdgeSync account, MQTT credentials or Django admin access.
- StaffAccount is the MetaRacing admin login. It is not a Django user
  either, so its password does not open /admin/ and vice versa.
"""

import hashlib
import secrets
from datetime import time

from django.contrib.auth.hashers import check_password, make_password
from django.db import models
from django.utils import timezone


# Answers offered on the registration form (same wording as the old Google Form,
# so imported responses and new registrations line up).
PERSONA_CHOICES = [(v, v) for v in ("Gamer", "Gaming Streamer", "Racer", "Exploring Simulators")]
BIRTH_YEARS_CHOICES = [(v, v) for v in ("1980-89", "1990-99", "2000-2009", "2010-19", "2020+")]
GAME_OPTIONS = ["Simulator Racing", "RC Car", "VR", "Playstation"]
DURATION_OVER_3H = 181  # stored for "3 hr+": longer than 3 hours, exact time not known
DURATION_CHOICES = [
    (15, "15 min"), (20, "20 min"), (30, "30 min"), (60, "1 hr"), (90, "1.5 hr"),
    (120, "2 hr"), (150, "2.5 hr"), (180, "3 hr"), (DURATION_OVER_3H, "3 hr+"),
]


class Player(models.Model):
    """A person who registered on metaracing.in to play."""

    name = models.CharField(max_length=100)
    # Digits only, normalised to the last 10 digits (Indian mobile numbers).
    phone = models.CharField(max_length=15, unique=True)
    # Optional. Stored lower-cased; unique when given (NULLs don't clash).
    email = models.EmailField(max_length=254, unique=True, null=True, blank=True)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)
    persona = models.CharField("who are you", max_length=30, blank=True, choices=PERSONA_CHOICES)
    birth_years = models.CharField("DOB (year range)", max_length=10, blank=True, choices=BIRTH_YEARS_CHOICES)
    games = models.JSONField(default=list, blank=True, help_text="Games they play, e.g. [\"Simulator Racing\", \"VR\"]")
    heard_from = models.CharField("how they heard about us", max_length=100, blank=True)
    whatsapp_updates = models.BooleanField("wants WhatsApp updates", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.phone})"


class Rig(models.Model):
    """A sim rig or other station that reports check-ins with its own key."""

    code = models.SlugField(max_length=50, unique=True, help_text="Short id, e.g. rig-1")
    name = models.CharField(max_length=100)
    # SHA-256 of the rig's API key. The key itself is shown once, when created.
    key_hash = models.CharField(max_length=64, unique=True, editable=False)
    is_active = models.BooleanField(default=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return f"{self.name} ({self.code})"

    @staticmethod
    def hash_key(raw_key: str) -> str:
        return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    def set_new_key(self) -> str:
        """Generate, store (hashed) and return a fresh API key."""
        raw_key = f"mr_rig_{secrets.token_urlsafe(32)}"
        self.key_hash = self.hash_key(raw_key)
        return raw_key


class StaffAccount(models.Model):
    """MetaRacing admin login. Separate from Django's admin users."""

    username = models.CharField(max_length=50, unique=True)
    display_name = models.CharField(max_length=100, blank=True)
    password = models.CharField(max_length=128)
    is_active = models.BooleanField(default=True)
    last_login_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["username"]

    def __str__(self):
        return self.username

    def set_password(self, raw_password: str) -> None:
        self.password = make_password(raw_password)

    def check_password(self, raw_password: str) -> bool:
        return check_password(raw_password, self.password)


class PlaySession(models.Model):
    """One visit: a player checked in during one schedule slot.

    Counted once per player per slot (unique constraint), however many times
    the player checks in or a rig reports games during that slot.
    """

    SOURCE_PLAYER = "player"
    SOURCE_RIG = "rig"
    SOURCE_STAFF = "staff"
    SOURCE_IMPORT = "import"
    SOURCE_CHOICES = [
        (SOURCE_PLAYER, "Player checked in"),
        (SOURCE_RIG, "Reported by rig"),
        (SOURCE_STAFF, "Entered by staff"),
        (SOURCE_IMPORT, "Imported from the Google Form"),
    ]

    player = models.ForeignKey(Player, on_delete=models.PROTECT, related_name="sessions")
    slot_date = models.DateField()
    slot_start = models.TimeField()
    slot_end = models.TimeField()
    # The rig the player is on for this slot. Set by the desk at check-in or
    # later, or by the first game a rig reports. Games keep their own rig too.
    rig = models.ForeignKey(Rig, on_delete=models.SET_NULL, null=True, blank=True, related_name="sessions")
    # How long the player said they will play (the slot itself is 1 hour).
    duration_minutes = models.PositiveSmallIntegerField(null=True, blank=True, choices=DURATION_CHOICES)
    checked_in_at = models.DateTimeField(default=timezone.now)
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES)
    recorded_by = models.ForeignKey(
        "StaffAccount", on_delete=models.SET_NULL, null=True, blank=True, related_name="recorded_sessions"
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-slot_date", "-slot_start"]
        constraints = [
            models.UniqueConstraint(fields=["player", "slot_date", "slot_start"], name="mr_one_session_per_slot"),
        ]
        indexes = [
            models.Index(fields=["slot_date", "slot_start"], name="mr_session_slot_idx"),
        ]

    def __str__(self):
        return f"{self.player.name} @ {self.slot_date} {self.slot_start:%H:%M}"


class Game(models.Model):
    """One game played inside a session (a session can have many)."""

    SOURCE_RIG = "rig"
    SOURCE_STAFF = "staff"
    SOURCE_CHOICES = [(SOURCE_RIG, "Reported by rig"), (SOURCE_STAFF, "Entered by staff")]

    session = models.ForeignKey(PlaySession, on_delete=models.CASCADE, related_name="games")
    rig = models.ForeignKey(Rig, on_delete=models.SET_NULL, null=True, blank=True, related_name="games")
    game = models.CharField(max_length=100, blank=True)
    track = models.CharField(max_length=100, blank=True)
    best_lap_ms = models.PositiveIntegerField(null=True, blank=True)  # not used by the UI yet
    played_at = models.DateTimeField(default=timezone.now)
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES)
    recorded_by = models.ForeignKey(
        "StaffAccount", on_delete=models.SET_NULL, null=True, blank=True, related_name="recorded_games"
    )

    class Meta:
        ordering = ["played_at"]

    def __str__(self):
        return f"{self.game or 'Game'} ({self.session})"


# ------------------------------------------------------------- schedule

WEEKDAYS = [(0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"), (4, "Friday"), (5, "Saturday"), (6, "Sunday")]


class WeeklyHours(models.Model):
    """Regular opening hours for one weekday. Slots are cut from these."""

    weekday = models.PositiveSmallIntegerField(choices=WEEKDAYS, unique=True)
    is_open = models.BooleanField(default=True)
    opens_at = models.TimeField(default=time(9, 0))
    closes_at = models.TimeField(default=time(21, 0))

    class Meta:
        ordering = ["weekday"]

    def __str__(self):
        return f"{self.get_weekday_display()}: {self.opens_at:%H:%M}-{self.closes_at:%H:%M}" if self.is_open else f"{self.get_weekday_display()}: closed"


class ScheduleBreak(models.Model):
    """A recurring break (no slots). weekday=None means every day."""

    weekday = models.PositiveSmallIntegerField(choices=WEEKDAYS, null=True, blank=True)
    starts_at = models.TimeField()
    ends_at = models.TimeField()
    label = models.CharField(max_length=50, blank=True)

    class Meta:
        ordering = ["weekday", "starts_at"]

    def __str__(self):
        day = self.get_weekday_display() if self.weekday is not None else "Every day"
        return f"{day} {self.starts_at:%H:%M}-{self.ends_at:%H:%M} {self.label}".strip()


class DateOverride(models.Model):
    """Special hours or a closure for one date (holiday, event)."""

    date = models.DateField(unique=True)
    is_open = models.BooleanField(default=False)
    opens_at = models.TimeField(null=True, blank=True)
    closes_at = models.TimeField(null=True, blank=True)
    note = models.CharField(max_length=100, blank=True)

    class Meta:
        ordering = ["date"]

    def __str__(self):
        return f"{self.date}: {'open' if self.is_open else 'closed'} {self.note}".strip()
