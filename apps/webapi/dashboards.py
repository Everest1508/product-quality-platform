"""A product's dashboard, the summary report and the audit log. Figures are `apps.dashboards.service`, shared with the
HTML pages. The summary is the whole company's for owners and admins and your own activity for everyone else."""
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.core.pagination import PAGE_SIZES, paginate
from apps.dashboards.models import ActivityLog
from apps.dashboards.service import (AUDIT_CATEGORIES, AUDIT_PRESETS, audit_log, audit_stats, get_product_dashboard_data,
                                     get_summary_report, report_dates)
from apps.products.access import accessible_products
from apps.webapi.base import CompanyAdminAPIView, CompanyAPIView
from apps.webapi.tickets import (ERRORS, MAX_ID, ChoiceOptionSerializer, NamedSerializer, PersonSerializer, _options,
                                 _page_info)


class ActivityRowSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    event_type = serializers.CharField()
    title = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    actor = PersonSerializer(allow_null=True)
    created_at = serializers.DateTimeField()


class SeverityCountSerializer(serializers.Serializer):
    severity = serializers.CharField()
    count = serializers.IntegerField()


class StatusCountSerializer(serializers.Serializer):
    status = serializers.CharField()
    count = serializers.IntegerField()


class DateCountSerializer(serializers.Serializer):
    date = serializers.DateField()
    count = serializers.IntegerField()


class BurndownSerializer(serializers.Serializer):
    date = serializers.DateField()
    open = serializers.IntegerField()


class ScoreDaySerializer(serializers.Serializer):
    date = serializers.DateField()
    avg = serializers.FloatField(allow_null=True)


class ProductDashboardSerializer(serializers.Serializer):
    product = NamedSerializer()
    total_errors = serializers.IntegerField()
    open_errors = serializers.IntegerField()
    resolved_errors = serializers.IntegerField()
    errors_by_severity = SeverityCountSerializer(many=True)
    error_status_breakdown = StatusCountSerializer(many=True)
    errors_by_day = DateCountSerializer(many=True, help_text="The last 30 days.")
    total_tickets = serializers.IntegerField()
    open_tickets = serializers.IntegerField()
    tickets_by_status = StatusCountSerializer(many=True)
    ticket_burndown = BurndownSerializer(many=True, help_text="The last 30 days.")
    survey_count = serializers.IntegerField()
    total_responses = serializers.IntegerField()
    avg_score = serializers.FloatField(allow_null=True)
    csat_by_day = ScoreDaySerializer(many=True)
    uptime_percentage = serializers.FloatField()
    recent_activity = ActivityRowSerializer(many=True, help_text="The latest 10 about this product.")


class SummaryKpiSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    tone = serializers.CharField()
    value = serializers.IntegerField()
    before = serializers.IntegerField(help_text="In the period just before, of the same length.")
    pct = serializers.IntegerField(allow_null=True, help_text="Size of the change; null when before was 0.")
    dir = serializers.ChoiceField(choices=["up", "down", "flat"])


class ReportCountsSerializer(serializers.Serializer):
    tickets_created = serializers.IntegerField()
    tickets_resolved = serializers.IntegerField()
    errors_captured = serializers.IntegerField()
    errors_resolved = serializers.IntegerField()


class ReportProductSerializer(ReportCountsSerializer):
    product = NamedSerializer()
    feedback = serializers.IntegerField()


class ReportDaySerializer(ReportCountsSerializer):
    date = serializers.DateField()
    tickets_closed = serializers.IntegerField()
    feedback = serializers.IntegerField()
    total = serializers.IntegerField()


class SummarySerializer(ReportCountsSerializer):
    scope = serializers.ChoiceField(choices=["company", "mine"])
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    total_events = serializers.IntegerField()
    kpis = SummaryKpiSerializer(many=True)
    resolution_rate = serializers.IntegerField(allow_null=True)
    error_fix_rate = serializers.IntegerField(allow_null=True)
    by_type = serializers.DictField(child=serializers.IntegerField(), help_text="Events by type.")
    tickets_status_changed = serializers.IntegerField()
    tickets_closed = serializers.IntegerField()
    tickets_in_progress = serializers.IntegerField()
    tickets_assigned = serializers.IntegerField()
    errors_ignored = serializers.IntegerField()
    errors_investigated = serializers.IntegerField()
    feedback_received = serializers.IntegerField()
    survey_responses = serializers.IntegerField()
    members_joined = serializers.IntegerField()
    members_removed = serializers.IntegerField()
    products_created = serializers.IntegerField()
    rules_created = serializers.IntegerField()
    api_keys_created = serializers.IntegerField()
    products = ReportProductSerializer(many=True, source="product_rows")
    daily = ReportDaySerializer(many=True, help_text="Empty for ranges over 92 days.")
    recent = ActivityRowSerializer(many=True, help_text="The latest 25.")


class AuditStatsSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    today = serializers.IntegerField()
    actors = serializers.IntegerField()
    security = serializers.IntegerField()


class AuditSerializer(serializers.Serializer):
    results = ActivityRowSerializer(many=True)
    stats = AuditStatsSerializer(help_text="The whole company, whatever the filters.")
    members = PersonSerializer(many=True, help_text="Choices for actor.")
    event_types = ChoiceOptionSerializer(many=True, help_text="Choices for type.")
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class ProductDashboardView(CompanyAPIView):
    @extend_schema(operation_id="product_dashboard", responses={200: ProductDashboardSerializer, **ERRORS})
    def get(self, request, pk):
        product = get_object_or_404(accessible_products(request.user, request.company), pk=pk if pk < MAX_ID else 0)
        return Response(ProductDashboardSerializer(get_product_dashboard_data(request.company, product)).data)


class SummaryView(CompanyAPIView):
    @extend_schema(operation_id="summary_report", parameters=[
        OpenApiParameter("start_date", str, description="YYYY-MM-DD, default today."),
        OpenApiParameter("end_date", str, description="YYYY-MM-DD, default today. Kept between 2000 and a year ahead.")],
        responses={200: SummarySerializer, **ERRORS})
    def get(self, request):
        data = get_summary_report(request.company, *report_dates(request.GET), user=request.user)
        return Response(SummarySerializer(data).data)


class AuditView(CompanyAdminAPIView):
    @extend_schema(operation_id="audit_log", parameters=[
        OpenApiParameter("category", str, enum=AUDIT_CATEGORIES), OpenApiParameter("type", str),
        OpenApiParameter("actor", int), OpenApiParameter("preset", str, enum=list(AUDIT_PRESETS)),
        OpenApiParameter("from", str), OpenApiParameter("to", str), OpenApiParameter("q", str),
        OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)],
        responses={200: AuditSerializer, **ERRORS})
    def get(self, request):
        rows, _, _ = audit_log(request.company, request.GET)
        page = paginate(request, rows)
        members = get_user_model().objects.filter(memberships__company=request.company).order_by("username")
        return Response(AuditSerializer({
            "results": page.object_list, "stats": audit_stats(request.company), "members": members,
            "event_types": _options(ActivityLog.EventType.choices), **_page_info(page)}).data)
