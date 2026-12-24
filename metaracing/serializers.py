import re

from rest_framework import serializers

from .models import PlaySession, Player, Rig

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'-]{1,99}$")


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


class PlayerRegisterSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100, trim_whitespace=True)
    phone = serializers.CharField(max_length=20)
    email = serializers.EmailField(max_length=254)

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
        if Player.objects.filter(email=email).exists():
            raise serializers.ValidationError("This email is already registered")
        return email


class PlayerLookupSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=20)
    email = serializers.EmailField(max_length=254)

    def validate_phone(self, value):
        return normalize_phone(value)

    def validate_email(self, value):
        return normalize_email(value)


class PlayerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Player
        fields = ["id", "name", "phone", "email", "created_at"]


class StaffPlayerSerializer(PlayerSerializer):
    session_count = serializers.IntegerField(read_only=True)
    last_played_at = serializers.DateTimeField(read_only=True)

    class Meta(PlayerSerializer.Meta):
        fields = PlayerSerializer.Meta.fields + ["session_count", "last_played_at"]


class RigSerializer(serializers.ModelSerializer):
    class Meta:
        model = Rig
        fields = ["id", "code", "name", "is_active", "last_seen_at"]


class PlaySessionSerializer(serializers.ModelSerializer):
    rig = serializers.SerializerMethodField()

    class Meta:
        model = PlaySession
        fields = ["id", "rig", "game", "track", "started_at", "ended_at", "best_lap_ms", "source", "created_at"]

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


class SessionWriteSerializer(serializers.Serializer):
    """Fields shared by rig check-ins and staff check-ins."""

    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    email = serializers.EmailField(max_length=254, required=False, allow_blank=True)
    game = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    track = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    started_at = serializers.DateTimeField(required=False)
    ended_at = serializers.DateTimeField(required=False, allow_null=True)
    best_lap_ms = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=24 * 3600 * 1000)

    def validate(self, attrs):
        phone = attrs.get("phone") or ""
        email = attrs.get("email") or ""
        if not phone and not email:
            raise serializers.ValidationError({"player": "Send the player's phone or email"})
        player = None
        if phone:
            player = Player.objects.filter(phone=normalize_phone(phone)).first()
        if player is None and email:
            player = Player.objects.filter(email=normalize_email(email)).first()
        if player is None:
            raise serializers.ValidationError({"player": "No registered player with that phone or email"})
        attrs["player"] = player
        started, ended = attrs.get("started_at"), attrs.get("ended_at")
        if started and ended and ended < started:
            raise serializers.ValidationError({"ended_at": "Must be after started_at"})
        return attrs


class StaffSessionWriteSerializer(SessionWriteSerializer):
    rig = serializers.SlugRelatedField(
        slug_field="code", queryset=Rig.objects.all(), required=False, allow_null=True
    )
    notes = serializers.CharField(required=False, allow_blank=True, default="", max_length=1000)
