"""Attendance: your own punches and corrections; owners and admins see and fix the whole team.

The punch, lateness, team states, corrections and every change are `apps.attendance.service` and
`.corrections`, shared with the HTML pages. Times are sent as ISO datetimes; send them back as
"YYYY-MM-DDTHH:MM" office time.
"""
from datetime import timedelta

from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.accounts.models import Membership
from apps.attendance import corrections, service
from apps.attendance.models import AttendanceCorrection, AttendanceRecord, format_minutes
from apps.core.ids import row_id
from apps.webapi.base import CompanyAdminAPIView, CompanyAPIView
from apps.webapi.errors import ApiError
from apps.webapi.tickets import (ERRORS, MAX_ID, WRITE_ERRORS, PersonSerializer, _invalid, _read)

CONFLICT = {409: ERRORS[404]}
ADMIN_ROLES = ("owner", "admin")


class AttendanceRecordSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    date = serializers.DateField()
    check_in = serializers.DateTimeField(allow_null=True)
    check_out = serializers.DateTimeField(allow_null=True)
    notes = serializers.CharField(allow_blank=True)
    is_edited = serializers.BooleanField()
    is_open = serializers.BooleanField()
    is_stale = serializers.BooleanField(help_text="A forgotten check-out from an earlier day.")
    worked_minutes = serializers.SerializerMethodField(help_text="Net of the break; capped for an open day.")
    late_minutes = serializers.SerializerMethodField()
    late_band = serializers.SerializerMethodField(help_text="on_time, minor, major or half_day.")

    def get_worked_minutes(self, record) -> int:
        return service.net_minutes_for(record, self.context["shift"])

    def get_late_minutes(self, record) -> int:
        return service.lateness_for(record, self.context["shift"])

    def get_late_band(self, record) -> str:
        return self.context["shift"].band_for_late_minutes(self.get_late_minutes(record))


class ShiftSerializer(serializers.Serializer):
    start_time = serializers.TimeField()
    end_time = serializers.TimeField()
    break_minutes = serializers.IntegerField()
    worked_minutes_per_day = serializers.IntegerField()
    grace_minutes = serializers.IntegerField()
    minor_band_end_minutes = serializers.IntegerField()
    major_band_end_minutes = serializers.IntegerField()
    minor_penalty = serializers.DecimalField(max_digits=10, decimal_places=2)
    major_penalty = serializers.DecimalField(max_digits=10, decimal_places=2)
    penalty_currency = serializers.CharField()
    weekly_off_days = serializers.ListField(child=serializers.IntegerField(), help_text="Monday is 0.")


class DayRefSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    date = serializers.DateField()


class MonthCellSerializer(serializers.Serializer):
    day = serializers.IntegerField()
    state = serializers.CharField(help_text="full, part, open, stale, leave, rest, future or none.")
    pct = serializers.IntegerField()
    is_today = serializers.BooleanField()
    title = serializers.CharField()


class MonthSummarySerializer(serializers.Serializer):
    total = serializers.CharField(source="month_total_formatted")
    average = serializers.CharField(source="month_average_formatted")
    present_days = serializers.IntegerField(source="month_present_days")
    counts = serializers.DictField(source="month_counts", child=serializers.IntegerField())
    cells = MonthCellSerializer(source="month_cells", many=True)
    leading_blanks = serializers.IntegerField(source="month_leading_blanks")


class WeekDaySerializer(serializers.Serializer):
    date = serializers.DateField()
    minutes = serializers.IntegerField()
    formatted = serializers.CharField()
    pct = serializers.IntegerField()
    is_today = serializers.BooleanField()
    state = serializers.CharField(help_text="worked, leave, future, weekend or none.")


class CorrectionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    user = PersonSerializer()
    date = serializers.DateField()
    requested_check_in = serializers.DateTimeField(allow_null=True)
    requested_check_out = serializers.DateTimeField(allow_null=True)
    clear_check_out = serializers.BooleanField(help_text="True when the person is still working and wants the check-out removed.")
    original_check_in = serializers.DateTimeField(allow_null=True)
    original_check_out = serializers.DateTimeField(allow_null=True)
    reason = serializers.CharField()
    status = serializers.ChoiceField(choices=AttendanceCorrection.Status.choices)
    decided_by = PersonSerializer(allow_null=True)
    decided_at = serializers.DateTimeField(allow_null=True)
    decision_note = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()
    can_decide = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()

    def get_can_decide(self, row) -> bool:
        return row.is_pending and corrections.can_decide(self.context["request"].user, row)

    def get_can_cancel(self, row) -> bool:
        return row.is_pending and row.user_id == self.context["request"].user.pk


