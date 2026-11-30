"""Every change a person can make to an error group, with its side effects.

Used by the HTML pages and the web API. Callers check access first.
"""
from apps.dashboards.service import log_activity
from apps.tickets.models import Ticket


def _log(group_id, product_id, company, actor, event, title, description, **metadata):
    log_activity(company, event, title, description=description, actor=actor, target_content_type="error",
                 target_object_id=group_id, metadata={"product_id": product_id, **metadata})


def _set(group, status):
    group.status = status
    group.save(update_fields=["status"])


def change_status(group, company, actor, status):
    old = group.status
    _set(group, status)
    _log(group.pk, group.product_id, company, actor, "error_status_changed", f"Error #{group.pk} status changed",
         f"{old} → {status}", **{"from": old, "to": status})


def ignore(group, company, actor):
    _set(group, "ignored")
    _log(group.pk, group.product_id, company, actor, "error_ignored", f"Error #{group.pk} ignored", group.title)


def resolve(group, company, actor):
    _set(group, "resolved")
    _log(group.pk, group.product_id, company, actor, "error_resolved", f"Error #{group.pk} resolved", group.title)


def convert_to_ticket(group, company, actor):
    ticket = Ticket.objects.create(
        company=company,
        title=f"Error: {group.title}"[:Ticket._meta.get_field("title").max_length],
        description=(
            f"Auto-created from error #{group.pk}.\n\n"
            f"Fingerprint: {group.fingerprint}\n"
            f"Severity: {group.severity}\n"
            f"Occurrences: {group.occurrence_count}\n"
            f"Affected users: {group.affected_user_count}"
        ),
        ticket_type="bug",
        priority="high" if group.severity in ("critical", "high") else "medium",
        source="manual",
        created_by=actor,
        product=group.product,
        linked_error_group=group,
    )
    log_activity(company, "ticket_created", f"Ticket {ticket.key} created from error #{group.pk}",
                 description=ticket.title, actor=actor, target_content_type="ticket", target_object_id=ticket.pk,
                 metadata={"product_id": group.product_id, "error_group_id": group.pk})
    return ticket


def delete(group, company, actor):
    """Only owners and admins may call this."""
    pk, product_id, title = group.pk, group.product_id, group.title
    group.delete()
    _log(pk, product_id, company, actor, "error_deleted", f"Error #{pk} deleted", title)
