import datetime as dt
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Membership
from apps.attendance.models import WEEKEND, weekly_off_for
from apps.dashboards.service import log_activity
from apps.leave.models import LeavePolicy, LeaveRequest
from apps.notifications import service as notifications
from apps.notifications.models import Notification

HALF_DAY = Decimal("0.5")
MAX_AHEAD_DAYS = 5 * 366  # days are counted one by one, so a date like 9999 must be refused before counting


def too_far(end_date):
    return end_date > timezone.localdate() + timedelta(days=MAX_AHEAD_DAYS)


def selected_year(raw):
    try:
        year = int(raw)
    except (TypeError, ValueError):
        return timezone.localdate().year
    return year if 1970 <= year <= 9000 else timezone.localdate().year


def format_days(value):
    """Render a day count for humans, without Decimal's scientific notation.

    ``Decimal("12.0").normalize()`` is ``Decimal('1.2E+1')``, so a naive
    normalize() in a template prints "1.2E+1" (and "1E+1" for ten whole days).

    Coerces to `Decimal` first because the callers are not all `Decimal`:
    `working_days` returns a plain `int`, and this helper is documented as the
    one place a day count is rendered. An `int` reached `.normalize()` and
    raised `AttributeError` -- inside a reason string, so the 500 was
    "AttributeError: 'int' object has no attribute 'normalize'" on a screen
    whose only job was to show a number.
    """
    if value is None:
        return "—"
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    value = value.normalize()
    if value == value.to_integral_value():
        value = value.quantize(Decimal("1"))
    return format(value, "f")


def working_days(start_date, end_date, off=WEEKEND):
    """Days in an inclusive range that are not weekly offs.

    `off` is the company's weekly off weekdays (`weekly_off_for`); the default is
    Saturday and Sunday, so a Friday-to-Monday spell costs 2, not 4. Leave is
    charged in working days. Returns 0 for a range that contains only weekly
    offs, which the form rejects separately with a clearer message.
    """
    if not (start_date and end_date) or end_date < start_date:
        return 0
    count = 0
    cursor = start_date
    while cursor <= end_date:
        if cursor.weekday() not in off:
            count += 1
        cursor += timedelta(days=1)
    return count


def charge_days(start_date, end_date, is_half_day, off=WEEKEND):
    """Days this request costs: 0.5 for a half day, else working days."""
    if is_half_day:
        return HALF_DAY
    return Decimal(working_days(start_date, end_date, off))


def policies_for(company):
    return list(LeavePolicy.objects.filter(company=company))


def get_policy(company, pk):
    """Fetch a policy scoped to the company, or None."""
    return LeavePolicy.objects.filter(company=company, pk=pk).first()


def year_of(date):
    return date.year


def _paid_charge(request):
    """Days a request charges against its allowance.

    Only *paid* days consume an allowance -- an unpaid day is not a day of
    allowance spent, it is a day somebody chose (or was told) to go without pay
    for. Charging both would mean a single long request could exhaust the year's
    casual leave with days that were never paid in the first place, and the
    balance would fall without the payslip ever showing why.

    A row with no stored split predates the field; its policy's `is_paid` is the
    only record of the decision, so that is what it charges.
    """
    if request.paid_days is not None:
        return request.paid_days
    return request.days if request.policy.is_paid else Decimal("0.0")


def consumed_days(company, user, policy, year, include_pending=True):
    """Paid days already charged to a user for one policy in one year.

    Approved leave counts always; pending leave also counts by default so two
    applications cannot both claim the last remaining days.
    """
    statuses = ["approved"]
    if include_pending:
        statuses.append("pending")

    qs = LeaveRequest.objects.filter(
        company=company,
        user=user,
        policy=policy,
        status__in=statuses,
        start_date__year=year,
    ).select_related("policy")
    total = sum((_paid_charge(r) for r in qs), Decimal("0.0"))
    return total


