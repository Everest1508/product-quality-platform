from collections import OrderedDict
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.utils import timezone
from django.utils.dates import WEEKDAYS, WEEKDAYS_ABBR

from apps.attendance.models import (
    AttendanceRecord,
    WorkShift,
    format_minutes,
    month_bounds,
    punch,
)
from apps.dashboards.service import log_activity
from apps.notifications import service as notifications
from apps.notifications.models import Notification
from apps.leave.service import _holiday_dates as holiday_names, approved_leave_map
from apps.core.timefmt import t12


def holiday_on(company, day):
    """The name of the company holiday on `day`, or None."""
    return holiday_names(company, day, day).get(day)


def unclosed_days(company, user):
    """Days checked in but never closed out, newest first.

    Query rather than a filter on `is_stale`, which is a property. This is the
    punch panel's warning list, so it deliberately spans **every** month, not
    the one currently being viewed: a punch from last month still costs the
    employee the days between check-in and closing time until it is fixed.
    """
    return AttendanceRecord.objects.filter(
        company=company,
        user=user,
        check_in__isnull=False,
        check_out__isnull=True,
        date__lt=timezone.localdate(),
    ).order_by("-date")


def get_today_record(company, user):
    return AttendanceRecord.objects.filter(
        company=company, user=user, date=timezone.localdate()
    ).first()


def get_who_is_in(company):
    """Members currently on the clock: check-in set, check-out still null.

    This can include yesterday's forgotten check-out, which is the point --
    an admin needs to see it, and the record stays editable.
    """
    records = (
        AttendanceRecord.objects.filter(
            company=company, check_in__isnull=False, check_out__isnull=True
        )
        .select_related("user")
        .order_by("check_in")
    )
    roles = _roles(company)
    return [
        {
            "user": record.user,
            "record": record,
            "role": roles.get(record.user_id, ""),
            "is_stale": record.is_stale,
        }
        for record in records
    ]


def _company_members(company):
    """Everyone with a membership in the company, ordered by username.

    Membership is unique per (user, company), so this cannot yield duplicates.
    """
    from django.contrib.auth import get_user_model

    User = get_user_model()
    return list(User.objects.filter(memberships__company=company).order_by("username"))


def _blank_row(user, on_leave=None):
    """A timesheet row for an employee with no punches in the month."""
    return {
        "user": user,
        "days": [],
        "present_days": 0,
        "absent_days": 0,
        # Left-open days that were never closed out. Distinct from `open_days`
        # in a monthly row, which counted every unclosed day including today's.
        "open_days": 0,
        "total_minutes": 0,
        "late_days": 0,
        "leave_days": set() if on_leave is None else set(on_leave),
    }


def get_team_today(company, day=None):
    """Every member with their record for `day` (default today), checked in or not."""
    day = day or timezone.localdate()
    records = {
        r.user_id: r
        for r in AttendanceRecord.objects.filter(company=company, date=day)
    }
    on_leave = approved_leave_map(company, day, day)
    roles = _roles(company)
    return [
        {
            "user": member,
            "record": records.get(member.pk),
            "role": roles.get(member.pk, ""),
            "on_leave": day in on_leave.get(member.pk, ()),
        }
        for member in _company_members(company)
    ]


def _role_for(user, company):
    from apps.accounts.models import Membership

    membership = Membership.objects.filter(user=user, company=company).first()
    return membership.role if membership else ""


def _roles(company):
    """{user_id: role} in one query, for lists that used to ask once per person."""
    from apps.accounts.models import Membership

    return dict(Membership.objects.filter(company=company).values_list("user_id", "role"))


