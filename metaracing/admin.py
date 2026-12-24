from django.contrib import admin

from .models import PlaySession, Player, Rig


@admin.register(Player)
class PlayerAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "email", "created_at")
    search_fields = ("name", "phone", "email")


@admin.register(PlaySession)
class PlaySessionAdmin(admin.ModelAdmin):
    list_display = ("player", "rig", "game", "started_at", "source", "recorded_by")
    list_filter = ("source", "rig")
    search_fields = ("player__name", "player__phone", "player__email", "game")
    raw_id_fields = ("player",)


@admin.register(Rig)
class RigAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "is_active", "last_seen_at")
    readonly_fields = ("key_hash",)
