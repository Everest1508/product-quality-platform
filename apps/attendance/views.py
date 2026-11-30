from datetime import datetime, timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.http import Http404, HttpResponseForbidden
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dates import WEEKDAYS, WEEKDAYS_ABBR
from django.views import View

from apps.attendance import corrections, service
from apps.attendance.models import AttendanceCorrection, AttendanceRecord, format_minutes
from apps.core.mixins import CompanyAdminRequiredMixin, CompanyMemberRequiredMixin
from apps.core.ids import row_id
from apps.core.redirects import safe_next
from apps.core.timefmt import t12

User = get_user_model()

PRIVILEGED_ROLES = ("owner", "admin")

def _is_privileged(request):
    return request.company_role in PRIVILEGED_ROLES


def _target_user(request, queryset_user=None):
    """Resolve the employee a view should act on.

    Non-privileged users are always pinned to themselves, so a user_id param can
    never surface another employee's attendance. Self-service views that should
    reject such a request outright call _requested_other_user() first.
    """
    if queryset_user is not None:
        return queryset_user

    if _is_privileged(request):
        target_id = request.GET.get("user_id") or request.POST.get("user_id")
        if target_id:
            return get_object_or_404(User, pk=row_id(target_id), memberships__company=request.company)
    return request.user


def _requested_other_user(request):
    """True when a non-admin explicitly asked for someone else's record.

    Rejected rather than silently ignored, so a hand-edited URL fails loudly
    instead of quietly returning the wrong person's data.
    """
    target_id = request.GET.get("user_id") or request.POST.get("user_id")
    if not target_id or _is_privileged(request):
        return False
    return str(target_id) != str(request.user.pk)


