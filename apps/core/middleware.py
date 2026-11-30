import json
import time

from django.contrib import messages
from django.contrib.auth import logout
from django.db import connection
from django.shortcuts import redirect

from apps.accounts.access import NO_WORKSPACE_MESSAGE, has_no_workspace, pick_membership
from apps.accounts.models import Membership
from apps.core.templatetags.toast_tags import TOAST_TAGS
from apps.webapi import WEB_API_PREFIX


class ServerTimingMiddleware:
    """Tell the browser how long the server took, so a slow page can be blamed correctly.

    Adds `Server-Timing: app;dur=<ms>, db;dur=<ms>;desc="<n> queries"`. In the browser's
    Network tab the Timing panel shows it. If "Waiting for server response" is much bigger
    than `app`, the time is going on the network or a proxy, not in this app.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        stats = {"n": 0, "db": 0.0}

        def count(execute, sql, params, many, context):
            start = time.perf_counter()
            try:
                return execute(sql, params, many, context)
            finally:
                stats["n"] += 1
                stats["db"] += time.perf_counter() - start

        start = time.perf_counter()
        with connection.execute_wrapper(count):
            response = self.get_response(request)
        response["Server-Timing"] = (
            f'app;dur={(time.perf_counter() - start) * 1000:.0f}, '
            f'db;dur={stats["db"] * 1000:.0f};desc="{stats["n"]} queries"'
        )
        return response


class CurrentCompanyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.company = None
        request.company_role = None

        if request.user.is_authenticated:
            memberships = list(
                Membership.objects.select_related("company")
                .filter(user=request.user)
            )
            if memberships:
                membership = pick_membership(request, memberships)
                request.company = membership.company
                request.company_role = membership.role
            elif has_no_workspace(request.user):
                # Removed from their team while signed in: end the session
                # rather than leave them in the app or offer company setup.
                logout(request)
                if request.path.startswith(WEB_API_PREFIX):
                    # No redirect, no HTML, no queued toast: carry on signed out. The API answers 401
                    # "no_workspace" on protected endpoints, and signing in again still works.
                    request.removed_from_workspace = True
                else:
                    messages.error(request, NO_WORKSPACE_MESSAGE)
                    return redirect("accounts:login")

        response = self.get_response(request)
        return response


class HtmxMessagesMiddleware:
    """Hand queued Django messages to htmx as an `HX-Trigger` toast event.

    An htmx swap renders a fragment, not the shell, so the toast seed in
    base.html never runs and the message would surface on some later page.
    Redirects and full pages that already consumed the queue are skipped.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.headers.get("HX-Request") != "true" or response.status_code in (301, 302, 303, 307, 308):
            return response
        storage = getattr(request, "_messages", None)
        if storage is None or storage.used or "HX-Trigger" in response.headers:
            return response
        items = [{"text": str(m), "tags": m.tags if m.tags in TOAST_TAGS else "info"} for m in storage]
        if items:
            response.headers["HX-Trigger"] = json.dumps({"django-message": {"messages": items}})
        return response


class HtmxBoostMiddleware:
    """Ensure boosted navigation targeting the shell receives the full page template.

    When an anchor or form uses `hx-boost="true"` to navigate the page shell (targeting
    `.main`), htmx sends `HX-Request: true`, `HX-Boosted: true`, and either no `HX-Target`
    (since `.main` is a class selector) or `HX-Target: main`. Views checking
    `request.headers.get("HX-Request") == "true"` would return small partial fragments
    (e.g. table rows or inner widgets) without `.main`, breaking htmx swapping.

    However, when an element is boosted within an isolated sub-container with an explicit
    partial target (e.g. `hx-target="#team-main"`), it genuinely expects the partial
    snippet (`attendance/partials/_team_main.html`). Stripping `HX-Request` in that case
    causes the view to render the full outer shell (a duplicate sidebar and topbar)
    inside that sub-container.

    Therefore, we only strip `HTTP_HX_REQUEST` for boosted requests targeting the shell
    (no `HX-Target` or `HX-Target` in ("main", "body")).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        is_boosted = request.META.get("HTTP_HX_BOOSTED") == "true"
        target = request.META.get("HTTP_HX_TARGET")
        hx_req = request.META.get("HTTP_HX_REQUEST")
        is_shell_target = not target or target in ("main", "body")
        if is_boosted and hx_req and is_shell_target:
            del request.META["HTTP_HX_REQUEST"]
            request.__dict__.pop("headers", None)
            try:
                response = self.get_response(request)
            finally:
                request.META["HTTP_HX_REQUEST"] = hx_req
                request.__dict__.pop("headers", None)
            return response
        return self.get_response(request)
