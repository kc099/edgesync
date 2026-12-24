"""
Sessions become one-per-player-per-slot; games move to their own table;
opening hours, breaks and date overrides are added.

Existing PlaySession rows (from 0001, one row per check-in) are converted:
each row's started_at is mapped to the 1-hour slot it falls in (venue time,
on the hour), duplicate rows in the same slot are merged into one session,
and any game/rig/track/lap info on them becomes a Game row.
"""

import datetime
from zoneinfo import ZoneInfo

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

VENUE_TZ = ZoneInfo("Asia/Kolkata")


def convert_sessions(apps, schema_editor):
    PlaySession = apps.get_model("metaracing", "PlaySession")
    Game = apps.get_model("metaracing", "Game")
    kept = {}
    for s in PlaySession.objects.order_by("checked_in_at", "id"):
        local = s.checked_in_at.astimezone(VENUE_TZ)
        start = local.replace(minute=0, second=0, microsecond=0)
        key = (s.player_id, start.date(), start.time())
        target = kept.get(key)
        if target is None:
            s.slot_date = start.date()
            s.slot_start = start.time()
            s.slot_end = (start + datetime.timedelta(hours=1)).time()
            s.save(update_fields=["slot_date", "slot_start", "slot_end"])
            kept[key] = target = s
        if s.game or s.track or s.rig_id or s.best_lap_ms:
            Game.objects.create(
                session=target,
                rig_id=s.rig_id,
                game=s.game,
                track=s.track,
                best_lap_ms=s.best_lap_ms,
                played_at=s.checked_in_at,
                source=s.source if s.source in ("rig", "staff") else "staff",
                recorded_by_id=s.recorded_by_id,
            )
        if target.pk != s.pk:
            if s.notes:
                target.notes = (target.notes + "\n" + s.notes).strip()
                target.save(update_fields=["notes"])
            s.delete()


def seed_weekly_hours(apps, schema_editor):
    WeeklyHours = apps.get_model("metaracing", "WeeklyHours")
    for day in range(7):
        WeeklyHours.objects.get_or_create(
            weekday=day, defaults={"is_open": True, "opens_at": datetime.time(9), "closes_at": datetime.time(21)}
        )


class Migration(migrations.Migration):

    dependencies = [
        ("metaracing", "0001_initial"),
    ]

    operations = [
        # ---- new tables
        migrations.CreateModel(
            name="WeeklyHours",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("weekday", models.PositiveSmallIntegerField(choices=[(0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"), (4, "Friday"), (5, "Saturday"), (6, "Sunday")], unique=True)),
                ("is_open", models.BooleanField(default=True)),
                ("opens_at", models.TimeField(default=datetime.time(9, 0))),
                ("closes_at", models.TimeField(default=datetime.time(21, 0))),
            ],
            options={"ordering": ["weekday"]},
        ),
        migrations.CreateModel(
            name="ScheduleBreak",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("weekday", models.PositiveSmallIntegerField(blank=True, choices=[(0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"), (4, "Friday"), (5, "Saturday"), (6, "Sunday")], null=True)),
                ("starts_at", models.TimeField()),
                ("ends_at", models.TimeField()),
                ("label", models.CharField(blank=True, max_length=50)),
            ],
            options={"ordering": ["weekday", "starts_at"]},
        ),
        migrations.CreateModel(
            name="DateOverride",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("date", models.DateField(unique=True)),
                ("is_open", models.BooleanField(default=False)),
                ("opens_at", models.TimeField(blank=True, null=True)),
                ("closes_at", models.TimeField(blank=True, null=True)),
                ("note", models.CharField(blank=True, max_length=100)),
            ],
            options={"ordering": ["date"]},
        ),
        migrations.CreateModel(
            name="Game",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("game", models.CharField(blank=True, max_length=100)),
                ("track", models.CharField(blank=True, max_length=100)),
                ("best_lap_ms", models.PositiveIntegerField(blank=True, null=True)),
                ("played_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("source", models.CharField(choices=[("rig", "Reported by rig"), ("staff", "Entered by staff")], max_length=10)),
                ("recorded_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="recorded_games", to="metaracing.staffaccount")),
                ("rig", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="games", to="metaracing.rig")),
                ("session", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="games", to="metaracing.playsession")),
            ],
            options={"ordering": ["played_at"]},
        ),
        # ---- reshape PlaySession
        migrations.RemoveIndex(model_name="playsession", name="metaracing__player__404e0b_idx"),
        migrations.RemoveIndex(model_name="playsession", name="metaracing__started_7558f3_idx"),
        migrations.RenameField(model_name="playsession", old_name="started_at", new_name="checked_in_at"),
        migrations.AddField(model_name="playsession", name="slot_date", field=models.DateField(null=True)),
        migrations.AddField(model_name="playsession", name="slot_start", field=models.TimeField(null=True)),
        migrations.AddField(model_name="playsession", name="slot_end", field=models.TimeField(null=True)),
        migrations.RunPython(convert_sessions, migrations.RunPython.noop),
        migrations.RunPython(seed_weekly_hours, migrations.RunPython.noop),
        migrations.RemoveField(model_name="playsession", name="rig"),
        migrations.RemoveField(model_name="playsession", name="game"),
        migrations.RemoveField(model_name="playsession", name="track"),
        migrations.RemoveField(model_name="playsession", name="best_lap_ms"),
        migrations.RemoveField(model_name="playsession", name="ended_at"),
        migrations.AlterField(model_name="playsession", name="slot_date", field=models.DateField()),
        migrations.AlterField(model_name="playsession", name="slot_start", field=models.TimeField()),
        migrations.AlterField(model_name="playsession", name="slot_end", field=models.TimeField()),
        migrations.AlterField(
            model_name="playsession",
            name="source",
            field=models.CharField(choices=[("player", "Player logged in"), ("rig", "Reported by rig"), ("staff", "Entered by staff")], max_length=10),
        ),
        migrations.AlterModelOptions(name="playsession", options={"ordering": ["-slot_date", "-slot_start"]}),
        migrations.AddConstraint(
            model_name="playsession",
            constraint=models.UniqueConstraint(fields=("player", "slot_date", "slot_start"), name="mr_one_session_per_slot"),
        ),
        migrations.AddIndex(
            model_name="playsession",
            index=models.Index(fields=["slot_date", "slot_start"], name="mr_session_slot_idx"),
        ),
    ]