def balance_for(company, user, policy, year=None):
    """Remaining *paid* allowance for one policy, as a dict for templates."""
    year = year or timezone.localdate().year
    limit = policy.max_days_per_year
    approved = consumed_days(company, user, policy, year, include_pending=False)
    pending = consumed_days(company, user, policy, year) - approved
    remaining = None if limit is None else max(Decimal("0.0"), limit - approved - pending)
    # The share of the allowance still available, as a whole percent. The dashboard
    # meter draws *this*, so the bar and the "11.5 of 12 left" label say the same
    # thing: it used to draw approved/limit, so a row reading "11.5 left" showed an
    # empty bar. Pending leave is already subtracted from `remaining`, so a reserved
    # day shows as used (the dashboard tints that case purple), not as spare.
    remaining_percent = 0
    if limit:
        remaining_percent = max(0, min(100, int(round(100 * remaining / limit))))
    return {
        "policy": policy,
        "limit": limit,
        "approved": approved,
        "pending": pending,
        "remaining": remaining,
        "limit_label": format_days(limit),
        "approved_label": format_days(approved),
        "pending_label": format_days(pending),
        "remaining_label": format_days(remaining),
        "remaining_percent": remaining_percent,
        "is_unlimited": limit is None,
        "has_pending": pending > 0,
    }


def balances_for(company, user, year=None):
    return [balance_for(company, user, p, year) for p in policies_for(company)]


def is_on_leave(company, user, date):
    """True when an approved request covers this exact date."""
    if not date:
        return False
    return LeaveRequest.objects.filter(
        company=company,
        user=user,
        status="approved",
        start_date__lte=date,
        end_date__gte=date,
    ).exists()


def leave_dates(company, user, start_date, end_date):
    """Set of dates covered by approved leave in an inclusive range."""
    return {
        r.start_date + timedelta(days=i)
        for r in LeaveRequest.objects.filter(
            company=company,
            user=user,
            status="approved",
            start_date__lte=end_date,
            end_date__gte=start_date,
        )
        for i in range((r.end_date - r.start_date).days + 1)
    }


def approved_leave_map(company, start_date, end_date):
    """{user_id: {dates covered by approved leave}} for a whole company.

    One query for every employee, so attendance reports annotate without
    N+1 lookups. Dates are clipped to the requested range so a long leave
    request spanning the boundary does not leak days outside it.
    """
    approved = {}
    for request in LeaveRequest.objects.filter(
        company=company,
        status="approved",
        start_date__lte=end_date,
        end_date__gte=start_date,
    ).only("user_id", "start_date", "end_date"):
        first = max(request.start_date, start_date)
        last = min(request.end_date, end_date)
        days = approved.setdefault(request.user_id, set())
        days.update(
            first + timedelta(days=i) for i in range((last - first).days + 1)
        )
    return approved


def consecutive_run_days(company, user, start_date, end_date, exclude_pk=None):
    """Working days in the unbroken run of leave covering `start_date`.

    The run spans every open request that touches the range, on **any** policy,
    plus the proposed dates themselves (which are not in the database yet).

    Counted in *working* days, not calendar days, to match the unit leave is
    actually charged in. A Friday spell followed by a Monday spell is a
    two-working-day run, not a four-day one -- booking across a weekend is
    normal and must not trip the spell cap.
    """
    occupied = set()
    open_leave = LeaveRequest.objects.filter(
        company=company, user=user, status__in=LeaveRequest.OPEN_STATUSES
    )
    if exclude_pk:
        open_leave = open_leave.exclude(pk=exclude_pk)
    for request in open_leave.only("start_date", "end_date"):
        occupied.update(
            d
            for d in (
                request.start_date + timedelta(days=i)
                for i in range((request.end_date - request.start_date).days + 1)
            )
        )
    occupied.update(
        start_date + timedelta(days=i)
        for i in range((end_date - start_date).days + 1)
    )

    day = start_date
    while day - timedelta(days=1) in occupied:
        day -= timedelta(days=1)
    span_start = day
    day = end_date
    while day + timedelta(days=1) in occupied:
        day += timedelta(days=1)
    span_end = day

    # Decimal, like every other day count here, so `format_days` accepts it.
    return Decimal(working_days(span_start, span_end, weekly_off_for(company)))


