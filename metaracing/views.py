"""
MetaRacing API, mounted at /api/metaracing/.

Three kinds of caller, each with its own credential:
  - players: register with name/phone (email optional), then use phone OR email to
    log in (see your history; counts nothing) or to check in (counts a session,
    no login needed)
  - rigs:    POST games with an X-Rig-Key header
  - staff:   the MetaRacing admin (StaffAccount, not Django admin)

Session vs game:
  - a session is one visit: a player checked in during one 1-hour slot of
    the schedule. It is counted once per player per slot, however many
    times they check in or play during that slot.
  - a game is one thing they played in that session (rig, game, track).
    A session can have zero or many games.
"""

from datetime import datetime, time, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Prefetch, Q
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from . import serializers as s
from .auth import MetaRacingAuthHeader, make_player_token, make_staff_token, player_from_request, rig_from_request, staff_from_request
from .models import DateOverride, Game, PlaySession, Player, Rig, ScheduleBreak, StaffAccount, WeeklyHours
from .schedule import VENUE_TZ, VenueClosed, check_in, day_plan, status_for, venue_now
MAX_PAGE_SIZE = 100


# Per-IP limits. A venue's guests often share one public IP, so these are
# looser than EdgeSync's login limits.
class RegisterThrottle(AnonRateThrottle):
    scope = "mr_register"
    rate = "30/min"


class LookupThrottle(AnonRateThrottle):
    scope = "mr_lookup"
    rate = "20/min"


class CheckinThrottle(AnonRateThrottle):
    scope = "mr_checkin"
    rate = "30/min"


class StaffLoginThrottle(AnonRateThrottle):
    scope = "mr_staff_login"
    rate = "10/min"


def mr_view(methods, throttles=(), request=None, parameters=None, summary=None):
    """api_view with EdgeSync's JWT/session auth replaced by our own."""

    def wrap(func):
        func = throttle_classes(list(throttles))(func)
        func = permission_classes([AllowAny])(func)
        func = authentication_classes([MetaRacingAuthHeader])(func)
        doc_summary = summary or (func.__doc__ or "").strip().split("\n")[0] or None
        return extend_schema(
            tags=["MetaRacing"],
            summary=doc_summary,
            request=request,
            parameters=parameters,
            responses={(200, "application/json"): OpenApiTypes.OBJECT},
        )(api_view(methods)(func))

    return wrap


def _q(name, desc):
    return OpenApiParameter(name, str, OpenApiParameter.QUERY, required=False, description=desc)


PAGE_PARAMS = [_q("limit", "Max rows, 1-100 (default 50)"), _q("offset", "Rows to skip")]


def _page(request, queryset):
    try:
        limit = min(max(int(request.query_params.get("limit", 50)), 1), MAX_PAGE_SIZE)
        offset = max(int(request.query_params.get("offset", 0)), 0)
    except ValueError:
        raise ValidationError({"detail": "limit and offset must be integers"})
    total = queryset.count()
    return total, queryset[offset : offset + limit], limit, offset


def _parse_date(value, field):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValidationError({field: "Use YYYY-MM-DD"})


def _local_day_bounds(day):
    start = datetime.combine(day, time.min, tzinfo=VENUE_TZ)
    return start, start + timedelta(days=1)


def _sessions_for(player):
    return player.sessions.select_related("rig").prefetch_related(Prefetch("games", queryset=Game.objects.select_related("rig")))


def _player_payload(player):
    return {
        "player": s.PublicPlayerSerializer(player).data,
        "sessions": s.PlaySessionSerializer(_sessions_for(player)[:MAX_PAGE_SIZE], many=True).data,
        "status": status_for(player),
    }


def _plan_payload(plan):
    return {**plan, "slots": [slot.as_dict() for slot in plan["slots"]]}


def _register_checkin(player, duration_minutes):
    """Count a session for the current slot when a player registers during opening hours."""
    try:
        session, created = check_in(player, source=PlaySession.SOURCE_PLAYER, duration_minutes=duration_minutes)
    except VenueClosed:
        return {"status": "closed"}
    return {
        "status": "counted" if created else "already_counted",
        "slot": {"date": session.slot_date.isoformat(), "start": f"{session.slot_start:%H:%M}", "end": f"{session.slot_end:%H:%M}"},
    }


