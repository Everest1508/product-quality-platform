"""The personal home page, read only: what the HTML Home shows, from the same services.

Pay is never sent (the page does not show it). To-dos, punching in and approving come with their own modules.
"""
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.dashboards import greetings, quotes
from apps.core import kudos
from apps.dashboards import todos as todo_service
from apps.dashboards.service import get_personal_dashboard_data
from apps.dsr.service import today_work
from apps.tickets.service import display_name
from apps.webapi.base import CompanyAPIView
from apps.webapi.tickets import ERRORS, NamedSerializer, PersonSerializer, TicketItemSerializer


class AttendanceSerializer(serializers.Serializer):
    check_in = serializers.DateTimeField(allow_null=True)
    check_out = serializers.DateTimeField(allow_null=True)
    today_minutes = serializers.IntegerField(help_text="Worked today, less the break.")
    is_weekly_off = serializers.BooleanField()
    holiday = serializers.CharField(allow_blank=True, help_text="Today's company holiday, or blank.")
    on_leave_today = serializers.BooleanField()
    month_label = serializers.CharField()
    present_days = serializers.IntegerField(help_text="This month.")
    worked_minutes = serializers.IntegerField(help_text="This month, less breaks.")
    early_line = serializers.CharField(allow_blank=True, help_text="A sentence for an early start, or blank.")
    on_time_streak = serializers.IntegerField(help_text="Working days in a row on time.")


class DsrTodaySerializer(serializers.Serializer):
    logged = serializers.CharField(help_text="Such as 2h 30m.")
    basis = serializers.CharField(help_text="The time it is compared with.")
    basis_word = serializers.CharField()
    percent = serializers.IntegerField()
    state = serializers.ChoiceField(choices=["ok", "mid", "low"])


class DaySerializer(serializers.Serializer):
    label = serializers.CharField()
    hours = serializers.CharField()
    percent = serializers.IntegerField(source="pct", help_text="Bar height.")
    met = serializers.BooleanField(help_text="Reached the daily target.")
    today = serializers.BooleanField()
    future = serializers.BooleanField()


class WeekSerializer(serializers.Serializer):
    total = serializers.CharField()
    target = serializers.CharField(help_text="Per day.")
    days = DaySerializer(many=True, help_text="Monday to Sunday.")


class LeaveBalanceSerializer(serializers.Serializer):
    policy = serializers.CharField(source="policy.name")
    is_unlimited = serializers.BooleanField()
    used = serializers.CharField(source="approved_label")
    remaining = serializers.CharField(source="remaining_label", allow_blank=True)
    limit = serializers.CharField(source="limit_label", allow_blank=True)
    remaining_percent = serializers.IntegerField(allow_null=True)
    has_pending = serializers.BooleanField()


class NoisyErrorSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField()
    product = NamedSerializer()
    this_week = serializers.IntegerField(source="week")


class ErrorPulseSerializer(serializers.Serializer):
    week = serializers.IntegerField(help_text="Occurrences in the last 7 days.")
    delta = serializers.IntegerField(help_text="Against the 7 days before.")
    new_week = serializers.IntegerField(help_text="New error groups this week.")
    new_delta = serializers.IntegerField()
    regressed = serializers.IntegerField(help_text="Open errors that came back.")
    daily = serializers.ListField(child=serializers.IntegerField(), help_text="14 days, oldest first.")
    noisiest = NoisyErrorSerializer(many=True)


class ApprovalSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["leave", "correction"])
    id = serializers.IntegerField()
    who = PersonSerializer()
    date = serializers.DateField(help_text="First day of the leave, or the day to correct.")
    detail = serializers.CharField(allow_blank=True)
    can_decide = serializers.BooleanField(help_text="False for your own request.")


class ApprovalsSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    items = ApprovalSerializer(many=True, help_text="At most 6.")


class TeamCountsSerializer(serializers.Serializer):
    working = serializers.IntegerField()
    done = serializers.IntegerField()
    leave = serializers.IntegerField()
    not_in = serializers.IntegerField()
    late = serializers.IntegerField()


class TeamLeaveSerializer(serializers.Serializer):
    policy = serializers.CharField()
    status = serializers.CharField(help_text="approved or pending.")
    is_half_day = serializers.BooleanField()
    start_date = serializers.DateField()
    end_date = serializers.DateField()


class TeamPersonSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    state = serializers.ChoiceField(choices=["in", "out", "leave", "not_in", "off"])
    late_minutes = serializers.IntegerField()
    check_in = serializers.DateTimeField(allow_null=True)
    check_out = serializers.DateTimeField(allow_null=True)
    leave = TeamLeaveSerializer(allow_null=True)


class TeamTodaySerializer(serializers.Serializer):
    counts = TeamCountsSerializer()
    people = TeamPersonSerializer(many=True)


class TargetSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=["ticket", "error"])
    id = serializers.IntegerField()


class FeedSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    event_type = serializers.CharField()
    title = serializers.CharField()
    actor = PersonSerializer(allow_null=True)
    created_at = serializers.DateTimeField()
    target = TargetSerializer(allow_null=True)


