"""Team rules and every change to a member or a profile, with its side effects.

Used by the HTML pages and the web API. Callers check that the actor is an owner or admin first.
Forms (`apps.accounts.forms`) do the field checks.
"""
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from apps.accounts.models import Membership
from apps.dashboards.service import log_activity

SORT_KEYS = ("name", "role", "joined")


def filter_members(request, qs, search_email=True):
    """`search_email=False` for people who may not see addresses, so they cannot guess them by searching."""
    search = request.GET.get("q", "").strip()
    if search:
        match = (Q(user__username__icontains=search) | Q(user__first_name__icontains=search)
                 | Q(user__last_name__icontains=search))
        if search_email:
            match |= Q(user__email__icontains=search)
        qs = qs.filter(match)
    role = request.GET.get("role")
    if role:
        qs = qs.filter(role=role)
    return qs


def sort_members(request, qs):
    """`-role` (the default) is the highest role first, by rank rather than spelling."""
    sort = request.GET.get("sort", "")
    if sort.removeprefix("-") not in SORT_KEYS:
        sort = "-role"
    descending, name = sort.startswith("-"), sort.removeprefix("-")
    if name == "role":
        rank = Case(*[When(role=value, then=Value(i)) for i, value in enumerate(Membership.Role.values)],
                    output_field=IntegerField())
        return qs.order_by(rank.asc() if descending else rank.desc(), "user__username")
    field = {"name": "user__username", "joined": "created_at"}[name]
    return qs.order_by(("-" if descending else "") + field, "id")


def role_counts(company):
    rows = Membership.objects.filter(company=company)
    return {role: rows.filter(role=role).count() for role in Membership.Role.values}


def edit_problem(membership):
    """Why this member cannot be edited on the team page, or None."""
    if membership.role == Membership.Role.OWNER:
        # The edit form cannot offer the owner role, so saving it would always demote them.
        return "The owner's account can only be changed by the owner, on their profile."
    return None


def remove_problem(membership, actor):
    if membership.user_id == actor.pk:
        return "You cannot remove yourself."
    if membership.role == Membership.Role.OWNER:
        return "Cannot remove the owner."
    return None


def add_member(form, company, actor):
    membership = form.save()
    log_activity(company, "member_joined", f"{membership.user.username} joined the team",
                 description=f"Added as {membership.get_role_display()}", actor=actor,
                 target_content_type="membership", target_object_id=membership.pk)
    return membership


def edit_member(form, company, actor):
    old_role = form.membership.role
    membership = form.save()
    if membership.role != old_role:
        log_activity(company, "member_role_changed", f"{membership.user.username} role changed",
                     description=f"{old_role} → {membership.role}", actor=actor,
                     target_content_type="membership", target_object_id=membership.pk,
                     metadata={"from": old_role, "to": membership.role})
    return membership


def remove_member(membership, company, actor):
    pk, person = membership.pk, membership.user
    membership.delete()
    wind_down_member(company, person, actor)
    log_activity(company, "member_removed", f"{person.username} removed from team", actor=actor,
                 target_content_type="membership", target_object_id=pk)


def save_profile(form, company, actor):
    form.save()
    if form.changed_data:
        log_activity(company, "profile_updated", "Profile updated", description=", ".join(form.changed_data),
                     actor=actor)


def wind_down_member(company, person, actor):
    """Stop a removed person from lingering in live work; history is left alone.

    Open tickets lose them as an assignee (resolved/closed ones keep it), and a
    new payroll profile dated today switches them off payroll. Old profiles and
    finished payslips are untouched, and the cycle already running still pays
    the days they worked.
    """
    from apps.payroll.models import PayrollProfile
    from apps.tickets.models import Ticket

    done = (Ticket.Status.RESOLVED, Ticket.Status.CLOSED)
    touched = list(Ticket.objects.filter(company=company).filter(
        Q(assignees=person) | Q(assigned_to=person)).exclude(status__in=done).values_list("pk", flat=True))
    for t in Ticket.objects.filter(company=company, assignees=person).exclude(status__in=done):
        t.set_assignees([u for u in t.assignees.all() if u != person], actor=actor)
    for t in Ticket.objects.filter(company=company, assigned_to=person).exclude(status__in=done):
        t.assigned_to = t.assignees.order_by("pk").first()
        t.save(update_fields=["assigned_to", "updated_at"])
    # Leave a trail on tickets left with nobody, so the card says who it was.
    name = person.get_full_name() or person.username
    for t in Ticket.objects.filter(pk__in=touched, assignees__isnull=True):
        t.former_assignees = ", ".join(filter(None, [t.former_assignees, name]))[:255]
        t.save(update_fields=["former_assignees"])

    latest = PayrollProfile.objects.filter(company=company, user=person).order_by("-effective_from").first()
    if latest and latest.is_on_payroll:
        PayrollProfile.objects.update_or_create(
            company=company, user=person, effective_from=timezone.localdate(),
            defaults={
                "monthly_salary": latest.monthly_salary, "daily_rate": latest.daily_rate,
                "currency": latest.currency, "is_on_payroll": False, "notes": "Removed from team",
            },
        )


def create_company(form, user):
    """First-run setup: the company from a valid CompanyCreateForm, with `user` as its owner."""
    company = form.save()
    Membership.objects.create(user=user, company=company, role=Membership.Role.OWNER)
    log_activity(company, "company_created", f"Company '{company.name}' created",
                 description=f"{user.get_full_name() or user.username} set up the workspace", actor=user)
    return company
