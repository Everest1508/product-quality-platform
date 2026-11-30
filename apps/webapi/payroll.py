"""Payroll: owners and admins run it; every member reads their own payslips (404 for anyone else's).

All pay maths and every change are `apps.payroll.service`, shared with the HTML pages. Money and day
counts are decimal text. A payslip is a snapshot; a locked run cannot change.
"""
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.response import Response

from apps.accounts.models import Membership
from apps.attendance.service import shift_for
from apps.payroll import service
from apps.payroll.forms import HolidayForm, PayrollProfileForm
from apps.payroll.models import Holiday, PayrollProfile, PayrollRun, Payslip
from apps.webapi.base import CompanyAdminAPIView, CompanyAPIView
from apps.webapi.errors import ApiError
from apps.webapi.team import _check
from apps.webapi.tickets import (ERRORS, MAX_ID, WRITE_ERRORS, PersonSerializer, _invalid, _read)

CONFLICT = {409: ERRORS[404]}


def _money(**kwargs):
    return serializers.DecimalField(max_digits=16, decimal_places=2, **kwargs)


class CycleSerializer(serializers.Serializer):
    month = serializers.CharField(source="key", help_text="Named by the month it ends in.")
    label = serializers.CharField(source="month")
    range = serializers.CharField()
    start = serializers.DateField()
    end = serializers.DateField()
    status = serializers.CharField(help_text="In progress, Not created, Created or Locked.")


class RunItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    period_start = serializers.DateField()
    period_end = serializers.DateField()
    label = serializers.CharField()
    working_days = serializers.IntegerField()
    is_locked = serializers.BooleanField()
    generated_at = serializers.DateTimeField()
    total_gross = _money()
    total_deduction = _money()


class RunListSerializer(serializers.Serializer):
    results = RunItemSerializer(many=True)
    current_start = serializers.DateField()
    current_end = serializers.DateField()
    has_current_run = serializers.BooleanField()
    cycles = CycleSerializer(many=True, help_text="To choose from, newest first.")


class CalcSerializer(serializers.Serializer):
    """The sum behind a payslip, from its own snapshot."""
    monthly = serializers.CharField(allow_null=True)
    cycle_days = serializers.IntegerField(allow_null=True)
    paid_days = serializers.CharField(allow_null=True)
    joined_on = serializers.CharField(allow_null=True)
    late_days = _money()
    late_count = _money()
    earned = _money()
    cash = _money()
    back = _money()
    uncapped = serializers.CharField(allow_null=True)
    events = serializers.ListField(child=serializers.DictField(), help_text="Each late arrival and why.")


class ReimbursementSerializer(serializers.Serializer):
    what = serializers.CharField()
    date = serializers.CharField()
    amount = serializers.CharField()


class PayslipSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    user = PersonSerializer()
    run = RunItemSerializer()
    currency = serializers.CharField()
    daily_rate = _money()
    half_day_value = _money()
    working_days = serializers.IntegerField()
    paid_leave_days = _money()
    unpaid_leave_days = _money()
    payable_days = _money()
    late_half_days = _money()
    late_penalty = _money()
    deduction = _money()
    reimbursement = _money(help_text="Expenses repaid; already inside gross.")
    gross = _money()
    reimbursements = serializers.SerializerMethodField()
    calc = serializers.SerializerMethodField()

    @extend_schema_field(ReimbursementSerializer(many=True))
    def get_reimbursements(self, slip):
        return (slip.breakdown or {}).get("reimbursements", [])

    @extend_schema_field(CalcSerializer)
    def get_calc(self, slip):
        return CalcSerializer(service.calc_lines(slip.run, slip)).data


class RunSlipSerializer(PayslipSerializer):
    stale = serializers.BooleanField(help_text="Today's rules give other numbers; generate again to update.")
    gross_now = serializers.SerializerMethodField(help_text="What it would be now, when stale.")

    def get_gross_now(self, slip) -> str | None:
        return str(slip.now["gross"]) if slip.stale and slip.now else None


class RunDetailSerializer(serializers.Serializer):
    run = RunItemSerializer()
    payslips = RunSlipSerializer(many=True)
    stale_count = serializers.IntegerField()


