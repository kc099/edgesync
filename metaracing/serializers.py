import re

from rest_framework import serializers

from .models import (
    BIRTH_YEARS_CHOICES,
    DURATION_CHOICES,
    GAME_OPTIONS,
    PERSONA_CHOICES,
    DateOverride,
    Game,
    PlaySession,
    Player,
    Rig,
    ScheduleBreak,
    WeeklyHours,
)

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'-]{1,99}$")
HHMM = "%H:%M"


def normalize_phone(value: str) -> str:
    """Return a 10-digit Indian mobile number or raise ValidationError."""
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if not re.fullmatch(r"[6-9]\d{9}", digits):
        raise serializers.ValidationError("Enter a valid 10-digit mobile number")
    return digits


def normalize_email(value: str) -> str:
    return (value or "").strip().lower()


def mask_phone(phone: str) -> str:
    return "••••••" + phone[-4:] if len(phone) >= 4 else "••••"


def mask_email(email: str | None) -> str | None:
    if not email:
        return None
    local, _, domain = email.partition("@")
    return f"{local[:2]}{'•' * max(len(local) - 2, 3)}@{domain}"


# ---------------------------------------------------------------- players

def _clean_text(value: str) -> str:
    return " ".join((value or "").split())


class PlayerRegisterSerializer(serializers.Serializer):
    """The registration form (same questions as the old Google Form; the visit
    date and slot are taken from the server clock instead of being typed)."""

    name = serializers.CharField(max_length=100, trim_whitespace=True)
    phone = serializers.CharField(max_length=20)
    email = serializers.EmailField(max_length=254, required=False, allow_blank=True, allow_null=True)
    city = serializers.CharField(max_length=100)
    state = serializers.CharField(max_length=100)
    persona = serializers.ChoiceField(choices=PERSONA_CHOICES)
    birth_years = serializers.ChoiceField(choices=BIRTH_YEARS_CHOICES, required=False, allow_blank=True, default="")
    games = serializers.ListField(child=serializers.ChoiceField(choices=GAME_OPTIONS), min_length=1, max_length=len(GAME_OPTIONS))
    heard_from = serializers.CharField(max_length=100)
    whatsapp_updates = serializers.BooleanField()
    duration_minutes = serializers.ChoiceField(choices=DURATION_CHOICES)

    def validate_city(self, value):
        return _clean_text(value).title()  # "guntur " -> "Guntur", same as imported rows

    def validate_state(self, value):
        return _clean_text(value)

    def validate_heard_from(self, value):
        return _clean_text(value)

    def validate_games(self, value):
        return [g for g in GAME_OPTIONS if g in value]  # dedupe, keep form order

    def validate_name(self, value):
        value = " ".join(value.split())
        if not NAME_RE.match(value):
            raise serializers.ValidationError("Use letters and spaces only")
        return value

    def validate_phone(self, value):
        phone = normalize_phone(value)
        if Player.objects.filter(phone=phone).exists():
            raise serializers.ValidationError("This phone number is already registered")
        return phone

    def validate_email(self, value):
        email = normalize_email(value)
        if not email:
            return None
        if Player.objects.filter(email=email).exists():
            raise serializers.ValidationError("This email is already registered")
        return email


def find_player(identifier: str):
    """A phone number or an email -> Player (or None). Raises on bad input."""
    identifier = (identifier or "").strip()
    if not identifier:
        raise serializers.ValidationError({"identifier": "Enter your mobile number or email"})
    if "@" in identifier:
        email = normalize_email(identifier)
        try:
            serializers.EmailField().run_validation(email)
        except serializers.ValidationError:
            raise serializers.ValidationError({"identifier": "Enter a valid email"})
        return Player.objects.filter(email=email).first()
    try:
        phone = normalize_phone(identifier)
    except serializers.ValidationError:
        raise serializers.ValidationError({"identifier": "Enter a valid 10-digit mobile number or an email"})
    return Player.objects.filter(phone=phone).first()


class PlayerLookupSerializer(serializers.Serializer):
    """Log in with ONE of: identifier (phone or email), phone, or email."""

    identifier = serializers.CharField(max_length=254, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    email = serializers.CharField(max_length=254, required=False, allow_blank=True)

    def validate(self, attrs):
        value = attrs.get("identifier") or attrs.get("phone") or attrs.get("email") or ""
        attrs["player"] = find_player(value)
        return attrs


class PlayerCheckinSerializer(PlayerLookupSerializer):
    """The public check-in form: who, how long, and which rig."""

    duration_minutes = serializers.ChoiceField(choices=DURATION_CHOICES)
    rig = serializers.SlugRelatedField(
        slug_field="code", queryset=Rig.objects.filter(is_active=True),
        error_messages={"does_not_exist": "That rig is no longer available. Pick another one."},
    )


class PublicPlayerSerializer(serializers.ModelSerializer):
    """What a player sees about themselves: contact details are masked,
    because logging in only needs one identifier."""

    phone = serializers.SerializerMethodField()
    email = serializers.SerializerMethodField()

    class Meta:
        model = Player
        fields = ["id", "name", "phone", "email", "created_at"]

    def get_phone(self, obj):
        return mask_phone(obj.phone)

    def get_email(self, obj):
        return mask_email(obj.email)


class PlayerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Player
        fields = [
            "id", "name", "phone", "email", "city", "state", "persona", "birth_years",
            "games", "heard_from", "whatsapp_updates", "created_at",
        ]


class StaffPlayerSerializer(PlayerSerializer):
    session_count = serializers.IntegerField(read_only=True)
    last_played_at = serializers.DateTimeField(read_only=True)

    class Meta(PlayerSerializer.Meta):
        fields = PlayerSerializer.Meta.fields + ["session_count", "last_played_at"]


# ------------------------------------------------------- sessions/games

class RigSerializer(serializers.ModelSerializer):
    class Meta:
        model = Rig
        fields = ["id", "code", "name", "is_active", "last_seen_at"]


class RigCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100, trim_whitespace=True)
    code = serializers.SlugField(max_length=50, required=False, allow_blank=True)

    def validate_code(self, value):
        if value and Rig.objects.filter(code=value).exists():
            raise serializers.ValidationError("A rig with this code already exists")
        return value