def _paid_in_month(company, user, policy, day, exclude_pk=None):
    """Paid days already booked (approved or pending) in `day`'s calendar month."""
    qs = LeaveRequest.objects.filter(
        company=company, user=user, policy=policy, status__in=["approved", "pending"],
        start_date__year=day.year, start_date__month=day.month,
    ).select_related("policy")
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return sum((_paid_charge(r) for r in qs), Decimal("0.0"))


def paid_allowance(company, user, policy, start_date, end_date, days, exclude_pk=None):
    """How many of `days` can be paid, and why not more.

    Two ceilings, and the lower one wins:

      * the remaining annual allowance, and
      * the spell cap, which now limits *paid* days in one unbroken run rather
        than blocking the run. The run already includes this request's own dates
        (`consecutive_run_days` adds them), so those are subtracted to get what
        is already booked -- otherwise a lone 5-day request under a 3-day cap
        would compute zero headroom and be charged entirely unpaid, which is the
        opposite of "the first 3 are paid".

    The subtraction is the span's working days, not `days`. The run is measured
    as a span, so a half day contributes one working day to it; subtracting the
    0.5 charge would leave 0.5 phantom days counted as already booked against
    the cap.

    Returns `None` for "unlimited", which is how an uncapped policy and a
    request smaller than both ceilings come back. `reasons` explains the binding
    constraint in words, because the apply screen and the approver's dialog both
    have to say *why* a request came out part-unpaid.
    """
    if not policy.is_paid:
        # An unpaid type is unpaid in full. It touches neither ceiling: there is
        # no allowance to spend and no paid spell to shorten.
        return Decimal("0.0"), ["This leave type is unpaid."]

    remaining = balance_for(company, user, policy, start_date.year)["remaining"]
    reasons = []
    headroom = None

    cap = policy.max_consecutive_days
    if cap is not None:
        run = consecutive_run_days(company, user, start_date, end_date, exclude_pk)
        already_booked = max(
            Decimal("0.0"),
            run - Decimal(working_days(start_date, end_date, weekly_off_for(company))),
        )
        headroom = max(Decimal("0.0"), cap - already_booked)
        reasons.append(
            f"{policy.name} leave is capped at {format_days(cap)} paid days "
            f"at a time"
        )

    monthly = policy.max_days_per_month
    if monthly is not None:
        # ponytail: the whole request is judged against its start month, so a
        # request crossing into the next month does not get that month's day too.
        used = _paid_in_month(company, user, policy, start_date, exclude_pk)
        month_room = max(Decimal("0.0"), monthly - used)
        headroom = month_room if headroom is None else min(headroom, month_room)
        reasons.append(
            f"{policy.name} leave is capped at {format_days(monthly)} paid "
            f"day(s) a month"
        )

    if remaining is None:
        allowance = headroom
    elif headroom is None:
        allowance = remaining
    else:
        allowance = min(remaining, headroom)

    if allowance is None:
        return None, reasons
    return min(allowance, days), reasons


def auto_split(company, user, policy, start_date, end_date, days, exclude_pk=None):
    """Paid up to the allowance, the rest unpaid.

    **Paid days come from the start of the request.** The allowance covers the
    earliest days and the overflow falls at the tail, which is also the order
    the applicant and the approver both read the split in.

    That ordering is what makes a request straddling two pay cycles priceable:
    payroll bills each cycle separately, so given 3 paid + 2 unpaid over a span
    crossing the boundary, the early cycle bills paid days first and only the
    days that spill past its own end date can land in the later one. If
    `payroll.service.leave_days_in_period` ever reverses this, the same request
    costs a different amount depending on which cycle is being run.
    """
    allowance, reasons = paid_allowance(
        company, user, policy, start_date, end_date, days, exclude_pk=exclude_pk
    )
    if allowance is None:
        return {"paid": days, "unpaid": Decimal("0.0"), "reasons": reasons}
    paid = max(Decimal("0.0"), min(days, allowance))
    unpaid = days - paid
    if unpaid > 0:
        reasons.append(
            f"{format_days(unpaid)} of the {format_days(days)} day(s) will be "
            f"charged as unpaid leave"
        )
    return {"paid": paid, "unpaid": unpaid, "reasons": reasons}


