"""Leave: your own requests and balances, the approval queue, the team calendar and leave types.

Day counting, the paid/unpaid split, who may decide and every change are `apps.leave.service` and the
website's forms, shared with the HTML pages. Approvers are owners, admins and flagged members.
"""
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.core.pagination import PAGE_SIZES, paginate
from apps.leave import service
from apps.leave.forms import LeaveDecisionForm, LeavePolicyForm, LeaveRequestForm
from apps.leave.models import LeavePolicy, LeaveRequest
from apps.webapi.base import CompanyAdminAPIView, CompanyAPIView
from apps.webapi.errors import ApiError
from apps.webapi.tickets import (ERRORS, MAX_ID, WRITE_ERRORS, NamedSerializer, PersonSerializer, _page_info,
                                 _read)

CONFLICT = {409: ERRORS[404]}
POLICY_FIELDS = ("name", "max_days_per_year", "max_days_per_month", "max_consecutive_days", "is_paid", "color",
                 "icon")


def _days(**kwargs):
    return serializers.DecimalField(max_digits=8, decimal_places=1, **kwargs)


class PolicySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    is_paid = serializers.BooleanField()
    color = serializers.CharField(allow_blank=True)
    icon = serializers.CharField(allow_blank=True)
    max_days_per_year = _days(allow_null=True, help_text="Paid days. Null: no cap. Extra days are unpaid.")
    max_days_per_month = _days(allow_null=True)
    max_consecutive_days = _days(allow_null=True, help_text="Paid days in one spell.")


class PolicyListSerializer(serializers.Serializer):
    results = PolicySerializer(many=True)


class PolicyEditSerializer(serializers.Serializer):
    """On PATCH send only what changes. A blank cap means no cap."""
    name = serializers.CharField(required=False, allow_blank=True)
    is_paid = serializers.BooleanField(required=False)
    color = serializers.CharField(required=False, allow_blank=True)
    icon = serializers.CharField(required=False, allow_blank=True)
    max_days_per_year = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    max_days_per_month = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    max_consecutive_days = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class BalanceSerializer(serializers.Serializer):
    policy = PolicySerializer()
    limit = _days(allow_null=True)
    approved = _days(help_text="Paid days used.")
    pending = _days(help_text="Paid days waiting for a decision.")
    remaining = _days(allow_null=True)


class LeaveItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    user = PersonSerializer()
    policy = NamedSerializer()
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    is_half_day = serializers.BooleanField()
    days = _days(help_text="Working days charged.")
    paid_days = serializers.SerializerMethodField()
    unpaid_days = serializers.SerializerMethodField()
    split_mode = serializers.ChoiceField(choices=LeaveRequest.SplitMode.choices)
    status = serializers.ChoiceField(choices=LeaveRequest.Status.choices)
    reason = serializers.CharField(allow_blank=True)
    decided_by = PersonSerializer(allow_null=True)
    decided_at = serializers.DateTimeField(allow_null=True)
    decision_note = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()

    def get_paid_days(self, leave) -> str:
        return f"{leave.split['paid']:.1f}"

    def get_unpaid_days(self, leave) -> str:
        return f"{leave.split['unpaid']:.1f}"


class MyLeaveSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    can_approve = serializers.BooleanField()
    balances = BalanceSerializer(many=True, help_text="Also the leave types you can apply for.")
    requests = LeaveItemSerializer(many=True, help_text="All of yours, newest first.")


class LeaveRequestBodySerializer(serializers.Serializer):
    policy_id = serializers.CharField(required=False, default="", allow_blank=True)
    start_date = serializers.CharField(required=False, default="", allow_blank=True)
    end_date = serializers.CharField(required=False, default="", allow_blank=True, help_text="Default start_date.")
    is_half_day = serializers.BooleanField(required=False, default=False)
    reason = serializers.CharField(required=False, default="", allow_blank=True)


class PreviewSerializer(serializers.Serializer):
    days = _days()
    paid = _days()
    unpaid = _days()
    reasons = serializers.ListField(child=serializers.CharField(), help_text="Why any days are unpaid.")
    clash_people = serializers.ListField(child=serializers.CharField())
    clash_text = serializers.CharField(allow_blank=True)


class SplitSerializer(serializers.Serializer):
    paid = _days()
    unpaid = _days()
    reasons = serializers.ListField(child=serializers.CharField())


class QueueItemSerializer(LeaveItemSerializer):
    auto = SplitSerializer(allow_null=True, help_text="Pending only: the split worked out now.")
    clash_people = serializers.ListField(child=serializers.CharField())
    clash_text = serializers.CharField(allow_blank=True)


