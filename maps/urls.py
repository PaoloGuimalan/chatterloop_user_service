from django.urls import path, re_path
from .views import DirectionsView, PlaceSearchView, ThemeDetailView, ThemeListView


app_name = "maps"

navigation_urlpatterns = [
    re_path(r"^places/?$", PlaceSearchView.as_view(), name="places"),
    re_path(r"^directions/?$", DirectionsView.as_view(), name="directions"),
]

urlpatterns = [
    *navigation_urlpatterns,
    path("themes/", ThemeListView.as_view(), name="theme-list"),
    path("themes/<int:pk>/", ThemeDetailView.as_view(), name="theme-detail"),
]