def resolve_split(company, user, policy, start_date, end_date, days, mode, paid,
                  unpaid, exclude_pk=None):
    """The split an approver's form means, checked against the request.

    AUTO recomputes it and ignores whatever the boxes said. MANUAL takes the
    approver's numbers, but never for more days than the request actually spans
    -- a form that can charge 9 paid days for a 3-day request is a form that can
    invent pay. Non-negative, and the two must add up, or the totals quietly stop
    describing the same span the dates do.
    """
    if mode == LeaveRequest.SplitMode.MANUAL:
        if paid is None or unpaid is None:
            raise ValidationError(
                "Enter both paid and unpaid days, or switch the split to automatic."
            )
        if paid < 0 or unpaid < 0:
            raise ValidationError("Paid and unpaid days cannot be negative.")
        total = paid + unpaid
        if total != days:
            raise ValidationError(
                f"Paid plus unpaid must equal the {format_days(days)} day(s) requested."
            )
        return {
            "paid": paid,
            "unpaid": unpaid,
            "reasons": ["Split set manually by the approver."],
        }
    return auto_split(
        company, user, policy, start_date, end_date, days, exclude_pk=exclude_pk
    )


def decision_preview(company, leave):
    """What the approver's dialog needs to show for one pending request.

    The automatic split is recomputed here rather than reusing the applicant's
    stored one: the allowance may have moved since they applied (somebody else
    booked the last paid day), and showing them a stale "3 paid" invites an
    approver to confirm a number the server will reject. A click on Approve
    re-validates regardless -- this is a preview, not the decision.
    """
    try:
        current = auto_split(
            company,
            leave.user,
            leave.policy,
            leave.start_date,
            leave.end_date,
            leave.days,
            exclude_pk=leave.pk,
        )
    except ValidationError:
        # A request that can no longer be split cleanly (its dates are now in
        # the past, say) still has to be reviewable, so the approver can reject
        # it or correct the dates rather than being met with an error page.
        current = {
            "paid": leave.split["paid"],
            "unpaid": leave.split["unpaid"],
            "reasons": [],
        }
    return {
        "paid": current["paid"],
        "unpaid": current["unpaid"],
        "reasons": current["reasons"],
        "paid_label": format_days(current["paid"]),
        "unpaid_label": format_days(current["unpaid"]),
    }


def validate_and_split(
    company, user, policy, start_date, end_date, is_half_day, exclude_pk=None
):
    """Validate a request and return its charge *and* its paid/unpaid split.

    The hard rejections are the ones no amount of goodwill fixes: no dates, an
    inverted range, a start in the past, a weekend-only range, a half day spread
    over two dates, and an overlap with leave already booked. The two policy
    ceilings are not rejections any more -- they decide how much of the request
    is paid, and the rest is unpaid. See `auto_split`.
    """
    if not (start_date and end_date):
        raise ValidationError("Choose a start and end date.")
    if end_date < start_date:
        raise ValidationError("End date cannot be before the start date.")

    today = timezone.localdate()
    if start_date < today:
        raise ValidationError("Leave cannot start in the past.")
    if too_far(end_date):
        raise ValidationError("Leave can be booked up to five years ahead.")

    if is_half_day:
        if start_date != end_date:
            raise ValidationError("A half day can only be taken on a single date.")
        days = HALF_DAY
    else:
        working = working_days(start_date, end_date, weekly_off_for(company))
        if working == 0:
            raise ValidationError("That range is a weekend only.")
        days = Decimal(working)

    clash = LeaveRequest.objects.filter(
        company=company,
        user=user,
        status__in=LeaveRequest.OPEN_STATUSES,
        start_date__lte=end_date,
        end_date__gte=start_date,
    )
    if exclude_pk:
        clash = clash.exclude(pk=exclude_pk)
    if clash.exists():
        raise ValidationError("You already have leave booked across those dates.")

    split = auto_split(
        company, user, policy, start_date, end_date, days, exclude_pk=exclude_pk
    )
    return {"days": days, **split}