class QueueSerializer(serializers.Serializer):
    results = QueueItemSerializer(many=True, help_text="Soonest start first.")
    counts = serializers.DictField(child=serializers.IntegerField())
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class ApproveSerializer(serializers.Serializer):
    """Everything is optional: leave it out to approve what was asked, with the automatic split."""
    start_date = serializers.CharField(required=False)
    end_date = serializers.CharField(required=False)
    is_half_day = serializers.BooleanField(required=False)
    split_mode = serializers.ChoiceField(choices=LeaveRequest.SplitMode.choices, required=False)
    paid_days = serializers.CharField(required=False, help_text="With split_mode manual.")
    unpaid_days = serializers.CharField(required=False)
    note = serializers.CharField(required=False, allow_blank=True)


class RejectSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, default="", allow_blank=True)


class CalendarEntrySerializer(serializers.Serializer):
    user_id = serializers.IntegerField()
    name = serializers.CharField()
    status = serializers.CharField(help_text="approved or pending.")
    half = serializers.BooleanField()
    policy = serializers.CharField(allow_blank=True, help_text="Blank unless you are an approver.")


class CalendarDaySerializer(serializers.Serializer):
    date = serializers.DateField()
    in_month = serializers.BooleanField()
    is_today = serializers.BooleanField()
    is_weekend = serializers.BooleanField(help_text="A weekly off for this company.")
    holiday = serializers.CharField(allow_blank=True)
    off_count = serializers.IntegerField(help_text="People on approved leave.")
    entries = CalendarEntrySerializer(many=True)


class CalendarSerializer(serializers.Serializer):
    month = serializers.CharField(help_text="YYYY-MM.")
    show_types = serializers.BooleanField()
    team = serializers.IntegerField()
    weeks = serializers.ListField(child=CalendarDaySerializer(many=True), help_text="Monday first.")


def _check(form):
    """As `team._check`, but the booking rules are not about one field: they become the message."""
    if not form.is_valid():
        fields = {name: [str(e) for e in errors] for name, errors in form.errors.items()}
        general = fields.get("__all__")
        raise ApiError("invalid", general[0] if general else "Check the highlighted fields.", 400, fields)


def _require_approver(request):
    if not service.is_approver(request.user, request.company):
        raise ApiError("forbidden", "Only leave approvers can do this.", 403)


def _requests(request):
    return LeaveRequest.objects.filter(company=request.company).select_related("user", "policy", "decided_by")


def _pending(request, pk, **extra):
    leave = get_object_or_404(_requests(request), pk=pk if pk < MAX_ID else 0, **extra)
    if not leave.is_pending:
        raise ApiError("conflict", "That request has already been decided.", 409)
    return leave


def _one(leave, status=200):
    leave.refresh_from_db()
    return Response(LeaveItemSerializer(leave).data, status=status)


def _application(request):
    form = LeaveRequestForm(_read(LeaveRequestBodySerializer, request), company=request.company, user=request.user)
    _check(form)
    return form


