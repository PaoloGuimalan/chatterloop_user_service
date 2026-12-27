from django.shortcuts import get_object_or_404
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Theme
from .places import search_places
from .serializers import DirectionsSerializer, PlaceSearchSerializer
from .services import get_maps_service
from .services.errors import MapsServiceError


class ThemeListView(APIView):
    def get(self, request):
        return Response(list(Theme.objects.values("id", "name", "description")))


class ThemeDetailView(APIView):
    def get(self, request, pk):
        themes = Theme.objects.values("id", "name", "description", "light_style", "dark_style")
        return Response(get_object_or_404(themes, pk=pk))


class MapsNavigationView(APIView):
    def handle_exception(self, exc):
        if isinstance(exc, MapsServiceError):
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
            return Response(
                {"code": exc.code, "detail": str(exc)}, status=exc.status_code, headers=headers,
            )
        return super().handle_exception(exc)


class PlaceSearchView(MapsNavigationView):
    def get(self, request):
        search = PlaceSearchSerializer(data=request.query_params)
        search.is_valid(raise_exception=True)
        actor = getattr(request, "entity", None)
        response = Response(search_places(
            search.validated_data["q"], search.validated_data["limit"], actor,
        ))
        if actor is not None:
            response["Cache-Control"] = "private, no-store"
        return response


class DirectionsView(MapsNavigationView):
    def post(self, request):
        directions = DirectionsSerializer(data=request.data)
        directions.is_valid(raise_exception=True)
        return Response(get_maps_service().get_directions(**directions.validated_data))