class PreviewRowSerializer(serializers.Serializer):
    person = PersonSerializer(source="user")
    currency = serializers.CharField()
    daily_rate = _money()
    working_days = serializers.IntegerField()
    pay_days = serializers.IntegerField()
    joined_on = serializers.DateField(allow_null=True)
    paid_leave_days = _money()
    unpaid_leave_days = _money()
    payable_days = _money()
    late_half_days = _money()
    late_penalty = _money()
    deduction = _money()
    reimbursement = _money()
    gross = _money()


class PreviewOutSerializer(serializers.Serializer):
    month = serializers.CharField()
    period_start = serializers.DateField()
    period_end = serializers.DateField()
    working_days = serializers.IntegerField()
    run_id = serializers.IntegerField(allow_null=True, help_text="Set when payslips already exist.")
    run_locked = serializers.BooleanField()
    rows = PreviewRowSerializer(many=True)
    total_gross = _money()
    total_deduction = _money()
    total_repaid = _money()
    cycles = CycleSerializer(many=True)


class GenerateSerializer(serializers.Serializer):
    month = serializers.CharField(required=False, default="", allow_blank=True, help_text="YYYY-MM, required.")


class LockSerializer(serializers.Serializer):
    locked = serializers.BooleanField()


class HolidaySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    date = serializers.DateField()
    name = serializers.CharField()


class HolidayListSerializer(serializers.Serializer):
    results = HolidaySerializer(many=True)
    weekly_off_days = serializers.ListField(child=serializers.IntegerField())


class HolidayCreateSerializer(serializers.Serializer):
    date = serializers.CharField(required=False, default="", allow_blank=True)
    name = serializers.CharField(required=False, default="", allow_blank=True)


class SalarySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    monthly_salary = _money(allow_null=True)
    daily_rate = _money()
    currency = serializers.CharField()
    effective_from = serializers.DateField()
    is_on_payroll = serializers.BooleanField()
    notes = serializers.CharField(allow_blank=True)


class PayEstimateSerializer(serializers.Serializer):
    daily_rate = _money()
    deduction = _money()
    gross = _money()


class SalaryRowSerializer(serializers.Serializer):
    person = PersonSerializer()
    role = serializers.CharField()
    profile = SalarySerializer(allow_null=True, help_text="The latest rate.")
    history = SalarySerializer(many=True)
    estimate = PayEstimateSerializer(allow_null=True, help_text="What the running cycle would pay.")


class SalaryListSerializer(serializers.Serializer):
    cycle_start = serializers.DateField()
    cycle_end = serializers.DateField()
    working_days = serializers.IntegerField()
    cycle_days = serializers.IntegerField()
    cycle_gross = _money()
    rows = SalaryRowSerializer(many=True)


class SalaryWriteSerializer(serializers.Serializer):
    """Only `user_id` is required; what is left out keeps its current value.
    The same `effective_from` edits that rate; a new one adds a raise."""
    user_id = serializers.IntegerField(required=False, max_value=MAX_ID)
    monthly_salary = serializers.CharField(required=False, allow_blank=True)
    daily_rate = serializers.CharField(required=False, allow_blank=True)
    currency = serializers.CharField(required=False, allow_blank=True)
    effective_from = serializers.CharField(required=False, allow_blank=True)
    is_on_payroll = serializers.BooleanField(required=False)
    notes = serializers.CharField(required=False, allow_blank=True)


class MyPayslipsSerializer(serializers.Serializer):
    on_payroll = serializers.BooleanField()
    cycle_start = serializers.DateField()
    cycle_end = serializers.DateField()
    results = PayslipSerializer(many=True, help_text="Newest first.")


def _pk(pk):
    return pk if pk < MAX_ID else 0


def _run(request, pk):
    return get_object_or_404(PayrollRun.objects.prefetch_related("payslips"), pk=_pk(pk), company=request.company)


def _slips(request):
    return Payslip.objects.filter(company=request.company).select_related("run", "user")


def _detail(run, status=200):
    run = PayrollRun.objects.prefetch_related("payslips").get(pk=run.pk)
    slips = service.run_slips(run)
    for slip in slips:
        slip.run = run
    return Response(RunDetailSerializer({"run": run, "payslips": slips,
                                         "stale_count": sum(s.stale for s in slips)}).data, status=status)


