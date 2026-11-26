"""What happens when a ticket is changed: the change itself plus its side effects (history, Discord, notices, DSR).

The HTML pages and the web API both call these, so a change does the same things wherever it is made.
Access is the caller's job: check `require_ticket_access` first.
"""
from apps.accounts.models import Membership
from apps.core.timefmt import t12
from apps.dashboards.service import log_activity
from apps.notifications import service as notices
from apps.notifications.models import Notification
from apps.products.access import product_users, user_has_product_access
from apps.products.webhook import notify_ticket_assigned, notify_ticket_created, notify_ticket_status_changed
from apps.tickets import mentions
from apps.tickets.models import Ticket, TicketComment


def display_name(user):
    return user.get_full_name() or user.username


def _log(ticket, company, actor, event_type, title, description="", ticket_id=None, **metadata):
    log_activity(company, event_type, title, description=description, actor=actor,
                 target_content_type="ticket", target_object_id=ticket_id or ticket.pk,
                 metadata={"product_id": ticket.product_id, **metadata})


def create_ticket(ticket, company, actor, assignees):
    """Save a new, unsaved ticket. Returns the people left out because they cannot open its product."""
    ticket.company, ticket.created_by, ticket.source = company, actor, Ticket.Source.MANUAL
    ticket.save()
    assignees, skipped = list(assignees), []
    if ticket.product_id:
        allowed = set(product_users(ticket.product, company).values_list("pk", flat=True))
        skipped = [u for u in assignees if u.pk not in allowed]
        assignees = [u for u in assignees if u.pk in allowed]
    ticket.set_assignees(assignees, actor=actor)
    notify_ticket_created(ticket)
    _log(ticket, company, actor, "ticket_created", f"Ticket {ticket.key} created", ticket.title)
    return skipped


def skipped_message(ticket, skipped):
    names = ", ".join(display_name(u) for u in skipped)
    return f"Not assigned (no access to {ticket.product.name}): {names}." if skipped else ""


def finish_edit(ticket, company, actor, assignees=None):
    """After a ticket's own fields were saved: apply the assignees (when given) and record the edit."""
    if assignees is not None:
        ticket.set_assignees(assignees, actor=actor)
    _log(ticket, company, actor, "ticket_updated", f"Ticket {ticket.key} updated", ticket.title)


def change_status(ticket, company, actor, new_status):
    """Move a ticket to a valid status. Returns (what happened, a reminder to log time or "")."""
    from apps.dsr.service import needs_time_notice

    old_value, old_display = ticket.status, ticket.get_status_display()
    ticket.transition_to(new_status, actor=actor)
    notify_ticket_status_changed(ticket, old_display)
    notices.notify_many(
        ticket.watchers.all(), company=company, kind=Notification.Kind.COMMENT,
        title=f"{ticket.key} moved to {ticket.get_status_display()}", body=ticket.title,
        url=f"/tickets/{ticket.pk}/", actor=actor)
    _log(ticket, company, actor, "ticket_status_changed", f"Ticket {ticket.key} status changed",
         f"{old_display} → {ticket.get_status_display()}", **{"from": old_value, "to": ticket.status})
    return (f"{ticket.key}: status {old_display} → {ticket.get_status_display()}.",
            needs_time_notice(company, actor, ticket))


def change_priority(ticket, company, actor, new_priority):
    """Set a valid priority. Returns the old one's label."""
    old = ticket.get_priority_display()
    ticket.priority = new_priority
    ticket.save(update_fields=["priority", "updated_at"])
    new = ticket.get_priority_display()
    _log(ticket, company, actor, "ticket_priority_changed", f"Ticket {ticket.key} priority changed to {new}",
         **{"from": old, "to": new})
    return old


def assign(ticket, company, actor, users):
    """Replace the assignees. An open ticket becomes Assigned, and an Assigned one reopens when nobody is left.
    Returns the names ("nobody" when empty)."""
    old = set(ticket.assignees.values_list("pk", flat=True))
    users = list(users)
    ticket.set_assignees(users, actor=actor)
    before, after = ("open", "assigned") if users else ("assigned", "open")
    if ticket.status == before:
        ticket.status = after
        ticket.save(update_fields=["status", "updated_at"])
    new = sorted(ticket.assignees.values_list("pk", flat=True))
    names = ", ".join(display_name(a) for a in ticket.assignees.order_by("username")) or "nobody"
    notify_ticket_assigned(ticket)
    joined = ",".join(map(str, new))
    _log(ticket, company, actor, "ticket_assigned", f"Ticket {ticket.key} assigned", f"Assigned to {names}",
         assigned_to=joined, **{"from": ",".join(map(str, sorted(old))), "to": joined})
    return names