def get_monthly_rows(company, year, month, user=None):
    """Per-employee totals for one calendar month, for the timesheet grid.

    Every member is listed even when they have no punches in the month, so
    someone who never clocked in reads as 0h rather than silently vanishing
    from the report. Members with no rows at all would otherwise be
    indistinguishable from employees who do not belong to the company.
    """
    first, last = month_bounds(year, month)
    qs = AttendanceRecord.objects.filter(
        company=company, date__gte=first, date__lte=last
    )
    if user is not None:
        qs = qs.filter(user=user)

    on_leave = approved_leave_map(company, first, last)
    shift = shift_for(company)

    by_user = OrderedDict()
    for member in _company_members(company):
        if user is not None and member.pk != user.pk:
            continue
        by_user[member.pk] = _blank_row(member, on_leave.get(member.pk))

    for record in qs.select_related("user").order_by("user__username", "date"):
        row = by_user.get(record.user_id) or by_user.setdefault(
            record.user_id, _blank_row(record.user)
        )
        row["days"].append(record)
        if record.is_stale:
            row["open_days"] += 1

        if record.check_in is not None:
            row["present_days"] += 1
        else:
            row["absent_days"] += 1
        row["total_minutes"] += net_minutes_for(record, shift)
        if record.check_in is not None and late_label_for(record, shift):
            row["late_days"] += 1

    rows = list(by_user.values())
    for row in rows:
        row["leave_day_count"] = len(row.pop("leave_days"))
        row["total_formatted"] = format_minutes(row["total_minutes"])
        row["avg_per_day_formatted"] = (
            format_minutes(round(row["total_minutes"] / row["present_days"]))
            if row["present_days"] else "—"
        )
    return rows


def get_month_grid(company, year, month, user):
    """Calendar grid rows for one employee: day -> record, plus month totals."""
    first, last = month_bounds(year, month)
    records = {
        r.date: r
        for r in AttendanceRecord.objects.filter(
            company=company, user=user, date__gte=first, date__lte=last
        )
    }
    on_leave = approved_leave_map(company, first, last).get(user.pk, set())
    holidays = holiday_names(company, first, last)
    # One shift lookup for the whole month, not one per day.
    shift = shift_for(company)

    # Walk the month so leading/trailing blanks keep their weekday offset.
    days = []
    cursor = first
    while cursor <= last:
        record = records.get(cursor)
        days.append({
            "date": cursor,
            "day": cursor.day,
            "weekday": cursor.weekday(),
            # A weekly off day (Saturday and Sunday unless the company changed
            # them). The key keeps its old name because templates read it.
            # A company holiday is shaded and never counted absent, like a weekly off.
            "is_weekend": shift.is_weekly_off(cursor) or cursor in holidays,
            "holiday": holidays.get(cursor),
            "is_today": cursor == timezone.localdate(),
            "is_future": cursor > timezone.localdate(),
            "record": record,
            "on_leave": cursor in on_leave,
            "net_minutes": net_minutes_for(record, shift) if record else 0,
            "late_label": late_label_for(record, shift)
            if record and record.check_in
            else None,
            "is_unclosed": bool(record and record.is_stale),
        })
        cursor += timedelta(days=1)

    total_minutes = sum(d["net_minutes"] for d in days)
    return {
        "days": days,
        "total_minutes": total_minutes,
        "total_formatted": format_minutes(total_minutes),
        "present_days": sum(1 for d in days if d["record"] and d["record"].check_in),
        # Nobody is absent on a weekly off day, whether or not they came in.
        "absent_days": sum(
            1 for d in days
            if not d["on_leave"] and not d["is_weekend"]
            and (not d["record"] or not d["record"].check_in)
        ),
        "leave_days": sum(1 for d in days if d["on_leave"]),
        "late_days": sum(1 for d in days if d["late_label"]),
        # Only days that are genuinely unclosed, not days still being worked.
        "open_days": sum(1 for d in days if d["is_unclosed"]),
    }


def parse_month(raw):
    """Parse ?month=YYYY-MM, falling back to the current month.

    Anything that is not exactly two numeric parts in range is rejected, so a
    stray value like "2026-1-5-x" cannot resolve to January.
    """
    today = timezone.localdate()
    if raw:
        parts = str(raw).strip().split("-")
        if len(parts) == 2 and all(p.isascii() and p.isdigit() and len(p) <= 4 for p in parts):
            year, month = int(parts[0]), int(parts[1])
            if 1 <= month <= 12 and 1900 <= year <= 2200:
                return year, month
    return today.year, today.month


def month_shift(year, month, delta):
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def month_label(year, month):
    return date(year, month, 1).strftime("%B %Y")


def shift_for(company):
    """The company's `WorkShift`, created with office-policy defaults.

    `get_or_create` rather than a required FK: a company with no shift row must
    still be able to run payroll, and the defaults are the real policy.
    """
    shift, _created = WorkShift.objects.get_or_create(company=company)
    return shift