def _punch_context(request, record, message="", person=None):
    """Everything the punch panel renders, derived once.

    The panel is rendered from two places -- `MyAttendanceView` on a page load
    and `AttendancePunchView` on an htmx punch -- and if they each derived the
    state separately they would eventually disagree about whether somebody is on
    the clock.

    Lateness is shown here because the alternative is finding out you were 45
    minutes late on your payslip weeks later. It comes from `late_penalty_for`,
    the same call the payslip uses, so the panel and the payslip cannot quote
    different numbers.
    """
    shift = service.shift_for(request.company)
    # `person` is passed in rather than inferred from `record`, because the two
    # are not interchangeable: an admin reading a colleague's page gets
    # `person=that colleague` together with `record=None` on any day the
    # colleague has not punched yet. Inferring from the record then reported the
    # *admin's* forgotten days on somebody else's page -- a warning about the
    # wrong person, which is worse than no warning at all.
    owner = person or (record.user if record is not None else request.user)
    penalty = service.late_penalty_for(record, shift) if record else None
    now = timezone.localtime()

    # "Starts in 42m" is what makes the check-in button's meaning obvious
    # before it is pressed, which matters because arriving late is priced.
    starts_in = (
        shift.start_time.hour * 60 + shift.start_time.minute
        - (now.hour * 60 + now.minute)
    )

    # Numbers the live counter needs, as plain integers. The old template pasted
    # an unquoted ISO string into Alpine's x-data, which is a syntax error, so
    # the counter never ticked.
    today = timezone.localdate()
    # A weekly off has no shift to start, finish or fall short of. The panel
    # hides all of that; lateness is already 0 because `lateness_for` knows.
    is_off = shift.is_weekly_off(today)
    shift_start = timezone.make_aware(datetime.combine(today, shift.start_time))
    shift_end = timezone.make_aware(datetime.combine(today, shift.end_time))
    span_minutes = max(1, int((shift_end - shift_start).total_seconds() // 60))
    since_ms = int(record.check_in.timestamp() * 1000) if record and record.check_in else None
    out_ms = int(record.check_out.timestamp() * 1000) if record and record.check_out else None
    # Net of the unpaid break, the same number the week bars and timesheet use.
    worked = service.net_minutes_for(record, shift) if record and record.is_complete else 0
    target = shift.worked_minutes_per_day

    # A full day is `worked_minutes_per_day` of work plus the unpaid break, which is
    # exactly the span `service.net_minutes_for` needs before it counts a day as
    # complete. The countdown runs to that moment, measured from the actual check-in.
    day_end = service.day_end_for(record, shift)
    remaining = max(0, int((day_end - timezone.now()).total_seconds())) if day_end else 0

    return {
        "since_ms": since_ms,
        "end_ms": int(shift_end.timestamp() * 1000),
        "span_minutes": span_minutes,
        "day_end_ms": int(day_end.timestamp() * 1000) if day_end else None,
        "day_end_label": f"{timezone.localtime(day_end):%I:%M %p}".lstrip("0") if day_end else "",
        "remaining_formatted": f"{remaining // 3600}h {remaining % 3600 // 60:02d}m {remaining % 60:02d}s",
        "shift_end_label": f"{shift.end_time:%I:%M %p}".lstrip("0"),
        "target_minutes": target,
        "worked_net_formatted": format_minutes(worked),
        "target_formatted": format_minutes(target),
        "is_weekly_off": is_off,
        "worked_delta": worked - target if worked and not is_off else 0,
        "worked_delta_formatted": format_minutes(abs(worked - target)) if worked and not is_off else "",
        "now_label": f"{now:%I:%M %p}".lstrip("0"),
        "week": service.week_strip(request.company, owner, shift),
        "today_record": record,
        "shift": shift,
        "is_open": bool(record and record.is_open),
        "can_punch": not record
        or record.check_in is None
        or record.check_out is None,
        "late_minutes": service.lateness_for(record, shift) if record else 0,
        "late_band": penalty["band"] if penalty else None,
        "shift_label": f"{t12(shift.start_time)}–{t12(shift.end_time)}",
        # What checking in *now* would cost, ticked in the browser from these numbers.
        # They are the same bands `late_penalty_for` applies, never a second copy of the rule.
        "late_rules": {
            "startMs": int(shift_start.timestamp() * 1000),
            "grace": shift.grace_minutes,
            "minorEnd": shift.minor_band_end_minutes,
            "majorEnd": shift.major_band_end_minutes,
            "minorAmt": f"{shift.minor_penalty:,.0f}",
            "majorAmt": f"{shift.major_penalty:,.0f}",
            "symbol": service.CURRENCY_SYMBOLS.get(shift.penalty_currency, shift.penalty_currency + " "),
            "onTimeBy": f"{(shift_start + timedelta(minutes=shift.grace_minutes)):%I:%M %p}".lstrip("0"),
        },
        "starts_in_minutes": starts_in if starts_in > 0 and not is_off else None,
        # Every month, not the one on screen: an unclosed day from last month
        # still needs correcting and still stands between the employee and a
        # full day's pay.
        "missing_checkouts": list(service.unclosed_days(request.company, owner)),
        "message": message,
        # Set when the panel belongs to somebody else: the button would punch the
        # viewer, so the state row is suppressed and only the warning remains.
        "punch_readonly": False,
    }


class MyAttendanceView(CompanyMemberRequiredMixin, View):
    """Self-service: punch the clock and review your own days."""

    def get(self, request):
        if _requested_other_user(request):
            return HttpResponseForbidden("You can only view your own attendance.")

        today = timezone.localdate()
        year, month = service.parse_month(request.GET.get("month"))
        user = _target_user(request)

        today_record = service.get_today_record(request.company, user)

        # Scope the table to the selected month, otherwise the arrows move the
        # header label without moving the data.
        first, last = service.month_bounds(year, month)
        month_records = list(
            AttendanceRecord.objects.filter(
                company=request.company, user=user, date__gte=first, date__lte=last
            ).order_by("-date")
        )

        shift = service.shift_for(request.company)
        for record in month_records:
            service.annotate_effective(record, shift)
        # The "Today" stat reads `effective_formatted`, which was never set on
        # today's record, so it showed nothing while someone was on the clock.
        if today_record is not None:
            service.annotate_effective(today_record, shift)

        prev_year, prev_month = service.month_shift(year, month, -1)
        next_year, next_month = service.month_shift(year, month, 1)

        month_summary = service.month_summary(
            month_records, shift, first, last, today,
            holidays=service.holiday_names(request.company, first, last),
            on_leave=service.approved_leave_map(request.company, first, last).get(user.pk, set()),
        )

        focus_user = user if user.pk != request.user.pk else None

        panel = _punch_context(request, today_record, person=user)
        panel["punch_readonly"] = focus_user is not None
        my_corrections = (
            AttendanceCorrection.objects.filter(company=request.company, user=request.user)[:5]
            if focus_user is None else []
        )

        return render(request, "attendance/my_attendance.html", {
            "today": today,
            "today_record": today_record,
            "is_open": bool(today_record and today_record.is_open),
            "can_punch": not today_record
            or today_record.check_in is None
            or today_record.check_out is None,
            "records": month_records,
            "shift": shift,
            # Days in the month being viewed that were never closed out. The
            # stat strip is otherwise about today only, so this is the one place
            # an employee's own page admits a forgotten punch exists.
            "unclosed_days": sum(1 for r in month_records if r.is_stale),
            # The punch panel is hidden when an admin is reading a colleague's
            # record, but the correction form is what they came for -- so the
            # inline Edit is gated on privilege, not on who the record belongs to.
            "can_edit": _is_privileged(request),
            "next": request.get_full_path(),
            "focus_user": focus_user,
            "month_label": service.month_label(year, month),
            **month_summary,
            "prev_month": f"{prev_year:04d}-{prev_month:02d}",
            "next_month": f"{next_year:04d}-{next_month:02d}",
            "current_month": f"{year:04d}-{month:02d}",
            "today_month": timezone.localdate().strftime("%Y-%m"),
            "my_corrections": my_corrections,
            **panel,
        })


class AttendancePunchView(CompanyMemberRequiredMixin, View):
    """POST to toggle check-in / check-out for the signed-in employee."""

    def post(self, request):
        record, action, message = service.record_punch(request.company, request.user, request.POST.get("notes", ""))

        (messages.success if action in ("checked_in", "checked_out") else messages.info)(request, message)

        if request.headers.get("HX-Request") == "true":
            return render(
                request,
                "attendance/partials/_punch_button.html",
                _punch_context(
                    request,
                    service.get_today_record(request.company, request.user),
                    message=message,
                ),
            )

        # The Home card posts here too and asks to come back to Home.
        return redirect(safe_next(request.POST.get("next")) or "attendance:my_attendance")


def _last_week(company, user_ids, shift):
    """For each user, the last seven days as small state dots (worked, leave,
    none, weekend) and the minutes worked, from one query."""
    today = timezone.localdate()
    first = today - timedelta(days=6)
    records = {}
    for r in AttendanceRecord.objects.filter(
        company=company, user_id__in=user_ids, date__gte=first, date__lte=today
    ):
        records[(r.user_id, r.date)] = r
    on_leave = service.approved_leave_map(company, first, today)
    out = {}
    for uid in user_ids:
        days = []
        for offset in range(7):
            day = first + timedelta(days=offset)
            record = records.get((uid, day))
            minutes = service.net_minutes_for(record, shift) if record and record.check_in else 0
            if day in on_leave.get(uid, ()):
                state = "leave"
            elif record and record.check_in and record.is_stale:
                state = "open"
            elif minutes:
                state = "worked"
            elif shift.is_weekly_off(day):
                state = "weekend"
            else:
                state = "none"
            days.append({"date": day, "state": state, "formatted": format_minutes(minutes)})
        out[uid] = days
    return out


def _picked_day(request, today, key="date"):
    """The day asked for in ?date=, never later than today (nothing to show yet)."""
    return min(service.parse_day(request.GET.get(key)) or today, today)


class TeamAttendanceView(CompanyAdminRequiredMixin, View):
    """Admin: the whole team for one day (today by default), or a week as a calendar.

    Both views take ?date= so old records are one click away, and both swap in
    place for an htmx request so moving between days does not reload the shell.
    """

    def get(self, request):
        today = timezone.localdate()
        shift = service.shift_for(request.company)
        if request.GET.get("view") == "week":
            context = self._week(request, today, shift)
        else:
            context = self._day(request, today, shift)
        context.update({
            "today": today,
            "shift": shift,
            "next": request.get_full_path(),
            "weekly_off": shift.off_weekdays,
            "weekly_off_label": service.weekly_off_label(shift.off_weekdays, short=True),
            "weekdays": [(n, str(WEEKDAYS_ABBR[n]), str(WEEKDAYS[n])) for n in WEEKDAYS],
        })
        if request.headers.get("HX-Request") == "true":
            return render(request, "attendance/partials/_team_main.html", context)
        return render(request, "attendance/team_attendance.html", context)

    def _day(self, request, today, shift):
        day = _picked_day(request, today)
        on_clock = service.get_who_is_in(request.company)
        found = service.team_day(request.company, day, shift)
        team, holiday, is_off_day = found["rows"], found["holiday"], found["is_off_day"]
        is_today = day == today
        for row in team:
            row["is_me"] = row["user"].pk == request.user.pk
        team.sort(key=lambda row: (not row["is_me"], row["user"].username.lower()))
        me = next((row for row in team if row["is_me"]), None) if is_today else None
        return {
            "mode": "day",
            "day": day,
            "is_today": is_today,
            "on_clock": on_clock,
            "on_clock_count": sum(1 for row in team if row["state"] == "clock"),
            "stale_count": sum(1 for r in on_clock if r["is_stale"]),
            "team": team,
            "me": me,
            "team_count": len(team),
            "present_count": sum(1 for row in team if row["record"] and row["record"].check_in),
            # Someone on approved leave is not absent, so they are counted
            # separately instead of dragging the absent total up.
            "leave_count": sum(1 for row in team if row["on_leave"]),
            "absent_count": sum(1 for row in team if row["state"] == "absent"),
            "stale_day_count": sum(1 for row in team if row["state"] == "stale"),
            "is_off_today": is_off_day,
            "holiday": holiday,
            "prev_date": (day - timedelta(days=1)).isoformat(),
            "next_date": (day + timedelta(days=1)).isoformat() if not is_today else "",
        }

    def _week(self, request, today, shift):
        anchor = _picked_day(request, today, key="week" if "week" in request.GET else "date")
        monday = anchor - timedelta(days=anchor.weekday())
        rows = service.get_team_week(request.company, monday, shift)
        for row in rows:
            row["is_me"] = row["user"].pk == request.user.pk
            row["total_formatted"] = format_minutes(row["total_minutes"]) if row["total_minutes"] else "–"
        rows.sort(key=lambda r: (not r["is_me"], r["user"].username.lower()))
        this_monday = today - timedelta(days=today.weekday())
        return {
            "mode": "week",
            "rows": rows,
            "days": [
                {"date": d, "off": shift.is_weekly_off(d)}
                for d in (monday + timedelta(days=i) for i in range(7))
            ],
            "monday": monday,
            "sunday": monday + timedelta(days=6),
            "prev_date": (monday - timedelta(days=7)).isoformat(),
            "next_date": (monday + timedelta(days=7)).isoformat() if monday < this_monday else "",
            "is_this_week": monday == this_monday,
        }


class WeeklyOffView(CompanyAdminRequiredMixin, View):
    """Owners and admins choose which weekdays are weekly offs (the dialog on the team page)."""

    def post(self, request):
        try:
            days, label = service.save_weekly_off(request.company, request.user, request.POST.getlist("off_days"))
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request,
                f"Weekly off days saved: {label}. Nobody is marked late, short or absent on them."
                if days
                else "Weekly off days cleared: every day of the week is a working day.",
            )
        back = request.POST.get("next", "")
        if back.startswith("/") and not back.startswith("//"):
            return redirect(back)
        return redirect("attendance:team_attendance")


class TimesheetView(CompanyAdminRequiredMixin, View):
    """Admin: per-month totals for every employee."""

    def get(self, request):
        year, month = service.parse_month(request.GET.get("month"))
        user = _target_user(request)
        rows = service.get_monthly_rows(request.company, year, month)

        prev_year, prev_month = service.month_shift(year, month, -1)
        next_year, next_month = service.month_shift(year, month, 1)

        if request.GET.get("export") == "csv":
            return service.timesheet_csv(rows, year, month)

        company_total = sum(r["total_minutes"] for r in rows)

        return render(request, "attendance/timesheet.html", {
            "rows": rows,
            "year": year,
            "month": month,
            "month_label": service.month_label(year, month),
            "current_month": f"{year:04d}-{month:02d}",
            "today_month": timezone.localdate().strftime("%Y-%m"),
            "prev_month": f"{prev_year:04d}-{prev_month:02d}",
            "next_month": f"{next_year:04d}-{next_month:02d}",
            "company_total_minutes": company_total,
            "company_total_formatted": service.format_minutes(company_total),
            "focus_user": user if user.pk != request.user.pk else None,
        })


class TimesheetDetailView(CompanyAdminRequiredMixin, View):
    """Admin: one employee's day-by-day grid for a month."""

    def get(self, request, user_id):
        year, month = service.parse_month(request.GET.get("month"))
        user = get_object_or_404(User, pk=user_id, memberships__company=request.company)
        grid = service.get_month_grid(request.company, year, month, user)

        prev_year, prev_month = service.month_shift(year, month, -1)
        next_year, next_month = service.month_shift(year, month, 1)

        context = {
            "target_user": user,
            "year": year,
            "month": month,
            "month_label": service.month_label(year, month),
            "current_month": f"{year:04d}-{month:02d}",
            "today_month": timezone.localdate().strftime("%Y-%m"),
            "prev_month": f"{prev_year:04d}-{prev_month:02d}",
            "next_month": f"{next_year:04d}-{next_month:02d}",
            **grid,
        }

        if request.headers.get("HX-Request") == "true":
            return render(request, "attendance/partials/_month_grid.html", context)

        return render(request, "attendance/timesheet_detail.html", context)


def _safe_next(raw):
    """A same-site path to return to after an edit, or None.

    Delegates to `apps.core.redirects.safe_next`, which owns the rule: `next` is
    an attacker-supplied string that becomes a redirect target, so it is
    validated rather than trusted. Kept as a local name because it is called
    from a dozen places in this module.
    """
    return safe_next(raw)


class AttendanceEditView(CompanyAdminRequiredMixin, View):
    """Admin: correct a record's timestamps (forgotten check-outs, bad entry).

    GET renders the form so the correction is reachable as a plain link from
    anywhere a day is displayed -- the calendar grid has no room for an inline
    form, but it has room for a link.
    """

    def get(self, request, pk):
        record = get_object_or_404(
            AttendanceRecord, pk=pk, company=request.company
        )
        shift = service.shift_for(request.company)
        # The page explains the cap in hours, so it needs the number the cap
        # produced -- otherwise the sentence explains a rule and quotes no
        # consequence, which is the part the admin is actually weighing.
        service.annotate_effective(record, shift)

        return render(request, "attendance/edit_record.html", {
            "record": record,
            "shift": shift,
            "next": _safe_next(request.GET.get("next")),
        })

    def post(self, request, pk):
        record = get_object_or_404(
            AttendanceRecord, pk=pk, company=request.company
        )

        parsed_in, parsed_out, problem = service.read_punches(
            request.POST.get("check_in"), request.POST.get("check_out"))
        if not problem and not parsed_in and record.check_in is None and request.POST:
            # A form submitted with both boxes empty would silently wipe a day
            # that never existed. Say so instead of storing an empty row.
            problem = "Enter at least a check-in time."
        problem = problem or service.edit_problem(record.date, parsed_in, parsed_out)
        if problem:
            messages.error(request, problem)
            return redirect(
                _safe_next(request.POST.get("next")) or "attendance:team_attendance"
            )

        service.save_edit(record, request.user, parsed_in, parsed_out, request.POST.get("notes", ""))

        if record.is_open:
            messages.warning(
                request,
                f"{record.user.get_full_name() or record.user.username} still has no "
                f"check-out for {record.date.strftime('%b %d')}.",
            )
        else:
            messages.success(
                request,
                f"Updated {record.user.get_full_name() or record.user.username}'s "
                f"{record.date.strftime('%b %d')} record.",
            )
        return redirect(
            _safe_next(request.POST.get("next")) or "attendance:team_attendance"
        )


class AttendanceAddView(CompanyAdminRequiredMixin, View):
    """Admin: fill in a day the person never punched (no record exists yet)."""

    def _target(self, request, user_id, day):
        user = get_object_or_404(User, pk=user_id, memberships__company=request.company)
        if day > timezone.localdate() or day.year not in service.YEARS:
            raise Http404
        return user

    def get(self, request, user_id, day):
        user = self._target(request, user_id, day)
        existing = AttendanceRecord.objects.filter(company=request.company, user=user, date=day).first()
        if existing:
            return redirect("attendance:attendance_edit", pk=existing.pk)
        return render(request, "attendance/add_record.html", {
            "target_user": user, "day": day, "shift": service.shift_for(request.company),
            "next": _safe_next(request.GET.get("next")),
        })

    def post(self, request, user_id, day):
        user = self._target(request, user_id, day)
        back = _safe_next(request.POST.get("next")) or reverse("attendance:timesheet_detail", args=[user.pk])
        parsed_in, parsed_out, problem = service.read_punches(
            request.POST.get("check_in"), request.POST.get("check_out"))
        reason = (request.POST.get("notes") or "").strip()[:255]
        problem = problem or service.add_problem(day, parsed_in, parsed_out, reason)
        if problem:
            messages.error(request, problem)
            return redirect(request.get_full_path())
        record, created = service.add_day(request.company, request.user, user, day, parsed_in, parsed_out, reason)
        if not created:
            messages.error(request, "That day already has a record.")
            return redirect("attendance:attendance_edit", pk=record.pk)
        who = user.get_full_name() or user.username
        messages.success(request, f"Added {who}'s {day:%b %d} attendance.")
        return redirect(back)


def _day_param(raw):
    return service.parse_day(raw) or timezone.localdate()


class CorrectionRequestView(CompanyMemberRequiredMixin, View):
    """An employee asks for new times on one day. Nothing changes until an owner
    or admin approves."""

    template_name = "attendance/correction_form.html"

    def _context(self, request, day, values=None):
        record = AttendanceRecord.objects.filter(company=request.company, user=request.user, date=day).first()
        today = timezone.localdate()
        return {
            "day": day,
            "record": record,
            "min_date": today - timedelta(days=corrections.MAX_AGE_DAYS),
            "max_date": today,
            "values": values or {},
            "max_age_days": corrections.MAX_AGE_DAYS,
            "recent": AttendanceCorrection.objects.filter(company=request.company, user=request.user)[:10],
        }

    def get(self, request):
        return render(request, self.template_name, self._context(request, _day_param(request.GET.get("date"))))

    def post(self, request):
        picked = service.parse_day(request.POST.get("date"))
        day = picked or timezone.localdate()
        values = {k: request.POST.get(k, "") for k in ("check_in", "check_out", "reason", "out_next_day")}
        try:
            if picked is None:
                raise corrections.CorrectionError("Pick a date.")
            check_in = corrections.build_datetime(day, values["check_in"])
            check_out = corrections.build_datetime(day, values["check_out"], next_day=bool(values["out_next_day"]))
            corrections.request_correction(request.user, request.company, day, check_in, check_out, values["reason"])
        except corrections.CorrectionError as exc:
            messages.error(request, str(exc))
            return render(request, self.template_name, self._context(request, day, values), status=400)
        sent = " · ".join(
            f"{label} {when:%-I:%M %p}"
            for label, when in (("In", check_in), ("Out", check_out))
            if when
        )
        messages.success(request, f"Request sent for {day:%b %d}: {sent}. You will be told when it is decided.")
        return redirect("attendance:my_attendance")


class CorrectionCancelView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        correction = get_object_or_404(AttendanceCorrection, pk=pk, company=request.company, user=request.user)
        try:
            corrections.cancel(correction.pk, request.user)
            messages.success(request, "Request cancelled.")
        except corrections.CorrectionError as exc:
            messages.error(request, str(exc))
        return redirect("attendance:my_attendance")


class CorrectionQueueView(CompanyAdminRequiredMixin, View):
    """Owners and admins: what is waiting, and what was decided lately."""

    def get(self, request):
        pending = list(
            AttendanceCorrection.objects.filter(company=request.company, status="pending").select_related("user")
        )
        for item in pending:
            item.can_decide = corrections.can_decide(request.user, item)
            item.is_mine = item.user_id == request.user.pk
        decided = (
            AttendanceCorrection.objects.filter(company=request.company)
            .exclude(status="pending")
            .select_related("user", "decided_by")[:30]
        )
        return render(request, "attendance/corrections.html", {"pending": pending, "decided": decided})


class CorrectionDecisionView(CompanyAdminRequiredMixin, View):
    def post(self, request, pk, action):
        if action not in ("approve", "reject"):
            return HttpResponseForbidden("Unknown action.")
        correction = get_object_or_404(AttendanceCorrection, pk=pk, company=request.company)
        try:
            done = corrections.decide(correction.pk, request.user, action == "approve", request.POST.get("note", ""))
            who = done.user.get_full_name() or done.user.username
            messages.success(request, f"{who}'s correction for {done.date:%b %d} {done.get_status_display().lower()}.")
        except corrections.CorrectionError as exc:
            messages.error(request, str(exc))
        return redirect(safe_next(request.POST.get("next")) or "attendance:corrections")