def change_deadline(ticket, company, actor, deadline):
    old = ticket.deadline
    ticket.deadline = deadline
    ticket.save(update_fields=["deadline", "updated_at"])
    when = lambda d: f"{d:%Y-%m-%d} {t12(d)}"  # noqa: E731
    if old and deadline:
        text = f"from {when(old)} to {when(deadline)}"
    else:
        text = when(deadline) if deadline else "Deadline cleared"
    _log(ticket, company, actor, "ticket_deadline_changed", f"Ticket {ticket.key} deadline changed", text,
         **{"from": old.isoformat() if old else None, "to": deadline.isoformat() if deadline else None})


def add_comment(ticket, company, actor, body):
    comment = TicketComment.objects.create(ticket=ticket, company=company, author=actor, body=body)
    mentioned = mentions.resolve(body, ticket, company)
    comment.mentions.set(mentioned)
    _notify_comment(ticket, company, actor, body, mentioned)
    _log(ticket, company, actor, "ticket_commented", f"Comment on ticket {ticket.key}", body[:200])
    return comment


def _notify_comment(ticket, company, actor, body, mentioned):
    """Mentioned people get a mention; the assignees, the creator and followers get a
    plain comment notice. Nobody gets both, and the author gets neither."""
    who = display_name(actor)
    snippet = body.strip().replace("\n", " ")[:140]
    url = f"/tickets/{ticket.pk}/"
    notices.notify_many(mentioned, company=company, kind=Notification.Kind.MENTION,
                        title=f"{who} mentioned you on ticket {ticket.key}", body=snippet, url=url, actor=actor)
    already = {u.pk for u in mentioned}
    others = [u for u in ticket.assignees.all() if u.pk not in already]
    if ticket.created_by and ticket.created_by.pk not in already:
        others.append(ticket.created_by)
    # Followers too, once each: someone can be an assignee and a follower.
    seen = already | {u.pk for u in others}
    others += [u for u in ticket.watchers.all() if u.pk not in seen]
    notices.notify_many(others, company=company, kind=Notification.Kind.COMMENT,
                        title=f"{who} commented on ticket {ticket.key}", body=snippet, url=url, actor=actor)


def set_following(ticket, company, actor, following):
    """Follow or unfollow. Does nothing when it is already so. Returns whether anything changed."""
    if ticket.watchers.filter(pk=actor.pk).exists() == following:
        return False
    if following:
        ticket.watchers.add(actor)
        _log(ticket, company, actor, "ticket_followed", f"{actor.username} is following {ticket.key}", ticket.title[:200])
    else:
        ticket.watchers.remove(actor)
        _log(ticket, company, actor, "ticket_unfollowed", f"{actor.username} unfollowed {ticket.key}", ticket.title[:200])
    return True


def can_delete(ticket, user, role):
    """Owners and admins may delete any ticket they can open; everyone else only the ones they created."""
    return role in (Membership.Role.OWNER, Membership.Role.ADMIN) or ticket.created_by_id == user.pk


def delete_ticket(ticket, company, actor):
    ticket_id, key, title = ticket.pk, ticket.key, ticket.title
    ticket.delete()
    _log(ticket, company, actor, "ticket_deleted", f"Ticket {key} deleted", title, ticket_id=ticket_id)
    return key


def delete_many(ids, company, actor, role, product=None):
    """Delete the tickets in `ids` that this person may delete; the rest are skipped. Returns how many went."""
    scope = Ticket.objects.filter(company=company)
    if product is not None:
        scope = scope.filter(product=product)
    deleted = 0
    for ticket_id in ids:
        try:
            ticket = scope.get(pk=ticket_id)
        except (Ticket.DoesNotExist, ValueError, TypeError, OverflowError):
            continue
        if ticket.product_id and not user_has_product_access(actor, company, ticket.product):
            continue
        if can_delete(ticket, actor, role):
            delete_ticket(ticket, company, actor)
            deleted += 1
    return deleted
