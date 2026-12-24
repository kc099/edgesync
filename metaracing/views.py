"""
MetaRacing API, mounted at /api/metaracing/.

Three kinds of caller, each with its own credential:
  - players: register with name/phone/email, then read their own sessions
  - rigs:    POST check-ins with an X-Rig-Key header
  - staff:   the MetaRacing admin (StaffAccount, not Django admin)
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Q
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
from .models import PlaySession, Player, Rig, StaffAccount

VENUE_TZ = ZoneInfo("Asia/Kolkata")
MAX_PAGE_SIZE = 100


# Per-IP limits. A venue's guests often share one public IP, so these are
# looser than EdgeSync's login limits.
class RegisterThrottle(AnonRateThrottle):
    scope = "mr_register"
    rate = "30/min"


class LookupThrottle(AnonRateThrottle):
    scope = "mr_lookup"
    rate = "20/min"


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


def _player_payload(player):
    sessions = player.sessions.select_related("rig")[:MAX_PAGE_SIZE]
    return {
        "player": s.PlayerSerializer(player).data,
        "sessions": s.PlaySessionSerializer(sessions, many=True).data,
    }


# ---------------------------------------------------------------- players

@mr_view(["POST"], throttles=[RegisterThrottle], request=s.PlayerRegisterSerializer)
def player_register(request):
    """Register to play. Phone and email must both be unused."""
    ser = s.PlayerRegisterSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    try:
        with transaction.atomic():
            player = Player.objects.create(**ser.validated_data)
    except IntegrityError:
        # Two requests raced past the uniqueness check.
        return Response(
            {"detail": "This phone number or email is already registered"}, status=status.HTTP_409_CONFLICT
        )
    return Response(
        {"token": make_player_token(player), **_player_payload(player)}, status=status.HTTP_201_CREATED
    )


@mr_view(["POST"], throttles=[LookupThrottle], request=s.PlayerLookupSerializer)
def player_lookup(request):
    """Find your own record. Both phone and email must match the same player."""
    ser = s.PlayerLookupSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    player = Player.objects.filter(**ser.validated_data).first()
    if not player:
        return Response(
            {"detail": "No player found with that phone and email together"}, status=status.HTTP_404_NOT_FOUND
        )
    return Response({"token": make_player_token(player), **_player_payload(player)})


@mr_view(["GET"], summary="Your profile and play sessions (player token)")
def player_me(request):
    return Response(_player_payload(player_from_request(request)))


# ------------------------------------------------------------------- rigs

@mr_view(["POST"], request=s.SessionWriteSerializer)
def rig_checkin(request):
    """A rig reports that a registered player played on it."""
    rig = rig_from_request(request)
    ser = s.SessionWriteSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    data = ser.validated_data
    session = PlaySession.objects.create(
        player=data["player"],
        rig=rig,
        game=data.get("game", ""),
        track=data.get("track", ""),
        started_at=data.get("started_at") or timezone.now(),
        ended_at=data.get("ended_at"),
        best_lap_ms=data.get("best_lap_ms"),
        source=PlaySession.SOURCE_RIG,
    )
    Rig.objects.filter(pk=rig.pk).update(last_seen_at=timezone.now())
    return Response(s.PlaySessionSerializer(session).data, status=status.HTTP_201_CREATED)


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
    today_start, today_end = _local_day_bounds(timezone.now().astimezone(VENUE_TZ).date())
    return Response(
        {
            "players_total": Player.objects.count(),
            "players_today": Player.objects.filter(created_at__gte=today_start, created_at__lt=today_end).count(),
            "sessions_total": PlaySession.objects.count(),
            "sessions_today": PlaySession.objects.filter(
                started_at__gte=today_start, started_at__lt=today_end
            ).count(),
            "rigs_active": Rig.objects.filter(is_active=True).count(),
        }
    )


@mr_view(["GET"], parameters=[_q("q", "Search name, phone or email"), *PAGE_PARAMS])
def staff_players(request):
    """List players. ?q= searches name, phone and email."""
    staff_from_request(request)
    qs = Player.objects.annotate(session_count=Count("sessions"), last_played_at=Max("sessions__started_at"))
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
    sessions = player.sessions.select_related("rig", "recorded_by")
    return Response(
        {
            "player": s.PlayerSerializer(player).data,
            "sessions": s.StaffPlaySessionSerializer(sessions, many=True).data,
        }
    )


@mr_view(
    ["GET", "POST"],
    request=s.StaffSessionWriteSerializer,
    parameters=[
        _q("player", "Player id"),
        _q("rig", "Rig code"),
        _q("source", "rig or staff"),
        _q("date_from", "YYYY-MM-DD (venue time)"),
        _q("date_to", "YYYY-MM-DD (venue time)"),
        _q("q", "Search player or game"),
        *PAGE_PARAMS,
    ],
)
def staff_sessions(request):
    """GET: play log with filters. POST: staff checks a player in by hand."""
    staff = staff_from_request(request)

    if request.method == "POST":
        ser = s.StaffSessionWriteSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        session = PlaySession.objects.create(
            player=data["player"],
            rig=data.get("rig"),
            game=data.get("game", ""),
            track=data.get("track", ""),
            started_at=data.get("started_at") or timezone.now(),
            ended_at=data.get("ended_at"),
            best_lap_ms=data.get("best_lap_ms"),
            notes=data.get("notes", ""),
            source=PlaySession.SOURCE_STAFF,
            recorded_by=staff,
        )
        return Response(s.StaffPlaySessionSerializer(session).data, status=status.HTTP_201_CREATED)

    qs = PlaySession.objects.select_related("player", "rig", "recorded_by")
    params = request.query_params
    if params.get("player"):
        qs = qs.filter(player_id=params["player"])
    if params.get("rig"):
        qs = qs.filter(rig__code=params["rig"])
    if params.get("source") in (PlaySession.SOURCE_RIG, PlaySession.SOURCE_STAFF):
        qs = qs.filter(source=params["source"])
    date_from = _parse_date(params.get("date_from"), "date_from")
    date_to = _parse_date(params.get("date_to"), "date_to")
    if date_from:
        qs = qs.filter(started_at__gte=_local_day_bounds(date_from)[0])
    if date_to:
        qs = qs.filter(started_at__lt=_local_day_bounds(date_to)[1])
    q = params.get("q", "").strip()
    if q:
        qs = qs.filter(
            Q(player__name__icontains=q)
            | Q(player__phone__icontains=q)
            | Q(player__email__icontains=q)
            | Q(game__icontains=q)
        )
    total, rows, limit, offset = _page(request, qs.order_by("-started_at"))
    return Response(
        {
            "count": total,
            "limit": limit,
            "offset": offset,
            "results": s.StaffPlaySessionSerializer(rows, many=True).data,
        }
    )


@mr_view(["GET"], summary="Registered rigs")
def staff_rigs(request):
    staff_from_request(request)
    return Response(s.RigSerializer(Rig.objects.all(), many=True).data)