class SessionUpdateSerializer(serializers.Serializer):
    rig = serializers.SlugRelatedField(slug_field="code", queryset=Rig.objects.all(), allow_null=True)


class GameSerializer(serializers.ModelSerializer):
    rig = serializers.SerializerMethodField()

    class Meta:
        model = Game
        fields = ["id", "rig", "game", "track", "played_at", "source"]

    def get_rig(self, obj):
        return {"code": obj.rig.code, "name": obj.rig.name} if obj.rig else None


class PlaySessionSerializer(serializers.ModelSerializer):
    slot_start = serializers.TimeField(format=HHMM)
    slot_end = serializers.TimeField(format=HHMM)
    rig = serializers.SerializerMethodField()
    games = GameSerializer(many=True, read_only=True)

    class Meta:
        model = PlaySession
        fields = ["id", "slot_date", "slot_start", "slot_end", "duration_minutes", "rig", "checked_in_at", "source", "games"]

    def get_rig(self, obj):
        return {"code": obj.rig.code, "name": obj.rig.name} if obj.rig else None


class StaffPlaySessionSerializer(PlaySessionSerializer):
    player = serializers.SerializerMethodField()
    recorded_by = serializers.SerializerMethodField()

    class Meta(PlaySessionSerializer.Meta):
        fields = PlaySessionSerializer.Meta.fields + ["player", "notes", "recorded_by"]

    def get_player(self, obj):
        p = obj.player
        return {"id": p.id, "name": p.name, "phone": p.phone, "email": p.email}

    def get_recorded_by(self, obj):
        return obj.recorded_by.username if obj.recorded_by else None


class RigCheckinSerializer(serializers.Serializer):
    """A rig reports a game. Identify the player by phone or email."""

    identifier = serializers.CharField(max_length=254, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    email = serializers.CharField(max_length=254, required=False, allow_blank=True)
    game = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    track = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    best_lap_ms = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=24 * 3600 * 1000)

    def validate(self, attrs):
        value = attrs.get("identifier") or attrs.get("phone") or attrs.get("email") or ""
        player = find_player(value)
        if player is None:
            raise serializers.ValidationError({"player": "No registered player with that phone or email"})
        attrs["player"] = player
        return attrs


class StaffCheckinSerializer(RigCheckinSerializer):
    rig = serializers.SlugRelatedField(slug_field="code", queryset=Rig.objects.all(), required=False, allow_null=True)
    duration_minutes = serializers.ChoiceField(choices=DURATION_CHOICES, required=False, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True, default="", max_length=1000)


# --------------------------------------------------------------- schedule

class WeeklyHoursSerializer(serializers.ModelSerializer):
    opens_at = serializers.TimeField(format=HHMM)
    closes_at = serializers.TimeField(format=HHMM)

    class Meta:
        model = WeeklyHours
        fields = ["weekday", "is_open", "opens_at", "closes_at"]
        extra_kwargs = {"weekday": {"validators": []}}  # PUT replaces all 7 rows

    def validate(self, attrs):
        if attrs.get("is_open", True) and attrs["closes_at"] <= attrs["opens_at"]:
            raise serializers.ValidationError("Closing time must be after opening time")
        return attrs


class ScheduleBreakSerializer(serializers.ModelSerializer):
    starts_at = serializers.TimeField(format=HHMM)
    ends_at = serializers.TimeField(format=HHMM)

    class Meta:
        model = ScheduleBreak
        fields = ["id", "weekday", "starts_at", "ends_at", "label"]

    def validate(self, attrs):
        if attrs["ends_at"] <= attrs["starts_at"]:
            raise serializers.ValidationError("Break must end after it starts")
        return attrs


class DateOverrideSerializer(serializers.ModelSerializer):
    opens_at = serializers.TimeField(format=HHMM, required=False, allow_null=True)
    closes_at = serializers.TimeField(format=HHMM, required=False, allow_null=True)

    class Meta:
        model = DateOverride
        fields = ["id", "date", "is_open", "opens_at", "closes_at", "note"]
        extra_kwargs = {"date": {"validators": []}}  # POST upserts by date

    def validate(self, attrs):
        if attrs.get("is_open"):
            o, c = attrs.get("opens_at"), attrs.get("closes_at")
            if not o or not c:
                raise serializers.ValidationError("Give opening and closing times for special hours")
            if c <= o:
                raise serializers.ValidationError("Closing time must be after opening time")
        else:
            attrs["opens_at"] = attrs["closes_at"] = None
        return attrs
