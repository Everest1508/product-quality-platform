"""The one web page this server still shows: the CRM now lives at another address.

The website was replaced by a separate app. This view answers every address that is not part of the API, the admin
or a webhook, so an old bookmark lands on a clear message with a link to the same page on the new address.
"""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache


ID = r"(\d{1,15})"
UUID = r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"

# Old website path -> screen in the new app. `\1` is the id (or report key). Same table as the app's src/lib/appPath.ts.
PATHS = [
    (r"(?:dashboards?/)?", "/home"),
    ("tickets/", "/tickets"), ("tickets/kanban/", "/tickets/board"), ("tickets/list/", "/tickets"),
    (f"tickets/{ID}/", r"/tickets/\1"), (f"tickets/{ID}/edit/", r"/tickets/\1/edit"),
    (rf"products/\d+/tickets/{ID}/", r"/tickets/\1"),
    ("errors/", "/errors"), (f"errors/{ID}/", r"/errors/\1"), (rf"products/\d+/errors/{ID}/", r"/errors/\1"),
    ("products/", "/products"), ("products/projects/", "/projects"),
    (f"products/{ID}/(?:lifecycle|project)/", r"/products/\1/project"),
    (f"dashboards/product/{ID}/", r"/products/\1/dashboard"), ("dashboards/audit/", "/audit"),
    (f"products/{ID}/", r"/products/\1"),
    ("leads/", "/leads"), ("leads/website/", "/leads/website"), (f"leads/{ID}/", r"/leads/\1"),
    ("expenses/", "/expenses"), (f"expenses/{ID}/", r"/expenses/\1"),
    ("costing/", "/costing"), (f"costing/{ID}/", r"/costing/\1"),
    ("automation/", "/automation"), (f"automation/{ID}/edit/", r"/automation/\1/edit"),
    ("feedback/", "/surveys"), (f"feedback/{ID}/", r"/surveys/\1"), ("feedback/cs-hub/", "/customer-success"),
    ("team/", "/team"), (f"team/{ID}/", r"/team/\1"),
    ("reports/", "/reports"), ("reports/([a-z0-9_-]+)/", r"/reports/\1"),
    ("profile/", "/profile"),
    ("leave/", "/leave"), ("leave/apply/", "/leave"), ("leave/approvals/", "/leave/approvals"),
    ("leave/calendar/", "/leave/calendar"), ("leave/policies/", "/leave/policies"),
    ("attendance/", "/attendance"), ("attendance/corrections/", "/attendance/corrections"),
    ("attendance/team/", "/attendance/team"), ("attendance/timesheet/", "/attendance/timesheet"),
    (f"attendance/timesheet/{ID}/", r"/attendance/timesheet/\1"),
    ("payroll/", "/payroll"), ("payroll/preview/", "/payroll/preview"),
    (f"payroll/runs/{ID}/", r"/payroll/runs/\1"), (f"payroll/payslips/{ID}/", r"/payroll/payslips/\1"),
    ("payroll/me/", "/payroll/me"), (f"payroll/me/{ID}/", r"/payroll/me/\1"),
    ("payroll/holidays/", "/payroll/holidays"), ("payroll/profiles/", "/payroll/profiles"),
    ("dsr/", "/dsr/log"), ("dsr/day/", "/dsr"),
    ("notifications/", "/notifications"),
    ("app-users/", "/app-users"), ("app-users/cards/", "/app-users/cards"),
    (f"app-users/cards/{UUID}/", r"/app-users/cards/\1"), ("app-users/scan-quality/", "/app-users/scan-quality"),
    (f"app-users/{UUID}/", r"/app-users/\1"),
    ("settings/email/", "/settings/email"), ("servers/", "/servers"),
]
RULES = [(re.compile(f"^/{src}$"), dest) for src, dest in PATHS]


def new_path(request):
    """The same page in the new app, or "" when there is no such page (the app then opens on Home)."""
    path = request.path
    for pattern, dest in RULES:
        if pattern.match(path):
            to = pattern.sub(dest, path)
            if to == "/attendance":
                keep = [(k, v) for k, v in parse_qsl(request.META.get("QUERY_STRING", "")) if (k == "month" and re.fullmatch(r"\d{4}-\d\d", v)) or (k == "user_id" and re.fullmatch(r"\d{1,15}", v))]
                if keep:
                    to += "?" + urlencode(keep)
            return to
    return ""


@never_cache
def moved(request, path=""):
    if request.method not in ("GET", "HEAD"):
        # A form or script still posting here would otherwise get a page it cannot read.
        return HttpResponse("This address has moved.\n", status=410, content_type="text/plain; charset=utf-8")
    base = settings.NEW_APP_URL.rstrip("/")
    here = request.get_full_path()
    to = new_path(request)
    response = render(request, "moved.html", {
        "base": base,
        "host": urlsplit(base).netloc,
        "target": base + to if to and to != "/home" else base,
        "asked_for": here if to else "",
    })
    response["X-Robots-Tag"] = "noindex"
    return response


def service_worker_retire(request):
    """The old website installed an offline worker that cached its pages. This one removes it and its caches."""
    body = (
        "self.addEventListener('install', () => self.skipWaiting());\n"
        "self.addEventListener('activate', (event) => event.waitUntil((async () => {\n"
        "  for (const key of await caches.keys()) await caches.delete(key);\n"
        "  await self.registration.unregister();\n"
        "  for (const client of await self.clients.matchAll({ type: 'window' })) client.navigate(client.url);\n"
        "})()));\n"
    )
    response = HttpResponse(body, content_type="text/javascript; charset=utf-8")
    response["Cache-Control"] = "no-store"
    return response
