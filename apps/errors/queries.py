"""The error list rules: filters, search and sorting.

The HTML pages (global and per product) and the web API all use these, so they give the same results.
A wrong value never crashes: it matches nothing (or, for sort, falls back to the default).
"""
from django.db.models import Case, IntegerField, Value, When

from apps.ingestion.models import ErrorGroup
from apps.tickets.queries import _ID

OPEN_EXCLUDED = ("resolved", "ignored")
SORT_FIELDS = {"last_seen": "last_seen", "severity": "severity", "count": "occurrence_count", "title": "title"}
SORT_KEYS = tuple(SORT_FIELDS)


def filter_product(request, qs):
    """Separate from the rest: the per-product list has its product already."""
    product_id = request.GET.get("product")
    if product_id:
        qs = qs.filter(product_id=product_id) if _ID.match(product_id) else qs.none()
    return qs


def apply_error_filters(request, qs):
    status = request.GET.get("status")
    if status:
        qs = qs.filter(status=status)
    severity = request.GET.get("severity")
    if severity:
        qs = qs.filter(severity=severity)
    search = request.GET.get("q", "").strip()
    if search:
        qs = qs.filter(title__icontains=search)
    return qs


def sort_errors(request, qs):
    """Order by ``?sort=`` (default newest seen). Severity goes by how bad it is, not by spelling."""
    sort = request.GET.get("sort", "")
    if sort.removeprefix("-") not in SORT_KEYS:
        sort = "-last_seen"
    descending, name = sort.startswith("-"), sort.removeprefix("-")
    if name == "severity":
        rank = Case(*[When(severity=value, then=Value(i)) for i, (value, _) in enumerate(ErrorGroup.SEVERITY_CHOICES)],
                    default=Value(len(ErrorGroup.SEVERITY_CHOICES)), output_field=IntegerField())
        order = rank.desc() if descending else rank.asc()
    else:
        order = ("-" if descending else "") + SORT_FIELDS[name]
    return qs.order_by(order, "-id")  # the newest id breaks ties, so rows never jump between pages


def linked_tickets(request, error_group):
    """Tickets raised from this error, limited to ones the person may open."""
    from apps.products.access import accessible_tickets

    return list(
        accessible_tickets(request.user, request.company)
        .filter(linked_error_group=error_group)
        .select_related("product")
        .order_by("-created_at")
    )
