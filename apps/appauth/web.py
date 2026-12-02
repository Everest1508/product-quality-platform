import csv
from datetime import datetime, timedelta
from email.utils import parseaddr

from django.conf import settings
from django.contrib import messages
from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View

from apps.appauth import mailflare_backend, staff
from apps.appauth.access import PlatformAdminRequiredMixin
from apps.appauth.models import AppAuthEvent, AppCard, AppUser, MailLog, MailflareConfig
from apps.core.pagination import paginate


SORTS = {"created": "created_at", "-created": "-created_at", "login": "last_login_at", "-login": "-last_login_at"}


def _filtered(request):
    qs = AppUser.objects.all()
    g = request.GET
    if g.get("status") in ("active", "revoked", "deleted"):
        qs = qs.filter(status=g["status"])
    else:
        qs = qs.exclude(status="deleted")
    if g.get("provider") in ("password", "google", "apple"):
        qs = qs.filter(auth_provider=g["provider"])
    q = (g.get("q") or "").strip()
    if q:
        qs = qs.filter(Q(email__icontains=q) | Q(name__icontains=q))
    if g.get("from"):
        qs = qs.filter(created_at__date__gte=g["from"]) if _is_date(g["from"]) else qs
    if g.get("to"):
        qs = qs.filter(created_at__date__lte=g["to"]) if _is_date(g["to"]) else qs
    return qs.order_by(SORTS.get(g.get("sort"), "-created_at"), "-created_at")


def _is_date(s):
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _stats():
    now = timezone.now()
    today = timezone.localdate()
    live = AppUser.objects.exclude(status="deleted")
    since = lambda d: live.filter(created_at__date__gte=d).count()  # noqa: E731
    by_day = dict(live.filter(created_at__date__gte=today - timedelta(days=29))
                  .annotate(d=TruncDate("created_at")).values_list("d").annotate(n=Count("id")))
    days = [(today - timedelta(days=i)) for i in range(29, -1, -1)]
    series = [{"day": d, "n": by_day.get(d, 0)} for d in days]
    top = max([s["n"] for s in series] + [1])
    for s in series:
        s["pct"] = round(100 * s["n"] / top)
    return {
        "total": live.count(),
        "active_7": live.filter(last_login_at__gte=now - timedelta(days=7)).count(),
        "active_30": live.filter(last_login_at__gte=now - timedelta(days=30)).count(),
        "new_today": since(today),
        "new_week": since(today - timedelta(days=today.weekday())),
        "new_month": since(today.replace(day=1)),
        "google": live.filter(auth_provider="google").count(),
        "password": live.filter(auth_provider="password").count(),
        "revoked": live.filter(status="revoked").count(),
        "google_pct": round(100 * live.filter(auth_provider="google").count() / max(live.count(), 1)),
        "series": series,
    }




def _safe_cell(v):
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in "=+-@\t\r" else v  # no spreadsheet formula injection from a user-chosen name


def export_users(request):
    """CSV of the current filtered list."""
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = 'attachment; filename="app-users.csv"'
    w = csv.writer(resp)
    w.writerow(["id", "email", "name", "provider", "status", "email_verified", "created_at", "last_login_at", "revoked_at", "revoked_reason"])
    for u in _filtered(request).iterator():
        w.writerow([_safe_cell(x) for x in (u.id, u.email, u.name, u.auth_provider, u.status, u.email_verified,
                                            u.created_at.isoformat(), u.last_login_at and u.last_login_at.isoformat(),
                                            u.revoked_at and u.revoked_at.isoformat(), u.revoked_reason)])
    return resp








def mail_stats():
    """Mail sent through Mailflare: counts and the last 30 days."""
    today = timezone.localdate()
    sent = MailLog.objects.filter(status="sent")
    by_day = dict(sent.filter(created_at__date__gte=today - timedelta(days=29)).annotate(d=TruncDate("created_at"))
                  .values_list("d").annotate(n=Count("id")))
    series = [{"day": d, "n": by_day.get(d, 0)} for d in (today - timedelta(days=i) for i in range(29, -1, -1))]
    top = max([x["n"] for x in series] + [1])
    for x in series:
        x["pct"] = round(100 * x["n"] / top)
    return {
        "today": sent.filter(created_at__date=today).count(),
        "week": sent.filter(created_at__date__gte=today - timedelta(days=6)).count(),
        "month": sent.filter(created_at__date__gte=today - timedelta(days=29)).count(),
        "total": sent.count(),
        "failed": MailLog.objects.filter(status="failed", created_at__date__gte=today - timedelta(days=29)).count(),
        "series": series,
    }


def email_state():
    """(saved row, settings in use, why they cannot be used, the sender does not match). The key stays inside `cfg`."""
    row = MailflareConfig.objects.first()
    try:
        cfg, broken = mailflare_backend.load_config(), ""
    except mailflare_backend.MailflareError as e:
        cfg, broken = None, str(e)
    default_from = parseaddr(settings.DEFAULT_FROM_EMAIL)[1]
    mismatch = bool(cfg and cfg.source == "env" and cfg.from_address and default_from.lower() != cfg.from_address.lower())
    return row, cfg, broken, mismatch


