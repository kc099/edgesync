from django.contrib import admin

from .models import DateOverride, Game, PlaySession, Player, Rig, ScheduleBreak, WeeklyHours


@admin.register(Player)
class PlayerAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "email", "created_at")
    search_fields = ("name", "phone", "email")


class GameInline(admin.TabularInline):
    model = Game
    extra = 0


@admin.register(PlaySession)
class PlaySessionAdmin(admin.ModelAdmin):
    list_display = ("player", "slot_date", "slot_start", "slot_end", "source", "recorded_by")
    list_filter = ("source", "slot_date")
    search_fields = ("player__name", "player__phone", "player__email")
    raw_id_fields = ("player",)
    inlines = [GameInline]


@admin.register(Rig)
class RigAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "is_active", "last_seen_at")
    readonly_fields = ("key_hash",)


admin.site.register(WeeklyHours)
admin.site.register(ScheduleBreak)
admin.site.register(DateOverride)
