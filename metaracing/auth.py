"""
Tokens and request authentication for the MetaRacing API.

Tokens are signed with Django's SECRET_KEY through django.core.signing,
using salts that no other part of EdgeSync uses. They are not SimpleJWT
tokens, so an EdgeSync login can never be used here and a MetaRacing
token can never be used on EdgeSync endpoints.

Every MetaRacing view replaces authentication_classes so DRF's global
JWTAuthentication does not try (and fail) to parse these tokens.
"""

from django.core import signing
from django.utils.crypto import salted_hmac
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed, NotAuthenticated

from .models import Player, Rig, StaffAccount

PLAYER_SALT = "metaracing.player-token"
STAFF_SALT = "metaracing.staff-token"
PLAYER_TOKEN_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
STAFF_TOKEN_MAX_AGE = 60 * 60 * 12  # 12 hours


class MetaRacingAuthHeader(BaseAuthentication):
    """Authenticates nobody; it only lets DRF answer 401 (not 403) with a
    WWW-Authenticate header. Views resolve the caller themselves."""

    def authenticate(self, request):
        return None

    def authenticate_header(self, request):
        return 'Bearer realm="metaracing"'


def _password_fingerprint(staff: StaffAccount) -> str:
    # Changing the password changes this, which invalidates old tokens.
    return salted_hmac("metaracing.staff-pw", staff.password).hexdigest()[:16]


def make_player_token(player: Player) -> str:
    return signing.dumps({"p": player.pk}, salt=PLAYER_SALT, compress=True)


def make_staff_token(staff: StaffAccount) -> str:
    return signing.dumps({"s": staff.pk, "f": _password_fingerprint(staff)}, salt=STAFF_SALT, compress=True)


def _bearer(request) -> str:
    header = request.META.get("HTTP_AUTHORIZATION", "")
    if not header.startswith("Bearer "):
        raise NotAuthenticated("Login required")
    return header[7:].strip()


def _load(token: str, salt: str, max_age: int) -> dict:
    try:
        data = signing.loads(token, salt=salt, max_age=max_age)
    except signing.SignatureExpired:
        raise AuthenticationFailed("Session expired, please log in again")
    except signing.BadSignature:
        raise AuthenticationFailed("Invalid token")
    if not isinstance(data, dict):
        raise AuthenticationFailed("Invalid token")
    return data


def player_from_request(request) -> Player:
    data = _load(_bearer(request), PLAYER_SALT, PLAYER_TOKEN_MAX_AGE)
    player = Player.objects.filter(pk=data.get("p")).first()
    if not player:
        raise AuthenticationFailed("Invalid token")
    return player


def staff_from_request(request) -> StaffAccount:
    data = _load(_bearer(request), STAFF_SALT, STAFF_TOKEN_MAX_AGE)
    staff = StaffAccount.objects.filter(pk=data.get("s"), is_active=True).first()
    if not staff or data.get("f") != _password_fingerprint(staff):
        raise AuthenticationFailed("Invalid token")
    return staff


def rig_from_request(request) -> Rig:
    raw_key = request.META.get("HTTP_X_RIG_KEY", "").strip()
    if not raw_key:
        raise NotAuthenticated("X-Rig-Key header required")
    rig = Rig.objects.filter(key_hash=Rig.hash_key(raw_key), is_active=True).first()
    if not rig:
        raise AuthenticationFailed("Unknown or inactive rig key")
    return rig