class MyAttendanceSerializer(serializers.Serializer):
    month = serializers.CharField()
    person = PersonSerializer()
    shift = ShiftSerializer()
    today = AttendanceRecordSerializer(allow_null=True)
    can_punch = serializers.BooleanField(help_text="False on a colleague's page, and for a check-in on a holiday.")
    is_off_today = serializers.BooleanField(help_text="Weekly off or holiday.")
    day_ends_at = serializers.DateTimeField(allow_null=True, help_text="When today becomes a full day.")
    missing_checkouts = DayRefSerializer(many=True, help_text="From any month.")
    records = AttendanceRecordSerializer(many=True, help_text="The month, newest first.")
    summary = MonthSummarySerializer()
    week = WeekDaySerializer(many=True, help_text="This week, Monday first.")
    week_total = serializers.CharField()
    corrections = CorrectionSerializer(many=True, help_text="Your latest five; empty for a colleague.")


class PunchSerializer(serializers.Serializer):
    notes = serializers.CharField(required=False, default="", allow_blank=True)


class PunchResultSerializer(serializers.Serializer):
    action = serializers.CharField(help_text="checked_in, checked_out, too_soon or unchanged.")
    message = serializers.CharField()
    today = AttendanceRecordSerializer()


class TeamRowSerializer(serializers.Serializer):
    person = PersonSerializer(source="user")
    role = serializers.CharField()
    state = serializers.CharField(help_text="clock, done, stale, leave, holiday, off or absent.")
    record = AttendanceRecordSerializer(allow_null=True)
    net = serializers.CharField(source="net_formatted", allow_blank=True)
    progress = serializers.IntegerField()


class AttendanceDaySerializer(serializers.Serializer):
    date = serializers.DateField()
    is_today = serializers.BooleanField()
    is_off_day = serializers.BooleanField()
    holiday = serializers.CharField(allow_blank=True)
    rows = TeamRowSerializer(many=True)
    shift = ShiftSerializer()


class TeamCellSerializer(serializers.Serializer):
    date = serializers.DateField()
    state = serializers.CharField(help_text="worked, open, leave, future, holiday, weekend or none.")
    minutes = serializers.IntegerField()
    late_minutes = serializers.IntegerField()
    late_band = serializers.CharField(source="band", allow_null=True)
    holiday = serializers.CharField(required=False, default="", allow_blank=True)
    record = AttendanceRecordSerializer(allow_null=True)


class TeamWeekRowSerializer(serializers.Serializer):
    person = PersonSerializer(source="user")
    role = serializers.CharField()
    days = TeamCellSerializer(many=True)
    total_minutes = serializers.IntegerField()
    late_days = serializers.IntegerField()
    leave_days = serializers.IntegerField()


class OffDaySerializer(serializers.Serializer):
    date = serializers.DateField()
    off = serializers.BooleanField()


class TeamWeekSerializer(serializers.Serializer):
    monday = serializers.DateField()
    days = OffDaySerializer(many=True)
    rows = TeamWeekRowSerializer(many=True)


class TimesheetRowSerializer(serializers.Serializer):
    person = PersonSerializer(source="user")
    present_days = serializers.IntegerField()
    absent_days = serializers.IntegerField()
    leave_days = serializers.IntegerField(source="leave_day_count")
    late_days = serializers.IntegerField()
    open_days = serializers.IntegerField()
    total_minutes = serializers.IntegerField()
    total = serializers.CharField(source="total_formatted")
    average = serializers.CharField(source="avg_per_day_formatted")


class TimesheetSerializer(serializers.Serializer):
    month = serializers.CharField()
    rows = TimesheetRowSerializer(many=True)
    total_minutes = serializers.IntegerField()
    total = serializers.CharField()


class GridDaySerializer(serializers.Serializer):
    date = serializers.DateField()
    is_off = serializers.BooleanField(source="is_weekend", help_text="Weekly off or holiday.")
    holiday = serializers.CharField(allow_null=True)
    is_today = serializers.BooleanField()
    is_future = serializers.BooleanField()
    on_leave = serializers.BooleanField()
    record = AttendanceRecordSerializer(allow_null=True)
    net_minutes = serializers.IntegerField()
    late_label = serializers.CharField(allow_null=True)
    is_unclosed = serializers.BooleanField()


class MonthGridSerializer(serializers.Serializer):
    month = serializers.CharField()
    person = PersonSerializer()
    days = GridDaySerializer(many=True)
    total_minutes = serializers.IntegerField()
    total = serializers.CharField(source="total_formatted")
    present_days = serializers.IntegerField()
    absent_days = serializers.IntegerField()
    leave_days = serializers.IntegerField()
    late_days = serializers.IntegerField()
    open_days = serializers.IntegerField()


