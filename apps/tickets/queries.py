"""The ticket list rules: filters, search, sorting and a ticket's history.

The HTML pages (global and per product) and the web API all use these, so they give the same results.
Filters read `request.GET` and `request.user`. A wrong value never crashes: it simply matches nothing
(or, for sort, falls back to the default).
"""
import re

from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from apps.tickets.models import Ticket

# Statuses that no longer count as work in progress. The sidebar badge, the
# dashboard and the list headers all use this one definition, so the numbers agree.
OPEN_EXCLUDED = ("resolved", "closed")

# AUM-14, aum14, "aum 14" and AUM-014 name ticket 14 of AUM; a bare AUM names all of that product's tickets.
TICKET_KEY = re.compile(r"^([A-Za-z][A-Za-z0-9]{1,5}?)[-\s]?0*(\d+)$")
BARE_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9]{1,5}$")
_NO_PRODUCT_KEY = re.compile(r"^#0*([0-9]{1,18})$")  # "#12" is the key of a ticket without a product
_ID = re.compile(r"^[0-9]{1,18}$")  # anything longer does not fit the database

SORT_KEYS = ("created", "updated", "priority", "status", "title")
# Priority sorts by how urgent it is and status by the workflow, not by spelling. Order = the order of the choices.
_RANKED = {"priority": Ticket.Priority.values, "status": Ticket.Status.values}


def key_q(query):
    """Tickets whose key the text names, or None when the text does not look like a key."""
    m = _NO_PRODUCT_KEY.match(query)
    if m:
        return Q(product__isnull=True, pk=int(m.group(1)))
    m = TICKET_KEY.match(query)
    if m:
        return Q(product__key__iexact=m.group(1), number=int(m.group(2))) if len(m.group(2)) <= 9 else None
    if BARE_KEY.match(query):
        return Q(product__key__iexact=query)
    return None


def apply_ticket_filters(request, qs):
    """Apply the shared ticket filter querystring to ``qs`` (not ``status`` or ``sort``).

    Returns ``(qs, ctx)`` where ``ctx`` holds the ``current_*`` values used to re-render the filter bar.
    """
    ctx = {}

    search = request.GET.get("q", "").strip()
    if search:
        by_key = key_q(search)
        qs = qs.filter(Q(title__icontains=search) | by_key) if by_key else qs.filter(title__icontains=search)
    ctx["search"] = search

    ticket_type = request.GET.get("type")
    if ticket_type:
        qs = qs.filter(ticket_type=ticket_type)
    ctx["current_type"] = ticket_type

    priority = request.GET.get("priority")
    if priority:
        qs = qs.filter(priority=priority)
    ctx["current_priority"] = priority

    product_id = request.GET.get("product")
    if product_id:
        qs = qs.filter(product_id=product_id) if _ID.match(product_id) else qs.none()
    ctx["current_product"] = product_id

    assigned = request.GET.get("assigned")
    if assigned == "me":
        qs = qs.filter(assignees=request.user)
    elif assigned == "unassigned":
        qs = qs.filter(assignees__isnull=True)
    elif assigned:
        qs = qs.filter(assignees__id=assigned).distinct() if _ID.match(assigned) else qs.none()
    ctx["current_assigned"] = assigned

    overdue = request.GET.get("overdue")
    if overdue:  # any non-empty value turns it on
        qs = qs.filter(deadline__isnull=False, deadline__lt=timezone.now()).exclude(status__in=OPEN_EXCLUDED)
    ctx["current_overdue"] = overdue

    ctx["current_sort"] = request.GET.get("sort", "")
    return qs, ctx


def filter_status(request, qs):
    """The status filter. Separate because the boards show one column per status and do not use it."""
    status = request.GET.get("status")
    return qs.filter(status=status) if status else qs


def _order(field):
    name = field.lstrip("-")
    if name not in _RANKED:
        return field
    rank = Case(*[When(**{name: value}, then=Value(i)) for i, value in enumerate(_RANKED[name])],
                default=Value(-1), output_field=IntegerField())
    return rank.desc() if field.startswith("-") else rank.asc()


def sort_tickets(request, qs, default):
    """Order by the ``sort`` querystring, else by ``default`` (a tuple of field names).
    The newest id breaks ties, so a ticket never jumps between pages."""
    sort = request.GET.get("sort", "")
    if sort.removeprefix("-") in SORT_KEYS:
        fields = (sort + "_at" if sort.removeprefix("-") in ("created", "updated") else sort,)
    else:
        fields = default
    return qs.order_by(*[_order(f) for f in fields], "-id")


def ticket_activity(ticket, company):
    """The ticket's history as the detail page shows it: oldest first, first 100, comments left out."""
    from apps.dashboards.models import ActivityLog

    return (ActivityLog.objects.filter(company=company, target_content_type="ticket", target_object_id=ticket.pk)
            .exclude(event_type="ticket_commented").select_related("actor").order_by("created_at", "id")[:100])
