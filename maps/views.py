from django.shortcuts import get_object_or_404
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Theme


class ThemeListView(APIView):
    def get(self, request):
        return Response(list(Theme.objects.values("id", "name", "description")))


class ThemeDetailView(APIView):
    def get(self, request, pk):
        themes = Theme.objects.values("id", "name", "description", "light_style", "dark_style")
        return Response(get_object_or_404(themes, pk=pk))
