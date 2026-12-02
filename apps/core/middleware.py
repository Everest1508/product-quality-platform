import json
import time

from django.contrib.auth import logout
from django.db import connection

from apps.accounts.access import has_no_workspace, pick_membership
from apps.accounts.models import Membership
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
                # No redirect, no HTML, no queued toast: carry on signed out. The API answers 401
                # "no_workspace" on protected endpoints, and signing in again still works.
                request.removed_from_workspace = True

        response = self.get_response(request)
        return response