def weekly_off_label(days, short=False):
    """'Saturday, Sunday' (or 'Sat, Sun'), or 'None' for a seven day week."""
    names = WEEKDAYS_ABBR if short else WEEKDAYS
    return ", ".join(str(names[d]) for d in sorted(days)) or "None"


def set_weekly_off(company, days):
    """Save which weekdays are weekly offs and return them, sorted.

    `days` is whatever a form posted (digit strings, Monday is 0). The text of a
    ValueError is meant for the person. All seven days are refused: with no
    working day there is nothing to be late for and nothing to divide a monthly
    salary by.
    """
    try:
        chosen = sorted({int(d) for d in days})
    except (TypeError, ValueError):
        raise ValueError("Pick weekdays from the list.")
    if any(d not in WEEKDAYS for d in chosen):
        raise ValueError("Pick weekdays from the list.")
    if len(chosen) == len(WEEKDAYS):
        raise ValueError("Leave at least one working day.")
    shift = shift_for(company)
    shift.weekly_off_days = chosen
    shift.save(update_fields=["weekly_off_days", "updated_at"])
    return chosen


def effective_span_for(record, shift=None):
    """The span a day is worth for reporting, even if nobody closed it out.

    An unclosed record is not zero hours: the employee demonstrably worked from
    check-in, and scoring the day 0 quietly costs them a day's pay until an admin
    happens to notice. So an open day counts elapsed time -- **capped at
    `shift.worked_minutes_per_day`**, i.e. assume they left at closing time.

    The cap is not optional. Elapsed time is measured from check-in to *now*, so
    without it a forgotten punch accrues hours forever and one unclosed record
    from last month reports 300h in a 22-working-day month.

    This cannot move anyone's pay: payslips price payable *days*
    (`payroll/service`), not hours, and `late_penalties_in_period` only reads
    `check_in`. It changes what the timesheet and the dashboard report.

    Falls back to 0 for a record with no check_in: nobody arrived, so there is
    nothing to count, and `lateness_for` already treats that as not-late.
    """
    if record.is_complete:
        return record.worked_minutes
    if not record.is_open:
        return 0
    shift = shift or shift_for(record.company)
    return min(record.elapsed_minutes, shift.worked_minutes_per_day)


def net_minutes_for(record, shift):
    """Worked minutes for one day, less the unpaid scheduled break.

    A 10:00-18:30 punch pair spans 8.5 hours but is 7.5 hours of work once the 60
    minute break comes off, and it is the 7.5 that office hours are measured
    against. `record.worked_minutes` stays the raw span -- that is what the
    punches say -- and this is the number the reports show.

    The break is only deducted from a day long enough to contain it. Someone
    who leaves at 11:00 has not sat out a 60 minute break, and taking one off
    anyway would under-report a short day that is already short.

    Note how `effective_span_for`'s cap lands *below* this threshold on
    purpose: `worked_minutes_per_day` is already net of the break, so a capped
    unclosed day passes through here un-deducted and reports exactly the day.
    Do not "simplify" the comparison to `<=`.
    """
    span = effective_span_for(record, shift)
    if span < shift.worked_minutes_per_day + shift.break_minutes:
        return span
    return max(0, span - shift.break_minutes)


def late_label_for(record, shift):
    """Short flag for the calendar grid, or None when the day was fine.

    Deliberately terse: the grid is dense, and the reason for any charge lives
    on the payslip, not squeezed into a 30px cell.
    """
    minutes = lateness_for(record, shift)
    band = shift.band_for_late_minutes(minutes)
    if band == "on_time":
        return None
    if band == "half_day":
        return f"late {minutes}m · half day"
    return f"late {minutes}m"


EARLY_LINES = (
    "Early bird! {n} min ahead of the shift.",
    "Chai can wait, you're {n} min early.",
    "{n} min early. The office isn't even warm yet.",
    "First one in gets the good chair. {n} min early.",
    "Look at you, {n} min ahead of the bell.",
    "{n} min early. Someone's feeling productive.",
    "Beat the clock by {n} min. Nice start.",
    "Up before the rush, {n} min early.",
)


def early_line(minutes, day):
    """A friendly line for an early arrival; fixed per day so a refresh does not reshuffle it."""
    return EARLY_LINES[day.toordinal() % len(EARLY_LINES)].format(n=minutes)