CLOSED = Response(
    {"detail": "The venue is closed right now, so there is no slot to log this in. Adjust the hours in the admin schedule."},
    status=status.HTTP_409_CONFLICT,
)


# --------------------------------------------------------------- public

@mr_view(["GET"], parameters=[_q("date", "YYYY-MM-DD, default today (venue time)")])
def schedule_day(request):
    """Opening hours and 1-hour slots for a day, plus what is open now."""
    day = _parse_date(request.query_params.get("date"), "date") or venue_now().date()
    return Response({**_plan_payload(day_plan(day)), "status": status_for()})


@mr_view(["GET"])
def public_rigs(request):
    """Active rigs for the check-in form (code and name only)."""
    return Response(list(Rig.objects.filter(is_active=True).order_by("name").values("code", "name")))


# ---------------------------------------------------------------- players

def _player_not_found():
    return Response(
        {"detail": "No player found with that phone number or email. Register first."},
        status=status.HTTP_404_NOT_FOUND,
    )


@mr_view(["POST"], throttles=[RegisterThrottle], request=s.PlayerRegisterSerializer)
def player_register(request):
    """Register to play (phone, and email if given, must be unused). Counts a session if open now."""
    ser = s.PlayerRegisterSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    data = dict(ser.validated_data)
    duration = data.pop("duration_minutes")
    try:
        with transaction.atomic():
            player = Player.objects.create(**data)
    except IntegrityError:
        # Two requests raced past the uniqueness check.
        return Response(
            {"detail": "This phone number or email is already registered"}, status=status.HTTP_409_CONFLICT
        )
    checkin = _register_checkin(player, duration)
    return Response(
        {"token": make_player_token(player), "checkin": checkin, **_player_payload(player)},
        status=status.HTTP_201_CREATED,
    )


@mr_view(["POST"], throttles=[LookupThrottle], request=s.PlayerLookupSerializer)
def player_lookup(request):
    """Log in with your phone number OR email to see your history. Does not count a session."""
    ser = s.PlayerLookupSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    player = ser.validated_data["player"]
    if not player:
        return _player_not_found()
    return Response({"token": make_player_token(player), **_player_payload(player)})


@mr_view(["GET"], summary="Your profile, sessions and current slot status (player token)")
def player_me(request):
    return Response(_player_payload(player_from_request(request)))


