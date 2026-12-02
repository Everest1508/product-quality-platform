from datetime import date, datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.http import Http404
from django.utils import timezone

from .registry import PERIODS, REPORTS, Ctx, period_dates

ROW_LIMIT = 500


def _parse(raw):
    try:
        parsed = date.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return parsed if 1970 <= parsed.year <= 9000 else None  # the ends of the calendar overflow


def show(v):
    """(text, is_number) for one table cell."""
    if v is None or v == "":
        return "—", False
    if isinstance(v, datetime):
        t = timezone.localtime(v) if timezone.is_aware(v) else v
        return f"{t:%d %b %Y}, {t:%I:%M %p}".replace(" 0", " "), False
    if isinstance(v, date):
        return f"{v:%d %b %Y}".lstrip("0"), False
    if isinstance(v, (int, Decimal)) and not isinstance(v, bool):
        return f"{v:,}", True
    if isinstance(v, float):
        return f"{v:,.2f}".rstrip("0").rstrip("."), True
    return str(v), False


class RunView:
    """Reads a report's filters from the request. The API builds the report from this."""

    def context(self, request, key):
        rep = REPORTS.get(key)
        admin = request.company_role in ("owner", "admin")
        if not rep or (rep.admin and not admin):
            raise Http404
        g = request.GET
        today = timezone.localdate()
        preset = g.get("period") if g.get("period") in dict(PERIODS) else ""
        start, end = _parse(g.get("start")), _parse(g.get("end"))
        if preset or not (start and end):
            start, end = period_dates(preset or "30d", today)
        if start > end:
            start, end = end, start
        ctx = Ctx(user=request.user, company=request.company, start=start, end=end, is_admin=admin)
        if "product" in rep.filters and g.get("product", "").isdigit():
            ctx.product = ctx.products.filter(pk=g["product"]).first()
        if "person" in rep.filters and admin and g.get("person", "").isdigit():
            ctx.person = get_user_model().objects.filter(pk=g["person"], memberships__company=request.company).first()
        return rep, ctx, preset