class WeeklyOffSerializer(serializers.Serializer):
    days = serializers.ListField(child=serializers.IntegerField(), help_text="Monday is 0. Empty: none.")


class WeeklyOffResultSerializer(WeeklyOffSerializer):
    label = serializers.CharField()


class CorrectionListSerializer(serializers.Serializer):
    can_review = serializers.BooleanField()
    max_age_days = serializers.IntegerField()
    mine = CorrectionSerializer(many=True, help_text="Your latest 30.")
    pending = CorrectionSerializer(many=True, help_text="Everyone's, for owners and admins.")
    decided = CorrectionSerializer(many=True, help_text="Latest 30, for owners and admins.")


class CorrectionCreateSerializer(serializers.Serializer):
    date = serializers.CharField(required=False, default="", allow_blank=True)
    check_in = serializers.CharField(required=False, default="", allow_blank=True, help_text="HH:MM")
    check_out = serializers.CharField(required=False, default="", allow_blank=True, help_text="HH:MM")
    out_next_day = serializers.BooleanField(required=False, default=False)
    clear_check_out = serializers.BooleanField(required=False, default=False, help_text="Still working: remove the check-out once approved.")
    reason = serializers.CharField(required=False, default="", allow_blank=True)


class DecisionNoteSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, default="", allow_blank=True)


class RecordEditSerializer(serializers.Serializer):
    """On PATCH send only what changes. A blank time clears it."""
    check_in = serializers.CharField(required=False, allow_blank=True, help_text="YYYY-MM-DDTHH:MM")
    check_out = serializers.CharField(required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True)


class RecordAddSerializer(RecordEditSerializer):
    user_id = serializers.IntegerField(required=False, max_value=MAX_ID)
    date = serializers.CharField(required=False, default="", allow_blank=True)


MONTH = OpenApiParameter("month", str, description="YYYY-MM, default this month.")
DAY = OpenApiParameter("date", str, description="YYYY-MM-DD, default today. The future shows today.")


def _context(request, shift=None):
    return {"request": request, "shift": shift or service.shift_for(request.company)}


def _member(request, pk):
    return get_object_or_404(Membership.objects.select_related("user"), user_id=pk or 0,
                             company=request.company).user


def _month(request):
    year, month = service.parse_month(request.GET.get("month"))
    return year, month, f"{year:04d}-{month:02d}"


def _picked(request):
    today = timezone.localdate()
    return min(service.parse_day(request.GET.get("date")) or today, today)


def _field_for(problem):
    if problem.startswith("Check-out"):
        return "check_out"
    return "notes" if problem.startswith("Say why") else "check_in"


def _record_response(request, record, status=200):
    record.refresh_from_db()
    return Response(AttendanceRecordSerializer(record, context=_context(request)).data, status=status)


class MeView(CompanyAPIView):
    @extend_schema(parameters=[MONTH, OpenApiParameter("user_id", str, description="Owners and admins.")],
                   responses={200: MyAttendanceSerializer, **ERRORS})
    def get(self, request):
        person, raw = request.user, request.GET.get("user_id")
        if raw and raw != str(request.user.pk):
            if request.company_role not in ADMIN_ROLES:
                raise ApiError("forbidden", "You can only view your own attendance.", 403)
            person = _member(request, row_id(raw))
        own = person.pk == request.user.pk
        today = timezone.localdate()
        year, month, key = _month(request)
        first, last = service.month_bounds(year, month)
        shift = service.shift_for(request.company)
        records = list(AttendanceRecord.objects.filter(company=request.company, user=person, date__gte=first,
                                                       date__lte=last).order_by("-date"))
        for record in records:
            service.annotate_effective(record, shift)
        record = service.get_today_record(request.company, person)
        holiday = service.holiday_on(request.company, today)
        week = service.week_strip(request.company, person, shift)
        mine = (AttendanceCorrection.objects.filter(company=request.company, user=request.user)
                .select_related("user", "decided_by")[:5] if own else [])
        return Response(MyAttendanceSerializer({
            "month": key, "person": person, "shift": shift, "today": record,
            "can_punch": own and (not holiday if not record or record.check_in is None else record.check_out is None),
            "is_off_today": shift.is_weekly_off(today) or bool(holiday), "day_ends_at": service.day_end_for(record, shift),
            "missing_checkouts": list(service.unclosed_days(request.company, person)), "records": records,
            "summary": service.month_summary(
                records, shift, first, last, today,
                holidays=service.holiday_names(request.company, first, last),
                on_leave=service.approved_leave_map(request.company, first, last).get(person.pk, set())),
            "week": week["days"], "week_total": week["total_formatted"], "corrections": mine,
        }, context=_context(request, shift)).data)