def validate_request(
    company, user, policy, start_date, end_date, is_half_day, exclude_pk=None
):
    """The charge in days, or raise ValidationError with the reason.

    A thin wrapper over `validate_and_split` for callers that only need the
    number. The returned charge is the whole span: what is *paid* out of it is
    the split's business, and a caller that ignores the split is not wrong about
    how long the person is away.
    """
    return validate_and_split(
        company, user, policy, start_date, end_date, is_half_day, exclude_pk=exclude_pk
    )["days"]


# --- Team calendar and clashes ---------------------------------------------


def _holiday_dates(company, start, end):
    """Company holidays in a range. Imported late: payroll imports this module."""
    from apps.payroll.models import Holiday

    return {h.date: h.name for h in Holiday.objects.filter(company=company, date__gte=start, date__lte=end)}


def _weekdays_between(start, end, off=WEEKEND):
    days, cursor = [], start
    while cursor <= end:
        if cursor.weekday() not in off:
            days.append(cursor)
        cursor += dt.timedelta(days=1)
    return days


def team_size(company):
    from apps.accounts.models import Membership

    return Membership.objects.filter(company=company).count()


def clash_for(company, user, start, end, exclude_pk=None):
    """Who else is off on the working days between `start` and `end`.

    Only approved leave counts: a pending request is a wish, not an absence.
    Weekly offs and company holidays are skipped, because nobody is missed on them.
    Returns the people (by name), the busiest day with its head count, and the
    team size, so a screen can say "3 of 6 are away on Oct 14".
    """
    others = (
        LeaveRequest.objects.filter(
            company=company, status="approved", start_date__lte=end, end_date__gte=start
        )
        .exclude(user=user)
        .select_related("user")
    )
    if exclude_pk:
        others = others.exclude(pk=exclude_pk)
    holidays = _holiday_dates(company, start, end)
    off = weekly_off_for(company)
    working = [d for d in _weekdays_between(start, end, off) if d not in holidays]
    per_day = {}
    for leave in others:
        name = leave.user.get_full_name() or leave.user.username
        for day in _weekdays_between(max(start, leave.start_date), min(end, leave.end_date), off):
            if day in working:
                per_day.setdefault(day, set()).add(name)
    people = sorted({n for names in per_day.values() for n in names})
    peak_day, peak = None, 0
    for day in sorted(per_day):
        if len(per_day[day]) > peak:
            peak_day, peak = day, len(per_day[day])
    return {
        "people": people,
        "peak": peak,
        "peak_day": peak_day,
        "team": team_size(company),
        "per_day": per_day,
    }


def clash_sentence(clash):
    """One line for a screen or a notification, or '' when nobody else is off."""
    if not clash["people"]:
        return ""
    who = ", ".join(clash["people"][:3]) + (f" and {len(clash['people']) - 3} more" if len(clash["people"]) > 3 else "")
    return (
        f"{who} {'is' if len(clash['people']) == 1 else 'are'} also off. "
        f"Busiest day {clash['peak_day']:%b %d}: {clash['peak']} of {clash['team']} away."
    )


