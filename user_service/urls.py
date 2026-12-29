"""
URL configuration for user_service project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.conf import settings
from django.contrib import admin
from django.urls import path, include

from maps.urls import navigation_urlpatterns
from user_service.views import version

urlpatterns = [
    path("admin/", admin.site.urls),
    path("version/", version, name="version"),
    path("maps/", include((navigation_urlpatterns, "maps"), namespace="public-maps")),
    path(
        "api/",
        include(
            [
                path("user/", include("user.urls", namespace="api-user")),
                path("newsfeed/", include("newsfeed.urls", namespace="api-newsfeed")),
                path("diary/", include("diary.urls", namespace="api-diary")),
                path("notes/", include("notes.urls", namespace="api-notes")),
                path("realm/", include("community.urls", namespace="api-community")),
                path("entity/", include("entity.urls", namespace="api-entity")),
                path("interests/", include("interests.urls", namespace="api-interests")),
                path("maps/", include("maps.urls", namespace="api-maps")),
                path("events/", include("event.urls", namespace="api-events")),
            ]
        ),
    ),
]

# Routed only when silk is installed -- see INSTALLED_APPS in settings.
if settings.DEBUG:
    urlpatterns += [path("silk/", include("silk.urls", namespace="silk"))]
