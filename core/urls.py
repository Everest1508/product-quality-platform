from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from apps.leads.views import LeadWebhookView
from django.urls import include, path

from apps.appauth import public as appauth_public
from apps.appauth.web import EmailSettingsView
from apps.core import befui
from django.views.generic import RedirectView

from apps.core.assets import css as app_css, js as app_js
from apps.core.brand import brand_file, favicon_ico
from apps.core.search import SearchView
from apps.webapi.errors import not_found as web_not_found
from apps.core.pwa import manifest, offline, service_worker

urlpatterns = [
    # The React app's API. It ends in its own JSON catch-all, so nothing under /api/web/ ever answers HTML.
    path("api/web", web_not_found),
    path("api/web/", include("apps.webapi.urls")),
    path("favicon.ico", favicon_ico),
    path("manifest.webmanifest", manifest),
    path("search/", SearchView.as_view(), name="search"),
    path("sw.js", service_worker),
    path("offline/", offline),
    path("brand/<str:name>", brand_file),
    path("assets/app.<str:version>.css", app_css),
    path("assets/<slug:name>.<str:version>.js", app_js),
    path("admin/", admin.site.urls),
    path("befui/<path:name>", befui.asset),
    path("api/v1/leads/<str:token>/", LeadWebhookView.as_view(), name="lead_webhook"),
    path("api/", include("apps.ingestion.urls")),
    path("api/", include("apps.core.urls")),
    path("api/", include("apps.dsr.api_urls")),
    path("cardsnap/privacy", appauth_public.privacy),
    path("cardsnap/delete-account", appauth_public.delete_account_page),
    path("api/app-auth/", include("apps.appauth.urls")),
    path("api/serop/", include("apps.serop.urls")),
    path("app-users/", include("apps.appauth.web_urls")),
    path("settings/email/", EmailSettingsView.as_view(), name="email_settings"),
    path("servers/", include("apps.serop.web_urls")),
    path("products/", include("apps.products.urls")),
    path("errors/", include("apps.errors.urls")),
    path("tickets/", include("apps.tickets.urls")),
    path("automation/", include("apps.automation.urls")),
    path("feedback/", include("apps.feedback.urls")),
    path("leads/", include("apps.leads.urls")),
    path("dashboards/", include("apps.dashboards.urls")),
    # Historic singular path, kept alive for old bookmarks and anything that
    # hardcoded it. A redirect, not a second `include`: including the same
    # module twice registers the `dashboards` namespace twice (urls.W005) and
    # makes reverse() ambiguous about which prefix it will produce.
    path("dashboard/", RedirectView.as_view(pattern_name="dashboards:index")),
    path("dsr/", include("apps.dsr.urls")),
    path("attendance/", include("apps.attendance.urls")),
    path("leave/", include("apps.leave.urls")),
    path("expenses/", include("apps.expenses.urls")),
    path("costing/", include("apps.costing.urls")),
    path("payroll/", include("apps.payroll.urls")),
    path("notifications/", include("apps.notifications.urls")),
    path("reports/", include("apps.reports.urls")),
    path("presence/", include("apps.presence.urls")),
    path("", include("apps.accounts.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
