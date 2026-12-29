"""Who is online, and what they are doing.

Activity is derived on the server from the page path, never from text the
browser sends, so a client cannot label itself as something else. Labels name
the kind of page and (for tickets and errors) a number, never a title or a
product name: the people looking at this list may not have access to the
product, so a name would leak what they cannot open.
"""

import logging
import re
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import Membership
from apps.presence.models import PresenceSession

logger = logging.getLogger(__name__)

# A heartbeat arrives every 25 seconds. Three missed beats and the tab is gone.
STALE_AFTER = timedelta(seconds=75)
PURGE_AFTER = timedelta(minutes=5)

_ACTIVITY = [
    (r"^/(dashboards)?/?$", "On the home dashboard"),
    (r"^/dashboards/reports", "Reading reports"),
    (r"^/dashboards/audit", "Reading the audit log"),
    (r"^/tickets/(\d+)/?$", "Viewing ticket #{0}"),
    (r"^/tickets/(create|new)", "Creating a ticket"),
    (r"^/tickets/", "Browsing tickets"),
    (r"^/errors/(\d+)/?$", "Looking at error group #{0}"),
    (r"^/errors/", "Browsing errors"),
    (r"^/products/\d+/tickets", "Browsing tickets"),
    (r"^/products/\d+/errors", "Browsing errors"),
    (r"^/products/", "Browsing products"),
    (r"^/dsr/", "Filling in the DSR"),
    (r"^/attendance/team", "Checking team attendance"),
    (r"^/attendance/timesheet", "Reviewing timesheets"),
    (r"^/attendance/", "On attendance"),
    (r"^/leave/approvals", "Reviewing leave requests"),
    (r"^/leave/", "On leave"),
    (r"^/payroll/me", "Reading their payslips"),
    (r"^/payroll/", "In an admin area"),
    (r"^/feedback/", "Reading feedback"),
    (r"^/automation/", "Editing automation rules"),
    (r"^/team/", "Managing the team"),
    (r"^/profile/", "On their profile"),
]
_COMPILED = [(re.compile(pattern), label) for pattern, label in _ACTIVITY]
# The ticket a page belongs to, so a ticket can show who else has it open. Only a
# ticket number is exposed, the same number the activity label already carries.
_TICKET_PATH = re.compile(r"^/(?:products/\d+/)?tickets/(\d+)/?$")


def ticket_id_for(path):
    match = _TICKET_PATH.match((path or "")[:255])
    return int(match.group(1)) if match else None


def activity_for(path):
    path = (path or "")[:255]
    for pattern, label in _COMPILED:
        match = pattern.match(path)
        if match:
            return label.format(*match.groups())
    return "Using the app"


def snapshot(company):
    """The list the browser renders, as plain JSON-safe dicts."""
    from apps.attendance.models import AttendanceRecord
    from apps.tickets.models import Ticket

    now = timezone.now()
    PresenceSession.objects.filter(company=company, last_seen__lt=now - PURGE_AFTER).delete()

    sessions = (
        PresenceSession.objects.filter(company=company, last_seen__gte=now - STALE_AFTER)
        .select_related("user")
        .order_by("-last_seen")
    )
    by_user = {}
    for session in sessions:
        by_user.setdefault(session.user_id, []).append(session)
    if not by_user:
        return []

    roles = dict(
        Membership.objects.filter(company=company, user_id__in=by_user).values_list("user_id", "role")
    )
    clocked_in = {
        r.user_id: r.check_in
        for r in AttendanceRecord.objects.filter(
            company=company,
            user_id__in=by_user,
            date=timezone.localdate(),
            check_in__isnull=False,
            check_out__isnull=True,
        )
    }
    busy = {}
    for user_id in Ticket.assignees.through.objects.filter(
        ticket__company=company,
        ticket__status="in_progress",
        user_id__in=by_user,
    ).values_list("user_id", flat=True):
        busy[user_id] = busy.get(user_id, 0) + 1

    rows = []
    for user_id, user_sessions in by_user.items():
        active = [s for s in user_sessions if s.is_active]
        lead = (active or user_sessions)[0]
        user = lead.user
        rows.append(
            {
                "user_id": user_id,
                "name": user.get_full_name() or user.username,
                "username": user.username,
                "role": roles.get(user_id, ""),
                "status": "online" if active else "away",
                "activity": lead.activity if active else "Away from the keyboard",
                "tabs": len(user_sessions),
                "ticket_id": ticket_id_for(lead.path) if active else None,
                "clocked_in_at": clocked_in[user_id].isoformat() if user_id in clocked_in else None,
                "tickets_in_progress": busy.get(user_id, 0),
                "since": min(s.connected_at for s in user_sessions).isoformat(),
            }
        )
    rows.sort(key=lambda r: (r["status"] != "online", r["name"].lower()))
    return rows