def is_late_exempt(company_id, user_id):
    """Whether this person is never marked late (`Membership.late_exempt`).

    Checked inside `lateness_for`, so the punch panel, the late label, the penalty and the
    payslip all agree without each one knowing about it.
    """
    from apps.accounts.models import Membership

    if company_id is None or user_id is None:
        return False
    return Membership.objects.filter(
        company_id=company_id, user_id=user_id, late_exempt=True
    ).exists()


def lateness_for(record, shift=None):
    """Minutes late for one attendance row, or 0 when on time.

    Only `check_in` matters. A missing punch is not lateness -- someone who
    never clocked in has no arrival time to be late with, and guessing one
    would silently cost them money.

    Someone marked `late_exempt` is never late.

    A weekly off day (Saturday and Sunday unless the company changed them) has
    no start time, so working one is never late. This is where that rule lives:
    `late_penalty_for`, `late_label_for`, the payslip and the punch panel all
    derive from it, so none of them can charge for an off day.
    """
    if record.check_in is None:
        return 0
    if is_late_exempt(getattr(record, "company_id", None), getattr(record, "user_id", None)):
        return 0
    shift = shift or shift_for(record.company)
    if shift.is_weekly_off(record.date):
        return 0
    scheduled = timezone.localtime(record.check_in).time()
    late = (
        scheduled.hour * 60 + scheduled.minute
        - (shift.start_time.hour * 60 + shift.start_time.minute)
    )
    # A company holiday is a paid day off, like a weekly off. Asked last, so only a late record costs a query.
    if late <= 0 or holiday_on(getattr(record, "company", None), record.date):
        return 0
    return late


def late_penalty_for(record, shift=None):
    """The money consequence of one late arrival.

    Returns `None` on time or with no punch, otherwise a dict carrying the
    band, the amount and enough detail for a payslip to explain itself. Kept as
    a plain dict (not a model) so it is recomputed from attendance every time
    rather than stored -- an admin editing a punch must never have to remember
    to also fix a penalty row.
    """
    shift = shift or shift_for(record.company)
    late_minutes = lateness_for(record, shift)
    band = shift.band_for_late_minutes(late_minutes)
    if band == "on_time":
        return None
    amount = {
        "minor": shift.minor_penalty,
        "major": shift.major_penalty,
        "half_day": Decimal("0"),  # costs a half day of pay, priced in payroll
    }[band]
    # Plain words for the "why this charge" line on a payslip, from the same
    # thresholds `band_for_late_minutes` used, so the two cannot disagree.
    if band == "minor":
        rule = f"{shift.grace_minutes} to {shift.minor_band_end_minutes} min late is a flat {shift.penalty_currency} {amount:.0f} charge"
    elif band == "major":
        rule = f"{shift.minor_band_end_minutes} to {shift.major_band_end_minutes} min late is a flat {shift.penalty_currency} {amount:.0f} charge"
    else:
        rule = f"More than {shift.major_band_end_minutes} min late costs half a day's pay"
    checked_in = timezone.localtime(record.check_in)
    return {
        "date": record.date.isoformat(),
        "day_label": f"{record.date:%a} {record.date.day} {record.date:%b}",
        "check_in": t12(checked_in),
        "shift_start": t12(shift.start_time),
        "rule": rule,
        "late_minutes": late_minutes,
        "band": band,
        "amount": str(amount),
        "currency": shift.penalty_currency,
        "reason": _penalty_reason(record, late_minutes, band, shift),
    }


def _penalty_reason(record, late_minutes, band, shift):
    # Date *and* time: a payslip line has to stand on its own as the record of
    # why someone was charged, months later.
    checked_in = timezone.localtime(record.check_in)
    when = f"{checked_in:%Y-%m-%d} {t12(checked_in)}"
    if band == "half_day":
        return (
            f"Checked in at {when}, more than "
            f"{shift.major_band_end_minutes} min after the {t12(shift.start_time)} "
            f"shift start — half day."
        )
    return (
        f"Checked in at {when}, {late_minutes} min after the "
        f"{t12(shift.start_time)} shift start."
    )


def late_penalties_in_period(company, user, start_date, end_date):
    """Every late penalty for one person in a date range, cheapest query first.

    Only completed, dated records with a punch are considered, so a forgotten
    check-out cannot invent a penalty.
    """
    shift = shift_for(company)
    records = AttendanceRecord.objects.filter(
        company=company,
        user=user,
        check_in__isnull=False,
        date__gte=start_date,
        date__lte=end_date,
    ).order_by("date")
    return [p for p in (late_penalty_for(r, shift) for r in records) if p]