class MyLeaveView(CompanyAPIView):
    @extend_schema(operation_id="leave_mine", parameters=[OpenApiParameter("year", int)],
                   responses={200: MyLeaveSerializer, **ERRORS})
    def get(self, request):
        year = service.selected_year(request.GET.get("year"))
        return Response(MyLeaveSerializer({
            "year": year, "can_approve": service.is_approver(request.user, request.company),
            "balances": service.balances_for(request.company, request.user, year),
            "requests": _requests(request).filter(user=request.user).order_by("-created_at"),
        }).data)

    @extend_schema(request=LeaveRequestBodySerializer, responses={201: LeaveItemSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Applies. Days over a leave type's paid limit are accepted as unpaid."""
        leave = _application(request).save(request.user)
        service.announce_request(leave)
        return _one(leave, status=201)


class PreviewView(CompanyAPIView):
    @extend_schema(request=LeaveRequestBodySerializer, responses={200: PreviewSerializer, **WRITE_ERRORS})
    def post(self, request):
        """What these dates would be charged, without saving. A 400 carries the reason they cannot be booked."""
        data = _application(request).cleaned_data
        clash = service.clash_for(request.company, request.user, data["start_date"], data["end_date"])
        return Response(PreviewSerializer({
            "days": data["days"], "paid": data["paid_days"], "unpaid": data["unpaid_days"],
            "reasons": data["split_reasons"], "clash_people": clash["people"],
            "clash_text": service.clash_sentence(clash),
        }).data)


class CancelView(CompanyAPIView):
    @extend_schema(request=None, responses={200: LeaveItemSerializer, **ERRORS, **CONFLICT})
    def post(self, request, pk):
        """Withdraws your own pending request."""
        leave = _pending(request, pk, user=request.user)
        service.withdraw(leave, request.user)
        return _one(leave)


class QueueView(CompanyAPIView):
    @extend_schema(
        parameters=[OpenApiParameter("status", str, enum=LeaveRequest.Status.values, description="Default pending."),
                    OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)],
        responses={200: QueueSerializer, **ERRORS})
    def get(self, request):
        _require_approver(request)
        status = request.GET.get("status")
        if status not in LeaveRequest.Status.values:
            status = LeaveRequest.Status.PENDING
        page = paginate(request, _requests(request).filter(status=status).order_by("start_date", "pk"))
        for leave in page.object_list:
            leave.auto, leave.clash_people, leave.clash_text = None, [], ""
            if leave.is_pending:
                leave.auto = service.decision_preview(request.company, leave)
                clash = service.clash_for(request.company, leave.user, leave.start_date, leave.end_date,
                                          exclude_pk=leave.pk)
                leave.clash_people, leave.clash_text = clash["people"], service.clash_sentence(clash)
        return Response(QueueSerializer({
            "results": page.object_list,
            "counts": {s: _requests(request).filter(status=s).count() for s in LeaveRequest.Status.values},
            **_page_info(page),
        }).data)


class ApproveView(CompanyAPIView):
    @extend_schema(request=ApproveSerializer, responses={200: LeaveItemSerializer, **WRITE_ERRORS, **CONFLICT})
    def post(self, request, pk):
        _require_approver(request)
        leave = _pending(request, pk)
        asked = {"start_date": leave.start_date, "end_date": leave.end_date, "is_half_day": leave.is_half_day,
                 "split_mode": LeaveRequest.SplitMode.AUTO}
        form = LeaveDecisionForm({**asked, **_read(ApproveSerializer, request)}, company=request.company,
                                 leave=leave)
        _check(form)
        service.approve(leave, request.user, form.cleaned_data)
        return _one(leave)


class RejectView(CompanyAPIView):
    @extend_schema(request=RejectSerializer, responses={200: LeaveItemSerializer, **WRITE_ERRORS, **CONFLICT})
    def post(self, request, pk):
        _require_approver(request)
        leave = _pending(request, pk)
        service.reject(leave, request.user, _read(RejectSerializer, request)["note"])
        return _one(leave)


class CalendarView(CompanyAPIView):
    @extend_schema(parameters=[OpenApiParameter("month", str, description="YYYY-MM, default this month.")],
                   responses={200: CalendarSerializer, **ERRORS})
    def get(self, request):
        """Who is off, for the whole team. Leave types only for approvers."""
        year, month = service.parse_month(request.GET.get("month"))
        shown = service.is_approver(request.user, request.company)
        data = service.month_calendar(request.company, year, month, show_types=shown)
        return Response(CalendarSerializer({
            "month": f"{year:04d}-{month:02d}", "show_types": shown, "team": data["team"], "weeks": data["weeks"],
        }).data)


def _save_policy(request, data, instance, status=200):
    created = instance.pk is None
    form = LeavePolicyForm(data, instance=instance)
    _check(form)
    policy = form.save()
    service.log_policy(policy, request.user, created=created)
    policy.refresh_from_db()
    return Response(PolicySerializer(policy).data, status=status)


class PolicyListView(CompanyAdminAPIView):
    @extend_schema(operation_id="leave_policies_list", responses={200: PolicyListSerializer, **ERRORS})
    def get(self, request):
        return Response(PolicyListSerializer({"results": service.policies_for(request.company)}).data)

    @extend_schema(request=PolicyEditSerializer, responses={201: PolicySerializer, **WRITE_ERRORS})
    def post(self, request):
        data = {"is_paid": True, **_read(PolicyEditSerializer, request)}
        return _save_policy(request, data, LeavePolicy(company=request.company), status=201)


class PolicyView(CompanyAdminAPIView):
    @extend_schema(request=PolicyEditSerializer, responses={200: PolicySerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        policy = get_object_or_404(LeavePolicy, pk=pk if pk < MAX_ID else 0, company=request.company)
        changes = _read(PolicyEditSerializer, request, partial=True)
        if not changes:
            return Response(PolicySerializer(policy).data)
        current = {f: getattr(policy, f) for f in POLICY_FIELDS}
        return _save_policy(request, {**current, **changes}, policy)
