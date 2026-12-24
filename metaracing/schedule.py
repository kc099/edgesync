"""
Opening hours -> 1-hour slots, and slot-based check-in.

Time comes from the server clock (Lightsail syncs it over NTP), converted to
venue time (Asia/Kolkata). The browser's clock is never trusted: it can be
wrong or changed by the user.

Slot rules for a day:
  - hours come from a DateOverride for that date if there is one, else from
    WeeklyHours for that weekday
  - breaks for that weekday plus "every day" breaks are cut out
  - each open stretch is cut into 1-hour slots from its start; a last piece
    shorter than an hour (e.g. 20:00-20:30) is still a slot
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import DateOverride, PlaySession, ScheduleBreak, WeeklyHours

VENUE_TZ = ZoneInfo("Asia/Kolkata")
SLOT_MINUTES = 60
DEFAULT_OPEN, DEFAULT_CLOSE = time(9), time(21)


@dataclass(frozen=True)
class Slot:
    date: date
    start: time
    end: time

    def as_dict(self):
        return {"date": self.date.isoformat(), "start": self.start.strftime("%H:%M"), "end": self.end.strftime("%H:%M")}


def venue_now() -> datetime:
    return timezone.now().astimezone(VENUE_TZ)


def _minutes(t: time) -> int:
    return t.hour * 60 + t.minute


def _time(m: int) -> time:
    return time(m // 60, m % 60) if m < 24 * 60 else time(23, 59)


def day_plan(day: date) -> dict:
    """Opening hours, breaks and slots for one date."""
    override = DateOverride.objects.filter(date=day).first()
    if override:
        is_open = override.is_open and override.opens_at and override.closes_at
        opens, closes, note = override.opens_at, override.closes_at, override.note
    else:
        hours = WeeklyHours.objects.filter(weekday=day.weekday()).first()
        if hours:
            is_open, opens, closes, note = hours.is_open, hours.opens_at, hours.closes_at, ""
        else:
            is_open, opens, closes, note = True, DEFAULT_OPEN, DEFAULT_CLOSE, ""

    breaks = list(
        ScheduleBreak.objects.filter(Q(weekday=day.weekday()) | Q(weekday__isnull=True)).order_by("starts_at")
    )
    slots = []
    if is_open and _minutes(closes) > _minutes(opens):
        # open stretches = [opens, closes] minus breaks
        stretches = [(_minutes(opens), _minutes(closes))]
        for b in breaks:
            bs, be = _minutes(b.starts_at), _minutes(b.ends_at)
            nxt = []
            for s, e in stretches:
                if be <= s or bs >= e:
                    nxt.append((s, e))
                    continue
                if bs > s:
                    nxt.append((s, bs))
                if be < e:
                    nxt.append((be, e))
            stretches = nxt
        for s, e in stretches:
            t = s
            while t < e:
                end = min(t + SLOT_MINUTES, e)
                slots.append(Slot(day, _time(t), _time(end)))
                t = end

    return {
        "date": day.isoformat(),
        "is_open": bool(slots),
        "opens_at": opens.strftime("%H:%M") if is_open and opens else None,
        "closes_at": closes.strftime("%H:%M") if is_open and closes else None,
        "note": note,
        "special_hours": bool(override),
        "breaks": [
            {"start": b.starts_at.strftime("%H:%M"), "end": b.ends_at.strftime("%H:%M"), "label": b.label}
            for b in breaks
        ],
        "slots": slots,
    }


def current_slot(now: datetime | None = None) -> Slot | None:
    now = (now or venue_now()).astimezone(VENUE_TZ)
    m = now.hour * 60 + now.minute
    for slot in day_plan(now.date())["slots"]:
        if _minutes(slot.start) <= m < _minutes(slot.end) or (slot.end == time(23, 59) and m >= _minutes(slot.start)):
            return slot
    return None


def next_slot(now: datetime | None = None, days_ahead: int = 7) -> Slot | None:
    now = (now or venue_now()).astimezone(VENUE_TZ)
    m = now.hour * 60 + now.minute
    for i in range(days_ahead + 1):
        day = now.date() + timedelta(days=i)
        for slot in day_plan(day)["slots"]:
            if i > 0 or _minutes(slot.start) > m:
                return slot
    return None


def status_for(player=None, now: datetime | None = None) -> dict:
    """What the venue is doing now, and whether this player is checked in."""
    now = now or venue_now()
    slot = current_slot(now)
    nxt = None if slot else next_slot(now)
    data = {
        "now": now.isoformat(timespec="seconds"),
        "current_slot": slot.as_dict() if slot else None,
        "next_slot": nxt.as_dict() if nxt else None,
    }
    if player is not None:
        session = (
            PlaySession.objects.select_related("rig").filter(player=player, slot_date=slot.date, slot_start=slot.start).first()
            if slot
            else None
        )
        data["checked_in"] = session is not None
        data["rig"] = {"code": session.rig.code, "name": session.rig.name} if session and session.rig else None
    return data


class VenueClosed(Exception):
    pass


def check_in(player, *, source, staff=None, now: datetime | None = None, notes: str = "", duration_minutes: int | None = None):
    """Count a session for the current slot. Returns (session, created).

    Idempotent: a second call in the same slot returns the existing session.
    Raises VenueClosed outside opening hours.
    """
    slot = current_slot(now)
    if slot is None:
        raise VenueClosed()
    lookup = {"player": player, "slot_date": slot.date, "slot_start": slot.start}
    existing = PlaySession.objects.filter(**lookup).first()
    if existing:
        return existing, False
    try:
        with transaction.atomic():
            return (
                PlaySession.objects.create(
                    **lookup,
                    slot_end=slot.end,
                    duration_minutes=duration_minutes,
                    checked_in_at=timezone.now(),
                    source=source,
                    recorded_by=staff,
                    notes=notes,
                ),
                True,
            )
    except IntegrityError:  # another request created it a moment ago
        return PlaySession.objects.get(**lookup), False