def snapshot_for_company_id(company_id):
    from apps.accounts.models import Company

    company = Company.objects.filter(pk=company_id).first()
    return snapshot(company) if company else []


def beat(user, company, body):
    """The polling fallback for the socket: record that this tab is here and return who else is."""
    body = body if isinstance(body, dict) else {}
    tab = "".join(ch for ch in str(body.get("tab", "")) if ch.isalnum())[:24] or "tab"
    path = str(body.get("path", ""))[:255]
    active = bool(body.get("active", True))
    activity = activity_for(path)

    row, created = PresenceSession.objects.get_or_create(
        channel_name=f"http.{user.pk}.{tab}",
        defaults={"company": company, "user": user, "path": path, "activity": activity, "is_active": active},
    )
    changed = created
    if not created:
        changed = (
            (row.path, row.activity, row.is_active) != (path, activity, active)
            or timezone.now() - row.last_seen > STALE_AFTER
        )
        row.path, row.activity, row.is_active = path, activity, active
        row.last_seen = timezone.now()
        row.save(update_fields=["path", "activity", "is_active", "last_seen"])

    users = snapshot(company)
    if changed:
        # Tabs that do have a socket should hear about this one right away.
        _broadcast(company.pk, users)
    return users


def _broadcast(company_id, users):
    """Send the list to every open tab. Best effort: a Redis outage must not fail the write that caused it."""
    try:
        layer = get_channel_layer()
        if layer is not None:
            async_to_sync(layer.group_send)(
                f"presence_{company_id}", {"type": "presence.changed", "users": users}
            )
    except Exception:
        logger.warning("presence broadcast failed", exc_info=True)


def attendance_changed(sender, instance, **kwargs):
    """The list shows who is checked in, so any change to today's attendance (a punch, an approved
    correction, an admin's edit) sends it again, once the change is saved."""
    if instance.date != timezone.localdate():
        return

    def send():
        users = snapshot_for_company_id(instance.company_id)
        if users:
            _broadcast(instance.company_id, users)

    transaction.on_commit(send, robust=True)


# A browser on another host (the Vercel app) has no session cookie for the socket's host, so it
# asks the API (which it can call) for a short-lived ticket and opens the socket with it.
TICKET_SALT = "presence-ws"
TICKET_MAX_AGE = 60


def make_ticket(user, company_id):
    from django.core import signing
    return signing.dumps({"u": user.pk, "c": company_id}, salt=TICKET_SALT)


def read_ticket(token):
    """(user, company_id) for a good ticket of a person still in that company, else None."""
    from django.contrib.auth import get_user_model
    from django.core import signing
    from apps.accounts.models import Membership
    try:
        data = signing.loads(token, salt=TICKET_SALT, max_age=TICKET_MAX_AGE)
        user = get_user_model().objects.get(pk=data["u"], is_active=True)
    except (signing.BadSignature, KeyError, get_user_model().DoesNotExist):
        return None
    if not Membership.objects.filter(user=user, company_id=data["c"]).exists():
        return None
    return user, data["c"]
