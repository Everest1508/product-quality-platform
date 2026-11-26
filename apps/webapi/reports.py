"""The report library, for owners and admins: the same reports, rows and download files as the website."""
from django.contrib.auth import get_user_model
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.reports import exports
from apps.reports.registry import GROUPS, PERIODS, visible
from apps.reports.views import ROW_LIMIT, RunView, show
from apps.tickets.service import display_name
from apps.webapi.base import CompanyAdminAPIView
from apps.webapi.tickets import ERRORS, ChoiceOptionSerializer, NamedSerializer, PersonSerializer

EXPORTS = {"csv": exports.csv_file, "xlsx": exports.xlsx_file}


class ReportItemSerializer(serializers.Serializer):
    key = serializers.CharField()
    title = serializers.CharField()
    blurb = serializers.CharField(help_text="The question it answers.")
    group = serializers.CharField()
    filters = serializers.ListField(child=serializers.CharField(), help_text="Any of period, product, person.")


class ReportListSerializer(serializers.Serializer):
    reports = ReportItemSerializer(many=True)
    groups = ChoiceOptionSerializer(many=True)
    periods = ChoiceOptionSerializer(many=True)


class KpiSerializer(serializers.Serializer):
    label = serializers.CharField()
    value = serializers.CharField()


class ReportSerializer(ReportItemSerializer):
    start = serializers.DateField()
    end = serializers.DateField()
    period = serializers.CharField(allow_blank=True, help_text="The preset in use; blank for chosen dates.")
    columns = serializers.ListField(child=serializers.CharField())
    numeric_columns = serializers.ListField(child=serializers.IntegerField(), help_text="Positions to right-align.")
    rows = serializers.ListField(child=serializers.ListField(child=serializers.CharField()),
                                 help_text="Ready to show, formatted as on the website. At most `limit`.")
    total = serializers.IntegerField(help_text="Rows before the limit. A download has all of them.")
    limit = serializers.IntegerField()
    kpis = KpiSerializer(many=True)
    note = serializers.CharField(allow_blank=True)
    products = NamedSerializer(many=True, help_text="Choices; empty when the report has no product filter.")
    people = PersonSerializer(many=True, help_text="Choices; empty when the report has no person filter.")


def _item(report):
    return {"key": report.key, "title": report.title, "blurb": report.blurb, "group": report.group,
            "filters": list(report.filters)}


class ReportListView(CompanyAdminAPIView):
    @extend_schema(operation_id="reports_list", responses={200: ReportListSerializer, **ERRORS})
    def get(self, request):
        mine = sorted(visible(True), key=lambda r: r.title)
        used = {r.group for r in mine}
        return Response(ReportListSerializer({
            "reports": [_item(r) for r in mine],
            "groups": [{"value": k, "label": label} for k, label, _ in GROUPS if k in used],
            "periods": [{"value": k, "label": label} for k, label in PERIODS],
        }).data)


class ReportView(CompanyAdminAPIView):
    @extend_schema(
        parameters=[OpenApiParameter("period", str, enum=[k for k, _ in PERIODS], description="Default 30d."),
                    OpenApiParameter("start", str, description="YYYY-MM-DD, with end, instead of period."),
                    OpenApiParameter("end", str), OpenApiParameter("product", int), OpenApiParameter("person", int),
                    OpenApiParameter("export", str, enum=list(EXPORTS),
                                     description="Answers the file instead of JSON. Use a plain link.")],
        responses={200: ReportSerializer, **ERRORS})
    def get(self, request, key):
        report, ctx, preset = RunView().context(request, key)
        result = report.run(ctx)
        export = EXPORTS.get(request.GET.get("export"))
        if export:
            return export(report, ctx, result)
        shown = [[show(cell) for cell in row] for row in result.rows[:ROW_LIMIT]]
        return Response(ReportSerializer({
            **_item(report),
            "start": ctx.start, "end": ctx.end,
            "period": preset or ("" if request.GET.get("start") else "30d"),
            "columns": result.columns,
            "numeric_columns": sorted({i for row in shown for i, (_, number) in enumerate(row) if number}),
            "rows": [[text for text, _ in row] for row in shown],
            "total": len(result.rows), "limit": ROW_LIMIT,
            "kpis": [{"label": label, "value": value} for label, value in result.kpis],
            "note": result.note,
            "products": ctx.products.order_by("name") if "product" in report.filters else [],
            "people": (get_user_model().objects.filter(memberships__company=request.company).order_by("username")
                       if "person" in report.filters else []),
        }).data)