YEARS = range(2000, 9001)  # the ends of the calendar overflow date and timezone maths


def parse_day(raw):
    """A YYYY-MM-DD from an address or body, or None."""
    try:
        day = date.fromisoformat((raw or "").strip())
    except ValueError:
        return None
    return day if day.year in YEARS else None


def parse_local_dt(raw):
    """A datetime-local input value as an aware datetime, or None when empty or bad."""
    raw = (raw or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
        try:
            moment = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        return timezone.make_aware(moment, timezone.get_current_timezone()) if moment.year in YEARS else None
    return None


def punch_problem(day, check_in, check_out):
    """Why a punch cannot be saved for `day`, or None when it is fine.

    A punch has to belong to its own day (a night shift may close the next
    morning) and cannot be in the future, otherwise a typo moves hours into a
    different day or invents time that has not happened yet. Shared by the admin
    edit form and by attendance corrections, so the two cannot disagree.
    """
    now = timezone.now()
    for label, value in (("Check-in", check_in), ("Check-out", check_out)):
        if value is None:
            continue
        if value > now + timedelta(minutes=5):
            return f"{label} cannot be in the future."
        offset = (timezone.localtime(value).date() - day).days
        limit = (0, 1) if label == "Check-out" else (0, 0)
        if not limit[0] <= offset <= limit[1]:
            return f"{label} has to fall on {day:%b %d}" + (
                " or the morning after." if label == "Check-out" else "."
            )
    return None


def get_team_week(company, monday, shift=None):
    """One row per member with seven day cells for the week starting `monday`.

    Everything a cell shows (times, lateness, band) is derived from the punch with
    the same `lateness_for` and `band_for_late_minutes` the payslip uses.
    """
    shift = shift or shift_for(company)
    today = timezone.localdate()
    sunday = monday + timedelta(days=6)
    members = _company_members(company)
    records = {
        (r.user_id, r.date): r
        for r in AttendanceRecord.objects.filter(company=company, date__gte=monday, date__lte=sunday)
    }
    on_leave = approved_leave_map(company, monday, sunday)
    holidays = holiday_names(company, monday, sunday)
    roles = _roles(company)
    rows = []
    for member in members:
        days, minutes_total, late_days, leave_days = [], 0, 0, 0
        for offset in range(7):
            day = monday + timedelta(days=offset)
            record = records.get((member.pk, day))
            cell = {"date": day, "is_today": day == today, "record": record, "late_minutes": 0, "band": None}
            minutes = net_minutes_for(record, shift) if record and record.check_in else 0
            if day in on_leave.get(member.pk, ()):
                cell["state"] = "leave"
                leave_days += 1
            elif record and record.check_in:
                late = lateness_for(record, shift)
                band = shift.band_for_late_minutes(late)
                cell["late_minutes"] = late
                cell["band"] = None if band == "on_time" else band
                cell["state"] = "open" if (record.is_stale or record.is_open) else "worked"
                if cell["band"]:
                    late_days += 1
                minutes_total += minutes
            elif day > today:
                cell["state"] = "future"
            elif day in holidays:
                cell["state"] = "holiday"
                cell["holiday"] = holidays[day]
            elif shift.is_weekly_off(day):
                cell["state"] = "weekend"
            else:
                cell["state"] = "none"
            cell["minutes"] = minutes
            days.append(cell)
        rows.append({
            "user": member,
            "role": roles.get(member.pk, ""),
            "days": days,
            "total_minutes": minutes_total,
            "late_days": late_days,
            "leave_days": leave_days,
        })
    return rows


# ── Page figures and every change with its side effects. Shared by the HTML pages and the web API. ──

# One symbol map, shared by the punch panel's late-rules and the punch
# notification's fee line, so the two cannot disagree about the currency.
CURRENCY_SYMBOLS = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}


def annotate_effective(record, shift):
    """Attach the capped hours a day counts for, for a template.

    `effective_formatted` is not a model property on purpose: the cap needs the
    company's `WorkShift`, and looking that up per record would be a query per
    row in a list. It is attached to the instance so the partials can keep
    iterating plain records.
    """
    record.effective_minutes = net_minutes_for(record, shift)
    record.effective_formatted = format_minutes(record.effective_minutes)
    return record


