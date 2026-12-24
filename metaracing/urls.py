from django.urls import path

from . import views

urlpatterns = [
    # Players (public)
    path("players/", views.player_register, name="mr-player-register"),
    path("players/lookup/", views.player_lookup, name="mr-player-lookup"),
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
    path("staff/rigs/", views.staff_rigs, name="mr-staff-rigs"),
]