class RunListView(CompanyAdminAPIView):
    @extend_schema(operation_id="payroll_runs_list", responses={200: RunListSerializer, **ERRORS})
    def get(self, request):
        today = timezone.localdate()
        start, end = service.cycle_bounds(today)
        runs = PayrollRun.objects.filter(company=request.company).prefetch_related("payslips")
        return Response(RunListSerializer({
            "results": runs, "current_start": start, "current_end": end,
            "has_current_run": runs.filter(period_start=start, period_end=end).exists(),
            "cycles": service.cycle_options(request.company, today),
        }).data)

    @extend_schema(request=GenerateSerializer,
                   responses={200: RunDetailSerializer, 201: RunDetailSerializer, **WRITE_ERRORS, **CONFLICT})
    def post(self, request):
        """Creates the cycle's payslips, or replaces them while the run is unlocked."""
        cycle = service.cycle_from_key(_read(GenerateSerializer, request)["month"])
        if cycle is None:
            raise _invalid("month", "Choose a pay cycle.")
        problem = service.not_started(cycle[0], timezone.localdate())
        if problem:
            raise _invalid("month", problem)
        new = not PayrollRun.objects.filter(company=request.company, period_start=cycle[0],
                                            period_end=cycle[1]).exists()
        run, made = service.generate_run(request.company, *cycle, created_by=request.user)
        if not made:
            raise ApiError("conflict", f"{run.label} is locked and was left unchanged.", 409)
        return _detail(run, status=201 if new else 200)


class PreviewView(CompanyAdminAPIView):
    @extend_schema(operation_id="payroll_preview",
                   parameters=[OpenApiParameter("month", str, description="Default the newest finished cycle.")],
                   responses={200: PreviewOutSerializer, **ERRORS})
    def get(self, request):
        """What a cycle would pay. Saves nothing."""
        today = timezone.localdate()
        start, end = service.cycle_from_key(request.GET.get("month", "")) or service.last_finished_cycle(today)
        working, rows = service.preview(request.company, start, end)
        run = PayrollRun.objects.filter(company=request.company, period_start=start, period_end=end).first()
        return Response(PreviewOutSerializer({
            "month": service.cycle_key(end), "period_start": start, "period_end": end, "working_days": working,
            "run_id": run.pk if run else None, "run_locked": bool(run and run.is_locked), "rows": rows,
            "total_gross": sum(r["gross"] for r in rows), "total_deduction": sum(r["deduction"] for r in rows),
            "total_repaid": sum(r["reimbursement"] for r in rows),
            "cycles": service.cycle_options(request.company, today),
        }).data)


class RunView(CompanyAdminAPIView):
    @extend_schema(parameters=[OpenApiParameter("export", str, enum=["csv"], description="Use a plain link.")],
                   responses={200: RunDetailSerializer, **ERRORS})
    def get(self, request, pk):
        run = _run(request, pk)
        if request.GET.get("export") == "csv":
            return service.run_csv(run)
        return _detail(run)


