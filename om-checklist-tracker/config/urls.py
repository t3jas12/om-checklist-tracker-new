from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("django-admin/", admin.site.urls),
    path("dgpr/", include("dgpr.urls")),
    path("reports/", include("reports.urls")),
    path("", include("checklist.urls")),
]