@mr_view(["POST"], throttles=[CheckinThrottle], request=s.PlayerCheckinSerializer)
def player_checkin(request):
    """Check in for the current slot. No login: phone OR email, play time and rig.

    Counted once per slot; checking in again in the same slot only updates the
    play time and rig. Returns no token and no history.
    """
    ser = s.PlayerCheckinSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    data = ser.validated_data
    player, rig, duration = data["player"], data["rig"], data["duration_minutes"]
    if not player:
        return _player_not_found()
    try:
        session, created = check_in(player, source=PlaySession.SOURCE_PLAYER, duration_minutes=duration)
    except VenueClosed:
        return Response(
            {"detail": "We're closed right now, so you can't check in. No session was counted."},
            status=status.HTTP_409_CONFLICT,
        )
    session.duration_minutes = duration
    session.rig = rig
    session.save(update_fields=["duration_minutes", "rig"])
    return Response(
        {
            "status": "counted" if created else "already_counted",
            "name": player.name,
            "slot": {"date": session.slot_date.isoformat(), "start": f"{session.slot_start:%H:%M}", "end": f"{session.slot_end:%H:%M}"},
            "duration_minutes": session.duration_minutes,
            "rig": {"code": rig.code, "name": rig.name},
        },
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


# ------------------------------------------------------------------- rigs

def _add_game(session, data, *, source, rig=None, staff=None):
    if not (data.get("game") or data.get("track") or rig):
        return None
    return Game.objects.create(
        session=session,
        rig=rig,
        game=data.get("game", ""),
        track=data.get("track", ""),
        best_lap_ms=data.get("best_lap_ms"),
        source=source,
        recorded_by=staff,
    )


@mr_view(["POST"], request=s.RigCheckinSerializer)
def rig_checkin(request):
    """A rig reports a game. Joins the player's session for the current slot (creating it if needed)."""
    rig = rig_from_request(request)
    ser = s.RigCheckinSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    data = ser.validated_data
    try:
        session, created = check_in(data["player"], source=PlaySession.SOURCE_RIG)
    except VenueClosed:
        return CLOSED
    if session.rig_id is None:
        session.rig = rig
        session.save(update_fields=["rig"])
    game = _add_game(session, data, source=Game.SOURCE_RIG, rig=rig) or Game.objects.create(
        session=session, rig=rig, source=Game.SOURCE_RIG
    )
    Rig.objects.filter(pk=rig.pk).update(last_seen_at=timezone.now())
    return Response(
        {"session_created": created, "session_id": session.id, "game": s.GameSerializer(game).data},
        status=status.HTTP_201_CREATED,
    )


# ------------------------------------------------------------------ staff

@mr_view(
    ["POST"],
    throttles=[StaffLoginThrottle],
    request={"application/json": {"type": "object", "properties": {"username": {"type": "string"}, "password": {"type": "string"}}}},
    summary="MetaRacing admin login (not Django admin)",
)
def staff_login(request):
    username = str(request.data.get("username", "")).strip()
    password = str(request.data.get("password", ""))
    staff = StaffAccount.objects.filter(username__iexact=username, is_active=True).first()
    if not staff or not staff.check_password(password):
        return Response({"detail": "Invalid username or password"}, status=status.HTTP_401_UNAUTHORIZED)
    staff.last_login_at = timezone.now()
    staff.save(update_fields=["last_login_at"])
    return Response(
        {
            "token": make_staff_token(staff),
            "staff": {"username": staff.username, "display_name": staff.display_name or staff.username},
        }
    )


@mr_view(["GET"], summary="Current staff account")
def staff_me(request):
    staff = staff_from_request(request)
    return Response({"username": staff.username, "display_name": staff.display_name or staff.username})


@mr_view(["GET"], summary="Totals for the admin dashboard")
def staff_stats(request):
    staff_from_request(request)
    today = venue_now().date()
    today_start, today_end = _local_day_bounds(today)
    st = status_for()
    slot = st["current_slot"]
    return Response(
        {
            "players_total": Player.objects.count(),
            "players_today": Player.objects.filter(created_at__gte=today_start, created_at__lt=today_end).count(),
            "sessions_total": PlaySession.objects.count(),
            "sessions_today": PlaySession.objects.filter(slot_date=today).count(),
            "games_today": Game.objects.filter(session__slot_date=today).count(),
            "in_current_slot": (
                PlaySession.objects.filter(slot_date=today, slot_start=slot["start"]).count() if slot else 0
            ),
            "rigs_active": Rig.objects.filter(is_active=True).count(),
            "status": st,
        }
    )


@mr_view(["GET"], parameters=[_q("q", "Search name, phone or email"), *PAGE_PARAMS])
def staff_players(request):
    """List players. ?q= searches name, phone and email."""
    staff_from_request(request)
    qs = Player.objects.annotate(session_count=Count("sessions"), last_played_at=Max("sessions__checked_in_at"))
    q = request.query_params.get("q", "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(phone__icontains=q) | Q(email__icontains=q))
    total, rows, limit, offset = _page(request, qs.order_by("-created_at"))
    return Response(
        {"count": total, "limit": limit, "offset": offset, "results": s.StaffPlayerSerializer(rows, many=True).data}
    )


@mr_view(["GET"], summary="One player with all their sessions")
def staff_player_detail(request, player_id):
    staff_from_request(request)
    player = Player.objects.filter(pk=player_id).first()
    if not player:
        return Response({"detail": "Player not found"}, status=status.HTTP_404_NOT_FOUND)
    sessions = _sessions_for(player).select_related("recorded_by")
    return Response(
        {
            "player": s.PlayerSerializer(player).data,
            "sessions": s.StaffPlaySessionSerializer(sessions, many=True).data,
        }
    )


@mr_view(
    ["GET", "POST"],
    request=s.StaffCheckinSerializer,
    parameters=[
        _q("player", "Player id"),
        _q("rig", "Rig code (sessions on that rig or with a game on it)"),
        _q("source", "player, rig, staff or import"),
        _q("date_from", "YYYY-MM-DD (slot date)"),
        _q("date_to", "YYYY-MM-DD (slot date)"),
        _q("q", "Search player or game"),
        *PAGE_PARAMS,
    ],
)
def staff_sessions(request):
    """GET: sessions with their games. POST: check a player in for the current slot (and optionally log a game)."""
    staff = staff_from_request(request)

    if request.method == "POST":
        ser = s.StaffCheckinSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        try:
            session, created = check_in(
                data["player"], source=PlaySession.SOURCE_STAFF, staff=staff, notes=data.get("notes", "")
            )
        except VenueClosed:
            return CLOSED
        changed = []
        if not created and data.get("notes"):
            session.notes = (session.notes + "\n" + data["notes"]).strip()
            changed.append("notes")
        if data.get("rig"):
            session.rig = data["rig"]
            changed.append("rig")
        if data.get("duration_minutes"):
            session.duration_minutes = data["duration_minutes"]
            changed.append("duration_minutes")
        if changed:
            session.save(update_fields=changed)
        # a rig on its own only assigns the session; a game name logs a game too
        if data.get("game") or data.get("track"):
            _add_game(session, data, source=Game.SOURCE_STAFF, rig=data.get("rig"), staff=staff)
        session = PlaySession.objects.select_related("player", "recorded_by", "rig").prefetch_related("games__rig").get(pk=session.pk)
        return Response(
            {"session_created": created, **s.StaffPlaySessionSerializer(session).data},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    qs = PlaySession.objects.select_related("player", "recorded_by", "rig").prefetch_related(
        Prefetch("games", queryset=Game.objects.select_related("rig"))
    )
    params = request.query_params
    if params.get("player"):
        qs = qs.filter(player_id=params["player"])
    if params.get("rig"):
        qs = qs.filter(Q(rig__code=params["rig"]) | Q(games__rig__code=params["rig"]))
    if params.get("source") in dict(PlaySession.SOURCE_CHOICES):
        qs = qs.filter(source=params["source"])
    date_from = _parse_date(params.get("date_from"), "date_from")
    date_to = _parse_date(params.get("date_to"), "date_to")
    if date_from:
        qs = qs.filter(slot_date__gte=date_from)
    if date_to:
        qs = qs.filter(slot_date__lte=date_to)
    q = params.get("q", "").strip()
    if q:
        qs = qs.filter(
            Q(player__name__icontains=q)
            | Q(player__phone__icontains=q)
            | Q(player__email__icontains=q)
            | Q(games__game__icontains=q)
        )
    total, rows, limit, offset = _page(request, qs.distinct().order_by("-slot_date", "-slot_start", "-checked_in_at"))
    return Response(
        {
            "count": total,
            "limit": limit,
            "offset": offset,
            "results": s.StaffPlaySessionSerializer(rows, many=True).data,
        }
    )


@mr_view(
    ["PATCH", "DELETE"],
    request=s.SessionUpdateSerializer,
    summary="PATCH: assign or change the session's rig ({rig: code|null}). DELETE: remove a mistaken session.",
)
def staff_session_detail(request, session_id):
    staff_from_request(request)
    session = PlaySession.objects.filter(pk=session_id).first()
    if not session:
        return Response({"detail": "Session not found"}, status=status.HTTP_404_NOT_FOUND)
    if request.method == "DELETE":
        session.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    ser = s.SessionUpdateSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    session.rig = ser.validated_data["rig"]
    session.save(update_fields=["rig"])
    session = PlaySession.objects.select_related("player", "recorded_by", "rig").prefetch_related("games__rig").get(pk=session.pk)
    return Response(s.StaffPlaySessionSerializer(session).data)


def _next_rig_code():
    n = 1
    while Rig.objects.filter(code=f"rig-{n}").exists():
        n += 1
    return f"rig-{n}"


@mr_view(["GET", "POST"], request=s.RigCreateSerializer, summary="GET: list rigs. POST: add a rig; the response holds its API key, shown only once.")
def staff_rigs(request):
    staff_from_request(request)
    if request.method == "POST":
        ser = s.RigCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        rig = Rig(name=ser.validated_data["name"], code=ser.validated_data.get("code") or _next_rig_code())
        key = rig.set_new_key()
        rig.save()
        return Response({"rig": s.RigSerializer(rig).data, "key": key}, status=status.HTTP_201_CREATED)
    return Response(s.RigSerializer(Rig.objects.all(), many=True).data)


@mr_view(["DELETE"], summary="Delete a rig. Past sessions and games keep their history, without the rig name.")
def staff_rig_detail(request, rig_id):
    staff_from_request(request)
    deleted, _ = Rig.objects.filter(pk=rig_id).delete()
    if not deleted:
        return Response({"detail": "Rig not found"}, status=status.HTTP_404_NOT_FOUND)
    return Response(status=status.HTTP_204_NO_CONTENT)


@mr_view(["POST"], summary="Issue a new API key for a rig (the old one stops working)")
def staff_rig_rotate_key(request, rig_id):
    staff_from_request(request)
    rig = Rig.objects.filter(pk=rig_id).first()
    if not rig:
        return Response({"detail": "Rig not found"}, status=status.HTTP_404_NOT_FOUND)
    key = rig.set_new_key()
    rig.save(update_fields=["key_hash"])
    return Response({"rig": s.RigSerializer(rig).data, "key": key})


# --------------------------------------------------------- staff schedule

def _schedule_payload():
    for day in range(7):  # make sure all 7 weekdays exist
        WeeklyHours.objects.get_or_create(weekday=day)
    today = venue_now().date()
    return {
        "slot_minutes": 60,
        "timezone": str(VENUE_TZ),
        "weekly": s.WeeklyHoursSerializer(WeeklyHours.objects.all(), many=True).data,
        "breaks": s.ScheduleBreakSerializer(ScheduleBreak.objects.all(), many=True).data,
        "overrides": s.DateOverrideSerializer(DateOverride.objects.filter(date__gte=today), many=True).data,
        "today": _plan_payload(day_plan(today)),
    }


@mr_view(["GET"], summary="Opening hours, breaks, date overrides and today's slots")
def staff_schedule(request):
    staff_from_request(request)
    return Response(_schedule_payload())


@mr_view(["PUT"], request=s.WeeklyHoursSerializer(many=True), summary="Replace the weekly opening hours (7 rows)")
def staff_schedule_weekly(request):
    staff_from_request(request)
    ser = s.WeeklyHoursSerializer(data=request.data, many=True)
    ser.is_valid(raise_exception=True)
    with transaction.atomic():
        for row in ser.validated_data:
            WeeklyHours.objects.update_or_create(weekday=row["weekday"], defaults=row)
    return Response(_schedule_payload())


@mr_view(["POST"], request=s.ScheduleBreakSerializer, summary="Add a break (weekday null = every day)")
def staff_schedule_breaks(request):
    staff_from_request(request)
    ser = s.ScheduleBreakSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    ser.save()
    return Response(_schedule_payload(), status=status.HTTP_201_CREATED)


@mr_view(["DELETE"], summary="Remove a break")
def staff_schedule_break_detail(request, break_id):
    staff_from_request(request)
    ScheduleBreak.objects.filter(pk=break_id).delete()
    return Response(_schedule_payload())


@mr_view(["POST"], request=s.DateOverrideSerializer, summary="Set special hours or a closure for a date (replaces any existing one)")
def staff_schedule_overrides(request):
    staff_from_request(request)
    ser = s.DateOverrideSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    data = ser.validated_data
    DateOverride.objects.update_or_create(date=data["date"], defaults=data)
    return Response(_schedule_payload(), status=status.HTTP_201_CREATED)


@mr_view(["DELETE"], summary="Remove a date override")
def staff_schedule_override_detail(request, override_id):
    staff_from_request(request)
    DateOverride.objects.filter(pk=override_id).delete()
    return Response(_schedule_payload())
