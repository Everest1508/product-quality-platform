"""The one web page this server still shows: the CRM now lives at another address.

The website was replaced by a separate app. This view answers every address that is not part of the API, the admin
or a webhook, so an old bookmark lands on a clear message with a link to the same page on the new address.
"""

from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache


@never_cache
def moved(request, path=""):
    if request.method not in ("GET", "HEAD"):
        # A form or script still posting here would otherwise get a page it cannot read.
        return HttpResponse("This address has moved.\n", status=410, content_type="text/plain; charset=utf-8")
    base = settings.NEW_APP_URL.rstrip("/")
    here = request.get_full_path()
    response = render(request, "moved.html", {
        "base": base,
        "host": urlsplit(base).netloc,
        "target": base + here if here != "/" else base,
        "asked_for": here if here != "/" else "",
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
