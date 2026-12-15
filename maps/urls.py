from django.urls import path
from .views import ThemeDetailView, ThemeListView


app_name = "maps"

urlpatterns = [
    path("themes/", ThemeListView.as_view(), name="theme-list"),
    path("themes/<int:pk>/", ThemeDetailView.as_view(), name="theme-detail"),
]