def parse_month(raw):
    """(year, month) from YYYY-MM, else this month."""
    parts = (raw or "").strip().split("-")
    if (len(parts) == 2 and all(p.isascii() and p.isdigit() and len(p) <= 4 for p in parts)
            and 1 <= int(parts[1]) <= 12 and 1900 <= int(parts[0]) <= 2200):
        return int(parts[0]), int(parts[1])
    today = timezone.localdate()
    return today.year, today.month


def month_calendar(company, year, month, show_types=False):
    """Weeks (Monday first) for a month: holidays and who is off each day.

    Approved leave is solid, pending is shown dashed. Rejected and cancelled
    requests are not shown. Leave type is only included when `show_types` is
    set, so a colleague's "sick" is not visible to everyone.
    """
    first = dt.date(year, month, 1)
    last = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    grid_start = first - dt.timedelta(days=first.weekday())
    grid_end = last + dt.timedelta(days=6 - last.weekday())

    holidays = _holiday_dates(company, grid_start, grid_end)
    off = weekly_off_for(company)
    requests = LeaveRequest.objects.filter(
        company=company, status__in=["approved", "pending"], start_date__lte=grid_end, end_date__gte=grid_start
    ).select_related("user", "policy")

    by_day = {}
    for leave in requests:
        name = leave.user.get_full_name() or leave.user.username
        for day in _weekdays_between(max(grid_start, leave.start_date), min(grid_end, leave.end_date), off):
            if day in holidays:
                continue
            by_day.setdefault(day, []).append(
                {
                    "user_id": leave.user_id,
                    "name": name,
                    "first": name.split()[0],
                    "initial": name[:1].upper(),
                    "status": leave.status,
                    "half": leave.is_half_day,
                    "policy": leave.policy.name if show_types else "",
                }
            )

    today = timezone.localdate()
    weeks, cursor = [], grid_start
    while cursor <= grid_end:
        week = []
        for _ in range(7):
            entries = sorted(by_day.get(cursor, []), key=lambda e: (e["status"] != "approved", e["name"].lower()))
            week.append(
                {
                    "date": cursor,
                    "in_month": cursor.month == month,
                    "is_today": cursor == today,
                    "is_weekend": cursor.weekday() in off,
                    "holiday": holidays.get(cursor, ""),
                    "entries": entries,
                    "off_count": sum(1 for e in entries if e["status"] == "approved"),
                }
            )
            cursor += dt.timedelta(days=1)
        weeks.append(week)
    agenda = [d for w in weeks for d in w if d["in_month"] and (d["entries"] or d["holiday"])]
    return {"weeks": weeks, "agenda": agenda, "first": first, "last": last, "team": team_size(company)}


# ── Who may decide, and every change with its side effects. Shared by the HTML pages and the web API. ──

def is_approver(user, company):
    """Company-level approver: the flag, or an owner/admin who already has
    the final say over the workspace."""
    membership = Membership.objects.filter(user=user, company=company).first()
    if not membership:
        return False
    return membership.is_leave_approver or membership.role in (
        Membership.Role.OWNER,
        Membership.Role.ADMIN,
    )


def _approvers(company):
    """Everyone who can decide leave: owners, admins and flagged approvers."""
    return [
        m.user
        for m in Membership.objects.filter(company=company)
        .filter(Q(is_leave_approver=True) | Q(role__in=[Membership.Role.OWNER, Membership.Role.ADMIN]))
        .select_related("user")
    ]


def _name(user):
    return user.get_full_name() or user.username


def _log(leave, actor, event, title, description="", metadata=None):
    log_activity(leave.company, event, title, description=description, actor=actor,
                 target_content_type="leave_request", target_object_id=leave.pk, metadata=metadata)