def punch_notification_body(record, action, company):
    """The line under a punch notification's title.

    Everything here is derived from the same calls the punch panel and the
    payslip use (`late_penalty_for`, work hours, `unclosed_days`), so a
    notification can never quote a different number from either of them.
    """
    shift = shift_for(company)
    off = shift.is_weekly_off(record.date)
    if action == "checked_in":
        if off:
            return "Weekly off: no shift start, lateness or late fee today."
        penalty = late_penalty_for(record, shift)
        if penalty:
            if penalty["band"] == "half_day":
                return (
                    f"{penalty['late_minutes']} min late — counts as a half day "
                    f"on this cycle's payslip."
                )
            symbol = CURRENCY_SYMBOLS.get(
                shift.penalty_currency, shift.penalty_currency + " "
            )
            return f"{penalty['late_minutes']} min late — {symbol}{penalty['amount']} late fee."
        return f"On time for the {t12(shift.start_time)} shift."

    # Check-out: the day's tally, and a nudge when earlier days are still open.
    # Net of the break, the same figure the home chart and the history show.
    net = net_minutes_for(record, shift)
    body = f"{format_minutes(net)} worked today"
    target = shift.worked_minutes_per_day
    delta = net - target
    # No target on a weekly off, so no day to be short of.
    if delta and not off:
        body += (
            f" · {format_minutes(abs(delta))} "
            f"{'over' if delta > 0 else 'short of'} a full {format_minutes(target)} day"
        )
    open_days = unclosed_days(company, record.user)
    if open_days:
        plural = "" if len(open_days) == 1 else "s"
        body += f" · {len(open_days)} earlier day{plural} still unclosed"
    return body


