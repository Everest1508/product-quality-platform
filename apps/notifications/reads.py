"""Per-person read state for tickets and error groups (the sidebar badges)."""
from django.db.models import Exists, OuterRef

from apps.core.ids import row_id
from apps.notifications.models import ReadMark


def unread(qs, user, kind):
    """Narrow a Ticket or ErrorGroup queryset to what `user` has not read."""
    marks = ReadMark.objects.filter(user=user, kind=kind, object_id=OuterRef("pk"))
    if kind == "error":
        marks = marks.filter(seen_count__gte=OuterRef("occurrence_count"))
    return qs.exclude(Exists(marks))


def mark(user, kind, objs):
    """Record that `user` has read these objects (a model instance or an iterable)."""
    if not hasattr(objs, "__iter__"):
        objs = [objs]
    for o in objs:
        ReadMark.objects.update_or_create(
            user=user, kind=kind, object_id=o.pk,
            defaults={"seen_count": getattr(o, "occurrence_count", 0)},
        )


def flag(page_objs, user, kind):
    """Set `.is_unread` on each object of a page, in one query."""
    objs = list(page_objs)
    ids = [o.pk for o in objs]
    seen = dict(ReadMark.objects.filter(user=user, kind=kind, object_id__in=ids).values_list("object_id", "seen_count"))
    for o in objs:
        o.is_unread = o.pk not in seen or (kind == "error" and o.occurrence_count > seen[o.pk])
    return objs


def badges(user, company, role):
    """The sidebar's counts. Tickets and errors count only what is open, unread and yours to open."""
    from apps.attendance.models import AttendanceCorrection
    from apps.notifications.models import Notification
    from apps.products.access import accessible_error_groups, accessible_products, accessible_tickets

    products = accessible_products(user, company)
    mine = Notification.objects.filter(user=user, company=company, read_at__isnull=True)
    admin = role in ("owner", "admin")
    return {
        "open_tickets": unread(accessible_tickets(user, company).filter(product__in=products)
                               .exclude(status__in=["resolved", "closed"]), user, "ticket").count(),
        "open_errors": unread(accessible_error_groups(user, company).filter(product__in=products)
                              .exclude(status__in=["resolved", "ignored"]), user, "error").count(),
        "unread_notifications": mine.count(),
        "pending_corrections": AttendanceCorrection.objects.filter(company=company, status="pending").count() if admin else 0,
        "new_leads": mine.filter(kind="lead").count() if admin else 0,
    }


def mark_selected(user, company, kind, ids):
    """Mark the chosen tickets or error groups read; ids the person cannot open are left out. Returns how many."""
    from apps.products.access import accessible_error_groups, accessible_tickets

    scope = accessible_tickets if kind == "ticket" else accessible_error_groups
    objs = list(scope(user, company).filter(pk__in=[n for n in (row_id(str(i)) for i in ids) if n]))
    mark(user, kind, objs)
    return len(objs)