class PunchView(CompanyAPIView):
    @extend_schema(request=PunchSerializer, responses={200: PunchResultSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Checks you in, or out. Safe to repeat: a third punch changes nothing. 409 on a company holiday."""
        notes = _read(PunchSerializer, request)["notes"]
        record, action, message = service.record_punch(request.company, request.user, notes)
        if action == "holiday":
            raise ApiError("conflict", message, 409)
        return Response(PunchResultSerializer({"action": action, "message": message, "today": record},
                                              context=_context(request)).data)


class TeamView(CompanyAdminAPIView):
    @extend_schema(operation_id="attendance_team_day", parameters=[DAY],
                   responses={200: AttendanceDaySerializer, **ERRORS})
    def get(self, request):
        day, shift = _picked(request), service.shift_for(request.company)
        found = service.team_day(request.company, day, shift)
        return Response(AttendanceDaySerializer({
            "date": day, "is_today": day == timezone.localdate(), "is_off_day": found["is_off_day"],
            "holiday": found["holiday"] or "", "rows": found["rows"], "shift": shift,
        }, context=_context(request, shift)).data)


class TeamWeekView(CompanyAdminAPIView):
    @extend_schema(operation_id="attendance_team_week", parameters=[DAY],
                   responses={200: TeamWeekSerializer, **ERRORS})
    def get(self, request):
        """The Monday to Sunday week holding `date`."""
        anchor, shift = _picked(request), service.shift_for(request.company)
        monday = anchor - timedelta(days=anchor.weekday())
        return Response(TeamWeekSerializer({
            "monday": monday,
            "days": [{"date": d, "off": shift.is_weekly_off(d)}
                     for d in (monday + timedelta(days=i) for i in range(7))],
            "rows": service.get_team_week(request.company, monday, shift),
        }, context=_context(request, shift)).data)


class WeeklyOffView(CompanyAdminAPIView):
    @extend_schema(request=WeeklyOffSerializer, responses={200: WeeklyOffResultSerializer, **WRITE_ERRORS})
    def put(self, request):
        data = _read(WeeklyOffSerializer, request)
        try:
            days, label = service.save_weekly_off(request.company, request.user, data["days"])
        except ValueError as exc:
            raise _invalid("days", str(exc))
        return Response(WeeklyOffResultSerializer({"days": days, "label": label}).data)


class TimesheetView(CompanyAdminAPIView):
    @extend_schema(operation_id="attendance_timesheet",
                   parameters=[MONTH, OpenApiParameter("export", str, enum=["csv"], description="Use a plain link.")],
                   responses={200: TimesheetSerializer, **ERRORS})
    def get(self, request):
        year, month, key = _month(request)
        rows = service.get_monthly_rows(request.company, year, month)
        if request.GET.get("export") == "csv":
            return service.timesheet_csv(rows, year, month)
        total = sum(r["total_minutes"] for r in rows)
        return Response(TimesheetSerializer({"month": key, "rows": rows, "total_minutes": total,
                                             "total": format_minutes(total)}).data)


class MonthGridView(CompanyAdminAPIView):
    @extend_schema(operation_id="attendance_timesheet_person", parameters=[MONTH],
                   responses={200: MonthGridSerializer, **ERRORS})
    def get(self, request, user_id):
        person = _member(request, user_id if user_id < MAX_ID else 0)
        year, month, key = _month(request)
        grid = service.get_month_grid(request.company, year, month, person)
        return Response(MonthGridSerializer({**grid, "month": key, "person": person},
                                            context=_context(request)).data)


class RecordListView(CompanyAdminAPIView):
    @extend_schema(request=RecordAddSerializer,
                   responses={201: AttendanceRecordSerializer, **WRITE_ERRORS, **CONFLICT})
    def post(self, request):
        """Adds a day nobody punched. `notes` says why, and the person is told."""
        data = _read(RecordAddSerializer, request)
        member = Membership.objects.filter(company=request.company, user_id=data.get("user_id") or 0) \
            .select_related("user").first()
        if member is None:
            raise _invalid("user_id", "Choose someone on the team.")
        day = service.parse_day(data["date"])
        if day is None or day > timezone.localdate():
            raise _invalid("date", "Use a date up to today, like 2026-11-27.")
        check_in, check_out, problem = service.read_punches(data.get("check_in"), data.get("check_out"))
        reason = data.get("notes", "").strip()[:255]
        problem = problem or service.add_problem(day, check_in, check_out, reason)
        if problem:
            raise _invalid(_field_for(problem), problem)
        record, created = service.add_day(request.company, request.user, member.user, day, check_in, check_out,
                                          reason)
        if not created:
            raise ApiError("conflict", "That day already has a record.", 409)
        return _record_response(request, record, status=201)


class RecordView(CompanyAdminAPIView):
    def _record(self, request, pk):
        return get_object_or_404(AttendanceRecord, pk=pk if pk < MAX_ID else 0, company=request.company)

    @extend_schema(responses={200: AttendanceRecordSerializer, **ERRORS})
    def get(self, request, pk):
        return _record_response(request, self._record(request, pk))

    @extend_schema(request=RecordEditSerializer, responses={200: AttendanceRecordSerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        record = self._record(request, pk)
        changes = _read(RecordEditSerializer, request, partial=True)
        if not changes:
            return _record_response(request, record)
        check_in, check_out, problem = service.read_punches(changes.get("check_in"), changes.get("check_out"))
        if not problem:
            # What was not sent stays exactly as it is.
            check_in = check_in if "check_in" in changes else record.check_in
            check_out = check_out if "check_out" in changes else record.check_out
            if not check_in and record.check_in is None:
                problem = "Enter at least a check-in time."
        problem = problem or service.edit_problem(record.date, check_in, check_out)
        if problem:
            raise _invalid(_field_for(problem), problem)
        service.save_edit(record, request.user, check_in, check_out, changes.get("notes", record.notes))
        return _record_response(request, record)


def _corrections(request):
    return AttendanceCorrection.objects.filter(company=request.company).select_related("user", "decided_by")


def _correction_response(request, pk, status=200):
    row = _corrections(request).get(pk=pk)
    return Response(CorrectionSerializer(row, context={"request": request}).data, status=status)


def _waiting(request, pk, **extra):
    row = get_object_or_404(_corrections(request), pk=pk if pk < MAX_ID else 0, **extra)
    if not row.is_pending:
        raise ApiError("conflict", "That request has already been dealt with.", 409)
    return row


class CorrectionListView(CompanyAPIView):
    @extend_schema(operation_id="attendance_corrections_list",
                   responses={200: CorrectionListSerializer, **ERRORS})
    def get(self, request):
        admin = request.company_role in ADMIN_ROLES
        rows = _corrections(request)
        return Response(CorrectionListSerializer({
            "can_review": admin, "max_age_days": corrections.MAX_AGE_DAYS,
            "mine": rows.filter(user=request.user)[:30],
            "pending": rows.filter(status="pending") if admin else [],
            "decided": rows.exclude(status="pending")[:30] if admin else [],
        }, context={"request": request}).data)

    @extend_schema(request=CorrectionCreateSerializer, responses={201: CorrectionSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Asks for new times on one of your days. Nothing changes until an owner or admin approves."""
        data = _read(CorrectionCreateSerializer, request)
        day = service.parse_day(data["date"])
        if day is None:
            raise _invalid("date", "Pick a date.")
        try:
            row = corrections.request_correction(
                request.user, request.company, day, corrections.build_datetime(day, data["check_in"]),
                corrections.build_datetime(day, data["check_out"], next_day=data["out_next_day"]), data["reason"],
                clear_check_out=data["clear_check_out"])
        except corrections.CorrectionError as exc:
            raise ApiError("invalid", str(exc), 400)
        return _correction_response(request, row.pk, status=201)


class CorrectionCancelView(CompanyAPIView):
    @extend_schema(request=None, responses={200: CorrectionSerializer, **ERRORS, **CONFLICT})
    def post(self, request, pk):
        row = _waiting(request, pk, user=request.user)
        try:
            corrections.cancel(row.pk, request.user)
        except corrections.CorrectionError as exc:
            raise ApiError("conflict", str(exc), 409)
        return _correction_response(request, row.pk)


class CorrectionDecisionView(CompanyAdminAPIView):
    approve = True

    @extend_schema(request=DecisionNoteSerializer,
                   responses={200: CorrectionSerializer, **WRITE_ERRORS, **CONFLICT})
    def post(self, request, pk):
        row = _waiting(request, pk)
        note = _read(DecisionNoteSerializer, request)["note"]
        if not corrections.can_decide(request.user, row):
            raise ApiError("forbidden", "Another owner or admin has to decide your own request.", 403)
        try:
            corrections.decide(row.pk, request.user, self.approve, note)
        except corrections.CorrectionError as exc:
            raise ApiError("invalid", str(exc), 400)
        return _correction_response(request, row.pk)


class CorrectionRejectView(CorrectionDecisionView):
    approve = False