class AdminHomeSerializer(serializers.Serializer):
    open_errors = serializers.IntegerField(help_text="The whole company.")
    open_tickets = serializers.IntegerField()
    approvals = ApprovalsSerializer()
    team_today = TeamTodaySerializer()
    activity = FeedSerializer(many=True)


class HomeSerializer(serializers.Serializer):
    date = serializers.DateField(help_text="Today in India.")
    attendance = AttendanceSerializer()
    dsr_today = DsrTodaySerializer()
    dsr_nudge = serializers.BooleanField(help_text="The day is over and nothing is on the DSR.")
    week = WeekSerializer()
    my_tickets = TicketItemSerializer(many=True, help_text="Open and assigned to you, at most 5.")
    my_ticket_count = serializers.IntegerField()
    due_soon = TicketItemSerializer(many=True, help_text="Overdue or due within 7 days, at most 4.")
    leave_balances = LeaveBalanceSerializer(many=True)
    pending_leave = serializers.IntegerField()
    error_pulse = ErrorPulseSerializer()
    milestones = serializers.ListField(child=serializers.CharField(), help_text="Sentences worth showing this week.")
    admin = AdminHomeSerializer(allow_null=True, help_text="Owners and admins only, otherwise null.")
    quote = serializers.CharField(help_text="The same all day for one person.")
    greetings = serializers.DictField(child=serializers.ListField(child=serializers.CharField()),
                                      help_text="Lines for under the greeting, by time of day.")


class HomeQuoteSerializer(serializers.Serializer):
    quote = serializers.CharField()


def _approval(item):
    obj = item["obj"]
    detail = (f"{obj.policy.name} · {obj.span_label} · {obj.days_label}" if item["kind"] == "leave" else obj.reason)
    return {"kind": item["kind"], "id": obj.pk, "who": item["who"], "date": item["sort"], "detail": detail,
            "can_decide": item["can"]}


def _team_person(row):
    record, leave = row["record"], row["leave"]
    return {
        "id": row["user"].pk, "name": display_name(row["user"]), "state": row["state"], "late_minutes": row["late"],
        "check_in": record.check_in if record else None, "check_out": record.check_out if record else None,
        "leave": {"policy": leave.policy.name, "status": leave.status, "is_half_day": leave.is_half_day,
                  "start_date": leave.start_date, "end_date": leave.end_date} if leave else None,
    }


def _admin(data):
    board = data["team_board"]
    counts = {**board["counts"], "working": board["counts"]["in"], "done": board["counts"]["out"]}
    activity = data["activity"]
    for row in activity:  # `link` is set by the service for the live ticket and error rows only
        row.target = {"type": row.target_content_type, "id": row.target_object_id} if row.link else None
    return {
        "open_errors": data["team"]["open_errors"],
        "open_tickets": data["team"]["open_tickets"],
        "approvals": {"count": data["approvals"]["count"], "items": [_approval(i) for i in data["approvals"]["items"]]},
        "team_today": {"counts": counts, "people": [_team_person(r) for r in board["rows"]]},
        "activity": activity,
    }


class HomeView(CompanyAPIView):
    @extend_schema(responses={200: HomeSerializer, **ERRORS})
    def get(self, request):
        """Like opening the HTML Home, this may add a once-a-day reminder to the bell (DSR, overdue to-dos)."""
        data = get_personal_dashboard_data(request.user, request.company)
        todo_service.notify_overdue(request.user, request.company)
        attendance = data["attendance"]
        record = attendance["record"]
        pulse = data["error_pulse"]
        return Response(HomeSerializer({
            "date": timezone.localdate(),
            "attendance": {
                **attendance,
                "check_in": record.check_in if record else None,
                "check_out": record.check_out if record else None,
                "on_time_streak": kudos.on_time_streak(request.company, request.user),
            },
            "dsr_today": today_work(request.company, request.user, timezone.localdate()),
            "dsr_nudge": data["dsr_nudge"],
            "week": {"total": data["chart_week_total"], "target": data["chart_week_target"], "days": data["chart_week"]},
            "my_tickets": data["my_tickets"],
            "my_ticket_count": data["my_ticket_count"],
            "due_soon": data["due_soon"],
            "leave_balances": data["leave_balances"],
            "pending_leave": data["pending_leave"],
            "error_pulse": {**pulse, "daily": pulse["spark"]["counts"]},
            "milestones": kudos.milestones(request.company, request.user),
            "admin": _admin(data) if data["is_privileged"] else None,
            "quote": quotes.pick(seed=timezone.localdate().toordinal() + request.user.pk),
            "greetings": greetings.as_json_data()["lines"],
        }).data)


class QuoteView(CompanyAPIView):
    @extend_schema(operation_id="home_quote", parameters=[OpenApiParameter("current", str, description="Not this one.")],
                   responses={200: HomeQuoteSerializer, **ERRORS})
    def get(self, request):
        """"Show another line"."""
        return Response({"quote": quotes.pick(exclude=request.GET.get("current", ""))})
