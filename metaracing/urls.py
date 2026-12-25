from django.urls import path

from . import views

urlpatterns = [
    # Public
    path("schedule/", views.schedule_day, name="mr-schedule"),
    path("rigs/", views.public_rigs, name="mr-rigs"),
    # Players
    path("players/", views.player_register, name="mr-player-register"),
    path("players/lookup/", views.player_lookup, name="mr-player-lookup"),
    path("players/checkin/", views.player_checkin, name="mr-player-checkin"),
    path("players/me/", views.player_me, name="mr-player-me"),
    # Rigs (X-Rig-Key)
    path("rig/checkins/", views.rig_checkin, name="mr-rig-checkin"),
    # MetaRacing admin (StaffAccount token)
    path("staff/login/", views.staff_login, name="mr-staff-login"),
    path("staff/me/", views.staff_me, name="mr-staff-me"),
    path("staff/stats/", views.staff_stats, name="mr-staff-stats"),
    path("staff/players/", views.staff_players, name="mr-staff-players"),
    path("staff/players/<int:player_id>/", views.staff_player_detail, name="mr-staff-player-detail"),
    path("staff/sessions/", views.staff_sessions, name="mr-staff-sessions"),
    path("staff/sessions/<int:session_id>/", views.staff_session_detail, name="mr-staff-session-detail"),
    path("staff/rigs/", views.staff_rigs, name="mr-staff-rigs"),
    path("staff/rigs/<int:rig_id>/", views.staff_rig_detail, name="mr-staff-rig-detail"),
    path("staff/rigs/<int:rig_id>/rotate-key/", views.staff_rig_rotate_key, name="mr-staff-rig-rotate-key"),
    path("staff/schedule/", views.staff_schedule, name="mr-staff-schedule"),
    path("staff/schedule/weekly/", views.staff_schedule_weekly, name="mr-staff-schedule-weekly"),
    path("staff/schedule/breaks/", views.staff_schedule_breaks, name="mr-staff-schedule-breaks"),
    path("staff/schedule/breaks/<int:break_id>/", views.staff_schedule_break_detail, name="mr-staff-schedule-break"),
    path("staff/schedule/overrides/", views.staff_schedule_overrides, name="mr-staff-schedule-overrides"),
    path("staff/schedule/overrides/<int:override_id>/", views.staff_schedule_override_detail, name="mr-staff-schedule-override"),
]
