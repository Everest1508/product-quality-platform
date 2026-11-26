"""The product list rules, shared by the HTML page and the web API."""
from datetime import timedelta

from django.db.models import Count
from django.utils import timezone

from apps.ingestion.models import ErrorOccurrence

SORT_MAP = {
    "name": "name",
    "-name": "-name",
    "created": "created_at",
    "-created": "-created_at",
    "versions": "version_count",
    "-versions": "-version_count",
}


def filter_and_sort(request, qs):
    search = request.GET.get("q", "").strip()
    if search:
        qs = qs.filter(name__icontains=search)
    sort = request.GET.get("sort", "name")
    if sort in ("versions", "-versions"):
        qs = qs.annotate(version_count=Count("versions"))
    return qs.order_by(SORT_MAP.get(sort, "name"), "id")


def summary(cards):
    """The tiles above the list. `cards` must cover every product the person can open, not one page."""
    return {
        "products": len(cards),
        "open_errors": sum(c["open_errors"] for c in cards),
        "open_tickets": sum(c["open_tickets"] for c in cards),
        "attention": sum(1 for c in cards if c["health"] != "healthy"),
    }


def daily_errors(company, product_ids):
    """{product id: error occurrences on each of the last 7 days, oldest first}."""
    since = timezone.localdate() - timedelta(days=6)
    rows = (
        ErrorOccurrence.objects.filter(
            company=company, error_group__product_id__in=product_ids, created_at__date__gte=since
        )
        .values_list("error_group__product_id", "created_at__date")
        .annotate(n=Count("pk"))
        .order_by()
    )
    counts = {(pid, day): n for pid, day, n in rows}
    return {pid: [counts.get((pid, since + timedelta(days=i)), 0) for i in range(7)] for pid in product_ids}