def announce_request(leave):
    """Log a new request and tell the approvers, with who else is off."""
    who = _name(leave.user)
    _log(
        leave, leave.user, "leave_requested", f"{who} applied for {leave.policy.name} leave",
        description=f"{leave.span_label} · {leave.days_label}",
        metadata={
            "policy": leave.policy.name,
            "start_date": leave.start_date.isoformat(),
            "end_date": leave.end_date.isoformat(),
            "days": str(leave.days),
        },
    )
    clash = clash_for(leave.company, leave.user, leave.start_date, leave.end_date, exclude_pk=leave.pk)
    body = f"{leave.span_label} · {leave.days_label}. {clash_sentence(clash)}".strip()
    notifications.notify_many(
        _approvers(leave.company),
        company=leave.company,
        kind=Notification.Kind.LEAVE_REQUEST,
        title=f"{who} asked for {leave.policy.name} leave",
        body=body,
        url=reverse("leave:approvals"),
        actor=leave.user,
    )


def withdraw(leave, actor):
    leave.status = LeaveRequest.Status.CANCELLED
    leave.decided_at = timezone.now()
    leave.decided_by = actor
    leave.save(update_fields=["status", "decided_at", "decided_by", "updated_at"])
    _log(leave, actor, "leave_cancelled", f"{_name(leave.user)} withdrew a {leave.policy.name} leave request",
         description=leave.span_label)


def reject(leave, actor, note):
    """A rejection has no paid/unpaid split to record, and no date rules: a request whose date has passed
    must still be closable."""
    leave.status = LeaveRequest.Status.REJECTED
    leave.decision_note = (note or "").strip()
    leave.decided_by = actor
    leave.decided_at = timezone.now()
    leave.save(update_fields=["status", "decided_by", "decided_at", "decision_note", "updated_at"])
    _after_decision(leave, actor, "leave_rejected", "rejected")


def approve(leave, actor, cleaned):
    """`cleaned` is a valid `LeaveDecisionForm.cleaned_data`: the approver may change the dates and the split."""
    leave.start_date = cleaned["start_date"]
    leave.end_date = cleaned["end_date"]
    leave.is_half_day = cleaned.get("is_half_day", False)
    leave.days = cleaned["days"]
    leave.paid_days = cleaned["paid_days"]
    leave.unpaid_days = cleaned["unpaid_days"]
    leave.split_mode = cleaned.get("split_mode") or LeaveRequest.SplitMode.AUTO
    leave.status = LeaveRequest.Status.APPROVED
    leave.decided_by = actor
    leave.decided_at = timezone.now()
    leave.decision_note = cleaned.get("note", "").strip()
    leave.save(update_fields=["start_date", "end_date", "is_half_day", "days", "paid_days", "unpaid_days",
                              "split_mode", "status", "decided_by", "decided_at", "decision_note", "updated_at"])
    _after_decision(leave, actor, "leave_approved", "approved")


def _after_decision(leave, actor, event, verb):
    notifications.notify(
        user=leave.user,
        company=leave.company,
        kind=Notification.Kind.LEAVE_DECISION,
        title=f"Your {leave.policy.name} leave was {verb}",
        body=(leave.decision_note or f"{leave.span_label} · {leave.days_label}")[:200],
        url=reverse("leave:my_leave"),
        actor=actor,
    )
    _log(
        leave, actor, event, f"{leave.policy.name} leave for {_name(leave.user)} {leave.status}",
        description=leave.span_label,
        metadata={
            "decided_by": actor.username,
            "status": leave.status,
            # The split is on the audit trail, not just the row: "approved"
            # alone cannot answer what somebody was paid for.
            "paid_days": str(leave.split["paid"]),
            "unpaid_days": str(leave.split["unpaid"]),
            "split_mode": leave.split_mode,
        },
    )


def log_policy(policy, actor, created):
    word = "created" if created else "updated"
    description = policy.annual_limit_label if created else f"{policy.annual_limit_label} · {policy.consecutive_limit_label}"
    log_activity(
        policy.company, f"leave_policy_{word}", f"{policy.name} leave policy {word}", description=description,
        actor=actor, target_content_type="leave_policy", target_object_id=policy.pk,
        metadata={
            "policy": policy.name,
            "max_days_per_year": str(policy.max_days_per_year),
            "max_consecutive_days": str(policy.max_consecutive_days),
        },
    )
