from django.urls import path, re_path
from .item_views import ItemDetailView, ItemListView, ItemSourcesView, ItemViewportView, PinIconCatalogView
from .views import DirectionsView, PlaceSearchView, ThemeDetailView, ThemeListView


app_name = "maps"

navigation_urlpatterns = [
    re_path(r"^places/?$", PlaceSearchView.as_view(), name="places"),
    re_path(r"^directions/?$", DirectionsView.as_view(), name="directions"),
]

urlpatterns = [
    *navigation_urlpatterns,
    path("pin-icons/", PinIconCatalogView.as_view(), name="pin-icon-list"),
    path("items/", ItemListView.as_view(), name="item-list"),
    path("items/sources/", ItemSourcesView.as_view(), name="item-sources"),
    path("items/viewport/", ItemViewportView.as_view(), name="item-viewport"),
    path("items/<uuid:item_id>/", ItemDetailView.as_view(), name="item-detail"),
    path("themes/", ThemeListView.as_view(), name="theme-list"),
    path("themes/<int:pk>/", ThemeDetailView.as_view(), name="theme-detail"),
]
