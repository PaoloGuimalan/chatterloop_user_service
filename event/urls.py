from django.urls import path
from event import views

app_name = "event"

urlpatterns = [
    path("", views.CalendarView.as_view(), name="calendar"),
    path("hosts/", views.HostView.as_view(), name="hosts"),
    path("time-zone/", views.TimeZoneView.as_view(), name="time-zone"),
    path("profiles/<str:entity_id>/", views.ProfileEventsView.as_view(), name="profile-events"),
    path("<str:event_id>/", views.SeriesView.as_view(), name="series"),
    path("<str:event_id>/participation/", views.ParticipationView.as_view(), name="participation"),
    path("<str:event_id>/members/", views.EventMembersView.as_view(), name="members"),
    path("<str:event_id>/members/<str:member_id>/", views.EventMemberView.as_view(), name="remove-member"),
    path("<str:event_id>/notifications/", views.EventNotificationsView.as_view(), name="notifications"),
    path("<str:event_id>/invites/", views.EventInvitesView.as_view(), name="invites"),
    path("<str:event_id>/invites/<str:invite_id>/", views.InviteDecisionView.as_view(), name="invite-decision"),
    path("<str:event_id>/occurrences/<str:slot>/", views.OccurrenceView.as_view(), name="occurrence"),
]
