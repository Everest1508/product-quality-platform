"""Everything here is a machine address: the JSON API, webhooks, Server Operator sign-in and the admin.

The website that used to live on this server moved to a separate app. Every other address answers with one
"moved" page (apps/core/moved.py) that points to the same page on the new address.
"""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path, re_path

from apps.core.moved import moved, service_worker_retire
from apps.leads.views import LeadWebhookView
from apps.webapi.errors import not_found as web_not_found

urlpatterns = [
    # The React app's API. It ends in its own JSON catch-all, so nothing under /api/web/ ever answers HTML.
    path("api/web", web_not_found),
    path("api/web/", include("apps.webapi.urls")),
    path("admin/", admin.site.urls),
    path("api/v1/leads/<str:token>/", LeadWebhookView.as_view(), name="lead_webhook"),
    path("api/", include("apps.ingestion.urls")),
    path("api/", include("apps.core.urls")),
    path("api/", include("apps.dsr.api_urls")),
    path("api/app-auth/", include("apps.appauth.urls")),
    path("api/serop/", include("apps.serop.urls")),
    # Server Operator signs in here.
    path("", include("apps.accounts.urls")),
    # Browsers that installed the old website's offline worker are told to drop it.
    path("sw.js", service_worker_retire),
    re_path(r"^(?P<path>.*)$", moved),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