def month_summary(records, shift, first, last, today, holidays=None, on_leave=None):
    """Numbers and a day-by-day strip for the month being viewed.

    Hours come from `effective_minutes` (set by `annotate_effective`), so an
    unclosed day counts the same capped amount here as on the timesheet.
    `on_leave` is the owner's approved-leave dates from `approved_leave_map`;
    without them an approved leave day fell through to "no punch", disagreeing
    with the week strip and the timesheet month grid.
    """
    scheduled = max(1, shift.worked_minutes_per_day)
    by_day = {r.date: r for r in records}
    total = 0
    present = 0
    for r in records:
        mins = getattr(r, "effective_minutes", 0)
        r.day_pct = min(100, round(100 * mins / scheduled))
        if r.check_in:
            present += 1
            total += mins

    holidays = holidays or {}
    on_leave = on_leave or set()
    cells = []
    day = first
    while day <= last:
        rec = by_day.get(day)
        # Leave wins over "no punch" (and over a weekend), matching the week
        # strip's order: a day the company has already paid for is not a day
        # the employee failed to clock in for.
        if day in on_leave:
            state, note, pct = "leave", "on approved leave", 0
        elif rec is not None and rec.check_in:
            mins = getattr(rec, "effective_minutes", 0)
            if rec.is_stale:
                state, note = "stale", "no check-out"
            elif rec.is_open and day == today:
                state, note = "open", "on the clock"
            elif mins >= 0.9 * scheduled:
                state, note = "full", format_minutes(mins)
            else:
                state, note = "part", format_minutes(mins)
            pct = min(100, round(100 * mins / scheduled))
        elif day > today:
            state, note, pct = "future", "", 0
        elif day in holidays:
            state, note, pct = "rest", f"holiday: {holidays[day]}", 0
        elif shift.is_weekly_off(day):
            state, note, pct = "rest", "weekly off", 0
        else:
            state, note, pct = "none", "no punch", 0
        cells.append({
            "day": day.day, "state": state, "pct": pct, "is_today": day == today,
            "title": f"{day:%a, %b} {day.day}" + (f": {note}" if note else ""),
        })
        day += timedelta(days=1)

    return {
        "month_total_formatted": format_minutes(total),
        "month_average_formatted": format_minutes(total // present) if present else "–",
        "month_present_days": present,
        "month_cells": cells,
        "month_counts": {
            state: sum(1 for c in cells if c["state"] == state)
            for state in ("full", "part", "open", "stale", "leave", "none")
        },
        "month_leading_blanks": first.weekday(),
    }


def week_strip(company, owner, shift):
    """Monday to Sunday for the current week: hours worked per day, for the bars
    under the punch panel."""
    today = timezone.localdate()
    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    records = {
        r.date: r
        for r in AttendanceRecord.objects.filter(
            company=company, user=owner, date__gte=monday, date__lte=sunday
        )
    }
    on_leave = approved_leave_map(company, monday, sunday).get(owner.pk, set())
    holidays = holiday_names(company, monday, sunday)
    target = max(1, shift.worked_minutes_per_day)
    days = []
    for offset in range(7):
        day = monday + timedelta(days=offset)
        record = records.get(day)
        minutes = net_minutes_for(record, shift) if record and record.check_in else 0
        if day in on_leave:
            state = "leave"
        elif minutes:
            state = "worked"
        elif day > today:
            state = "future"
        elif shift.is_weekly_off(day) or day in holidays:
            state = "weekend"
        else:
            state = "none"
        days.append({
            "label": f"{day:%a}",
            "date": day,
            "minutes": minutes,
            "formatted": format_minutes(minutes),
            # Compact for the small label under each bar: "8h 49", or a dash.
            "short": f"{minutes // 60}h {minutes % 60:02d}" if minutes else "–",
            "pct": min(100, round(minutes / target * 100)),
            "is_today": day == today,
            "state": state,
        })
    return {
        "days": days,
        "total_formatted": format_minutes(sum(d["minutes"] for d in days)),
    }


def day_end_for(record, shift):
    """When a day that started at this check-in becomes a full one, or None."""
    if not (record and record.check_in):
        return None
    return record.check_in + timedelta(minutes=shift.worked_minutes_per_day + shift.break_minutes)


def _name(user):
    return user.get_full_name() or user.username


def record_punch(company, user, notes=""):
    """The person's own check-in or check-out: (record, action, message). Logs it and sends the receipt."""
    today = timezone.localdate()
    holiday = holiday_on(company, today)
    if holiday:
        # A holiday is a paid day off. A day opened before the holiday was added can still be closed.
        record = get_today_record(company, user)
        if not (record and record.check_in):
            return None, "holiday", f"Today is a holiday: {holiday}. It is a paid day off, so there is no check-in."
    record, action = punch(company=company, user=user, notes=(notes or "")[:255])
    shift = shift_for(company)

    if action == "checked_in":
        log_activity(
            company, "attendance_checked_in", f"{_name(user)} checked in",
            description=timezone.localtime(record.check_in).strftime("%I:%M %p") if record.check_in else "",
            actor=user, target_content_type="attendance_record", target_object_id=record.pk,
            metadata={"date": record.date.isoformat()},
        )
        local_in = timezone.localtime(record.check_in)
        message = f"Checked in at {local_in.strftime('%I:%M %p')}."
        early = shift.start_time.hour * 60 + shift.start_time.minute - (local_in.hour * 60 + local_in.minute)
        if early > 0 and not shift.is_weekly_off(record.date):
            message += " " + early_line(early, record.date)
    elif action == "checked_out":
        worked = format_minutes(net_minutes_for(record, shift))
        log_activity(
            company, "attendance_checked_out", f"{_name(user)} checked out", description=f"{worked} worked",
            actor=user, target_content_type="attendance_record", target_object_id=record.pk,
            metadata={"date": record.date.isoformat(), "worked_minutes": record.worked_minutes},
        )
        message = f"Checked out. {worked} logged today."
    elif action == "too_soon":
        message = "You just checked in. Give it a minute before checking out."
    else:
        message = "You have already checked in and out for today."

    if action in ("checked_in", "checked_out"):
        # The actor is deliberately None: notify() skips the person who caused
        # an event, but a punch is exactly what they want a receipt for.
        notifications.notify(
            user=user, company=company, kind=Notification.Kind.SYSTEM, title=message,
            body=punch_notification_body(record, action, company), url="/attendance/",
        )
    return record, action, message


def read_punches(raw_in, raw_out):
    """(check_in, check_out, problem). Blank means none; unreadable text is refused, never read as blank."""
    values = []
    for label, raw in (("Check-in", raw_in), ("Check-out", raw_out)):
        value = parse_local_dt(raw)
        if value is None and (raw or "").strip():
            return None, None, f"{label} is not a date and time."
        values.append(value)
    return values[0], values[1], None


def edit_problem(day, check_in, check_out):
    if check_in and check_out and check_out < check_in:
        return "Check-out cannot be before check-in."
    return punch_problem(day, check_in, check_out)


def add_problem(day, check_in, check_out, reason):
    if not check_in:
        return "Enter a check-in time."
    if not reason:
        return "Say why you are adding this day."
    return edit_problem(day, check_in, check_out)


def save_edit(record, actor, check_in, check_out, notes):
    """An owner or admin sets a day's times. Both blank clears the punch. Check `edit_problem` first."""
    record.check_in = check_in
    record.check_out = check_out
    record.notes = (notes or "")[:255]
    record.is_edited = True
    record.save()
    log_activity(
        record.company, "attendance_edited",
        f"Attendance for {_name(record.user)} on {record.date.strftime('%b %d, %Y')} edited",
        description=f"{format_minutes(net_minutes_for(record, shift_for(record.company)))}",
        actor=actor, target_content_type="attendance_record", target_object_id=record.pk,
        metadata={
            "date": record.date.isoformat(),
            "check_in": record.check_in.isoformat() if record.check_in else None,
            "check_out": record.check_out.isoformat() if record.check_out else None,
        },
    )


def add_day(company, actor, user, day, check_in, check_out, reason):
    """Fill in a day nobody punched: (record, created). Check `add_problem` first."""
    record, created = AttendanceRecord.objects.get_or_create(
        company=company, user=user, date=day,
        defaults={"check_in": check_in, "check_out": check_out, "notes": reason, "is_edited": True},
    )
    if not created:
        return record, False
    log_activity(
        company, "attendance_edited", f"Attendance for {_name(user)} on {day:%b %d, %Y} added",
        description=reason, actor=actor, target_content_type="attendance_record", target_object_id=record.pk,
        metadata={"date": day.isoformat(), "added": True},
    )
    if user.pk != actor.pk:
        notifications.notify(
            user=user, company=company, kind=Notification.Kind.CORRECTION_DECISION,
            title=f"Your attendance for {day:%b %d} was added",
            body=reason[:140], url=f"/attendance/?month={day:%Y-%m}", actor=actor,
        )
    return record, True


def save_weekly_off(company, actor, days):
    """`set_weekly_off` plus the log line. Returns (days, label); raises ValueError."""
    chosen = set_weekly_off(company, days)
    label = weekly_off_label(chosen)
    log_activity(company, "weekly_off_changed", f"Weekly off days set to {label}", actor=actor,
                 target_content_type="work_shift", metadata={"days": chosen})
    return chosen, label


def team_day(company, day, shift):
    """Every member's state on one day: {rows, is_off_day, holiday}."""
    team = get_team_today(company, day)
    # On a weekly off nobody is absent, so no one is counted as not in.
    holiday = holiday_names(company, day, day).get(day)
    is_off_day = shift.is_weekly_off(day) or bool(holiday)
    target = max(1, shift.worked_minutes_per_day)
    for row in team:
        record = row["record"]
        if row["on_leave"]:
            row["state"] = "leave"
        elif record and record.is_stale:
            row["state"] = "stale"
        elif record and record.is_open_today:
            row["state"] = "clock"
        elif record and record.is_complete:
            row["state"] = "done"
        elif holiday:
            row["state"] = "holiday"
        elif is_off_day:
            row["state"] = "off"
        else:
            row["state"] = "absent"
        minutes = net_minutes_for(record, shift) if record and record.check_in else 0
        row["net_formatted"] = format_minutes(minutes) if minutes else ""
        row["progress"] = min(100, round(minutes / target * 100)) if minutes else 0
        late = lateness_for(record, shift) if record and record.check_in and not is_off_day else 0
        row["late_minutes"] = late
        row["late_band"] = shift.band_for_late_minutes(late) if late else "on_time"
    return {"rows": team, "is_off_day": is_off_day, "holiday": holiday}


def timesheet_csv(rows, year, month):
    """`rows` from `get_monthly_rows`."""
    from apps.core.csvx import csv_response

    return csv_response(
        f"attendance-{year}-{month:02d}.csv", ["Employee", "Present days", "Absent days", "Leave days", "Late days", "Open days", "Total", "Average per day"],
        [[_name(r["user"]), r["present_days"], r["absent_days"], r["leave_day_count"], r["late_days"], r["open_days"], r["total_formatted"], r["avg_per_day_formatted"]] for r in rows],
    )