class RunLockView(CompanyAdminAPIView):
    @extend_schema(request=LockSerializer, responses={200: RunItemSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        """Sets the lock (not a flip)."""
        run = _run(request, pk)
        locked = _read(LockSerializer, request)["locked"]
        if locked != run.is_locked:
            service.set_lock(run, locked, request.user)
        return Response(RunItemSerializer(run).data)


class PayslipView(CompanyAdminAPIView):
    @extend_schema(operation_id="payroll_payslip", responses={200: PayslipSerializer, **ERRORS})
    def get(self, request, pk):
        return Response(PayslipSerializer(get_object_or_404(_slips(request), pk=_pk(pk))).data)

    @extend_schema(responses={204: None, **ERRORS, **CONFLICT})
    def delete(self, request, pk):
        """Removes it from an open run. Its expenses go back to unpaid."""
        slip = get_object_or_404(_slips(request), pk=_pk(pk))
        if slip.run.is_locked:
            raise ApiError("conflict", "Unlock the run before deleting a payslip.", 409)
        service.delete_payslip(slip, request.user)
        return Response(status=204)


class MyPayslipListView(CompanyAPIView):
    @extend_schema(operation_id="payroll_my_payslips", responses={200: MyPayslipsSerializer, **ERRORS})
    def get(self, request):
        latest = (PayrollProfile.objects.filter(company=request.company, user=request.user)
                  .order_by("-effective_from").first())
        start, end = service.cycle_bounds(timezone.localdate())
        return Response(MyPayslipsSerializer({
            "on_payroll": bool(latest and latest.is_on_payroll), "cycle_start": start, "cycle_end": end,
            "results": _slips(request).filter(user=request.user).order_by("-run__period_start"),
        }).data)


class MyPayslipView(CompanyAPIView):
    @extend_schema(operation_id="payroll_my_payslip", responses={200: PayslipSerializer, **ERRORS})
    def get(self, request, pk):
        return Response(PayslipSerializer(get_object_or_404(_slips(request).filter(user=request.user),
                                                            pk=_pk(pk))).data)


class HolidayListView(CompanyAdminAPIView):
    @extend_schema(operation_id="payroll_holidays_list", responses={200: HolidayListSerializer, **ERRORS})
    def get(self, request):
        return Response(HolidayListSerializer({
            "results": Holiday.objects.filter(company=request.company),
            "weekly_off_days": sorted(shift_for(request.company).off_weekdays),
        }).data)

    @extend_schema(request=HolidayCreateSerializer, responses={201: HolidaySerializer, **WRITE_ERRORS})
    def post(self, request):
        form = HolidayForm(_read(HolidayCreateSerializer, request), company=request.company)
        _check(form)
        holiday = service.add_holiday(form, request.company, request.user)
        return Response(HolidaySerializer(holiday).data, status=201)


class HolidayView(CompanyAdminAPIView):
    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        holiday = get_object_or_404(Holiday, pk=_pk(pk), company=request.company)
        service.remove_holiday(holiday, request.user)
        return Response(status=204)


class SalaryListView(CompanyAdminAPIView):
    @extend_schema(operation_id="payroll_salaries_list", responses={200: SalaryListSerializer, **ERRORS})
    def get(self, request):
        history = {}
        for profile in PayrollProfile.objects.filter(company=request.company).order_by("-effective_from"):
            history.setdefault(profile.user_id, []).append(profile)
        start, end = service.cycle_bounds(timezone.localdate())
        working, preview = service.preview(request.company, start, end)
        estimates = {row["user"].pk: row for row in preview}
        rows = [{"person": m.user, "role": m.role, "history": history.get(m.user_id, []),
                 "profile": (history.get(m.user_id) or [None])[0], "estimate": estimates.get(m.user_id)}
                for m in Membership.objects.filter(company=request.company).select_related("user")
                .order_by("user__username")]
        return Response(SalaryListSerializer({
            "cycle_start": start, "cycle_end": end, "working_days": working,
            "cycle_days": service.cycle_days(start, end), "rows": rows,
            "cycle_gross": sum(r["estimate"]["gross"] for r in rows if r["estimate"]),
        }).data)

    @extend_schema(request=SalaryWriteSerializer, responses={200: SalarySerializer, **WRITE_ERRORS})
    def post(self, request):
        data = dict(_read(SalaryWriteSerializer, request))
        member = Membership.objects.filter(company=request.company, user_id=data.pop("user_id", 0)) \
            .select_related("user").first()
        if member is None:
            raise _invalid("user_id", "Choose someone on the team.")
        mine = PayrollProfile.objects.filter(company=request.company, user=member.user)
        latest = mine.order_by("-effective_from").first()
        when = data.get("effective_from") or (str(latest.effective_from) if latest else str(timezone.localdate()))
        data["effective_from"] = when
        # What was not sent keeps its value: from the same start date if there is one, else the latest rate.
        same = next((p for p in mine if str(p.effective_from) == when), None)
        base, kept = same or latest, {}
        if base:
            kept = {"currency": base.currency, "is_on_payroll": base.is_on_payroll, "daily_rate": base.daily_rate,
                    # a typed daily rate replaces the monthly salary
                    "monthly_salary": None if "daily_rate" in data else base.monthly_salary}
            if same:
                kept["notes"] = same.notes
        form = PayrollProfileForm({**kept, **data}, user=member.user, company=request.company)
        _check(form)
        profile, _ = service.save_profile(form, request.company, member.user, request.user)
        profile.refresh_from_db()
        return Response(SalarySerializer(profile).data)
