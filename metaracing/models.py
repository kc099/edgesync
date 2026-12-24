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

from django.contrib.auth.hashers import check_password, make_password
from django.db import models
from django.utils import timezone


class Player(models.Model):
    """A person who registered on metaracing.in to play."""

    name = models.CharField(max_length=100)
    # Digits only, normalised to the last 10 digits (Indian mobile numbers).
    phone = models.CharField(max_length=15, unique=True)
    # Stored lower-cased.
    email = models.EmailField(max_length=254, unique=True)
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
    """One check-in / play log for a player."""

    SOURCE_RIG = "rig"
    SOURCE_STAFF = "staff"
    SOURCE_CHOICES = [
        (SOURCE_RIG, "Reported by rig"),
        (SOURCE_STAFF, "Entered by staff"),
    ]

    player = models.ForeignKey(Player, on_delete=models.PROTECT, related_name="sessions")
    rig = models.ForeignKey(Rig, on_delete=models.SET_NULL, null=True, blank=True, related_name="sessions")
    game = models.CharField(max_length=100, blank=True)
    track = models.CharField(max_length=100, blank=True)
    started_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True)
    best_lap_ms = models.PositiveIntegerField(null=True, blank=True)
    notes = models.TextField(blank=True)
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES)
    recorded_by = models.ForeignKey(
        StaffAccount, on_delete=models.SET_NULL, null=True, blank=True, related_name="recorded_sessions"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-started_at"]
        indexes = [
            models.Index(fields=["player", "-started_at"]),
            models.Index(fields=["-started_at"]),
        ]

    def __str__(self):
        return f"{self.player.name} @ {self.started_at:%Y-%m-%d %H:%M}"
