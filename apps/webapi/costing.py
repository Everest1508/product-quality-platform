"""Project cost estimates, for owners and admins only: they hold salaries typed in by hand.

All the maths is `apps.costing.service`, shared with the HTML pages. Nothing is read from payroll.
Only `quote/` is safe to show a client.
"""
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.costing import service
from apps.costing.models import INPUT_FIELDS, Estimate
from apps.webapi.base import CompanyAdminAPIView
from apps.webapi.errors import ApiError
from apps.webapi.tickets import ERRORS, MAX_ID, WRITE_ERRORS, _read

DEFAULTS = {"name": "", "client_name": "", "quote_date": None, "dedicated_days": "45", "client_days": "60",
            "rent_monthly": "", "ai_per_person_month": "", "margin_percent": "50", "margin_mode": "markup",
            "pitch_price": "", "actual_price": "", "people": [], "others": []}
MAX_ROWS = 200


def _money(**kwargs):
    # wide: the figures are bounded by service.num, but their products are far larger than any one input
    return serializers.DecimalField(max_digits=40, decimal_places=2, **kwargs)


def _text(max_length, **kwargs):
    return serializers.CharField(required=False, allow_blank=True, max_length=max_length, **kwargs)


class PersonRowSerializer(serializers.Serializer):
    name = _text(120, default="")
    role = _text(120, default="")
    salary = _text(40, default="0", help_text="Monthly.")
    time = _text(40, default="0")
    unit = serializers.ChoiceField(choices=["hours", "days"], required=False, default="hours")
    ai = serializers.BooleanField(required=False, default=True, help_text="Uses the AI tools cost.")


class OtherRowSerializer(serializers.Serializer):
    name = _text(120, default="")
    amount = _text(40, default="0")


class EstimateInputSerializer(serializers.Serializer):
    """What is typed. Numbers may be sent as numbers or text. On PATCH send only what changes (a row list whole)."""
    name = _text(200)
    client_name = _text(200)
    quote_date = serializers.DateField(required=False, allow_null=True, help_text="Default today.")
    dedicated_days = _text(40, help_text="Whole number, 0 to 36500. Default 45.")
    client_days = _text(40, help_text="Default 60.")
    rent_monthly = _text(20)
    ai_per_person_month = _text(20)
    margin_percent = _text(12, help_text="Default 50.")
    margin_mode = serializers.ChoiceField(choices=["markup", "margin"], required=False)
    pitch_price = _text(20)
    actual_price = _text(20, help_text="What the project was actually won for.")
    people = PersonRowSerializer(many=True, required=False, max_length=MAX_ROWS)
    others = OtherRowSerializer(many=True, required=False, max_length=MAX_ROWS)


class PersonResultSerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True)
    role = serializers.CharField(allow_blank=True)
    salary = serializers.CharField()
    time = serializers.CharField()
    unit = serializers.CharField()
    ai = serializers.BooleanField()
    rate = _money(help_text="Per hour.")
    hours = serializers.SerializerMethodField()
    cost = _money()

    def get_hours(self, row) -> str:
        return f"{row['hours']:f}"


class ExtraResultSerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True)
    amount = _money()


class ResultSerializer(serializers.Serializer):
    """Every figure worked out. `quoted` is the pitch price if typed, otherwise `price`."""
    months = serializers.SerializerMethodField()
    hours_per_month = serializers.SerializerMethodField()
    hours_per_day = serializers.SerializerMethodField()
    mode = serializers.CharField()
    people = PersonResultSerializer(many=True)
    others = ExtraResultSerializer(many=True)
    ai_heads = serializers.IntegerField()
    labour = _money()
    rent = _money()
    ai = _money()
    extra = _money()
    total = _money(help_text="Our cost.")
    price = _money(help_text="Cost plus the margin.")
    profit = _money()
    quoted = _money()
    quoted_profit = _money()
    quoted_margin = _money(help_text="Percent.")
    quoted_vs_price = _money()
    shown_profit = _money(help_text="On the actual price once typed, otherwise on the quote.")
    shown_margin = _money()
    has_pitch = serializers.BooleanField()
    has_actual = serializers.BooleanField()
    pitch = _money(required=False)
    pitch_profit = _money(required=False)
    pitch_margin = _money(required=False)
    actual = _money(required=False)
    actual_profit = _money(required=False)
    actual_margin = _money(required=False)
    actual_minus_quoted = _money(required=False)

    def get_months(self, r) -> str:
        return f"{r['months']:f}"

    def get_hours_per_month(self, r) -> str:
        return f"{r['hpm']:f}"

    def get_hours_per_day(self, r) -> str:
        return f"{r['hpd']:f}"


class EstimateSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    inputs = EstimateInputSerializer()
    result = ResultSerializer()
    updated_at = serializers.DateTimeField()


class EstimateRowSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="e.pk")
    name = serializers.CharField(source="e.name")
    client_name = serializers.CharField(source="e.client_name", allow_blank=True)
    quote_date = serializers.DateField(source="e.quote_date")
    cost = _money()
    price = _money(help_text="The quoted price.")
    profit = _money()
    margin = _money(help_text="Percent.")
    actual = _money(allow_null=True)
    actual_minus_quoted = _money(source="diff", allow_null=True)


class EstimateListSerializer(serializers.Serializer):
    results = EstimateRowSerializer(many=True, help_text="All of them, newest quote first.")


class QuoteLineSerializer(serializers.Serializer):
    label = serializers.CharField()
    qty = serializers.CharField(allow_blank=True)
    amount = _money()


class QuoteSerializer(serializers.Serializer):
    """Safe to show a client: no salaries, costs, rates or margin."""
    name = serializers.CharField()
    client_name = serializers.CharField(allow_blank=True)
    quote_date = serializers.DateField()
    lines = QuoteLineSerializer(many=True)
    price = _money()


def _estimate(request, pk):
    return get_object_or_404(Estimate, pk=pk if pk < MAX_ID else 0, company=request.company)


def _inputs(request, base):
    """`base` with the sent changes, cleaned the way the website form cleans it."""
    data = {**base, **_read(EstimateInputSerializer, request, partial=True)}
    data["name"], data["client_name"] = data["name"].strip(), data["client_name"].strip()
    data["quote_date"] = data["quote_date"] or timezone.localdate()
    data["people"], data["others"] = service.clean_rows(data["people"], data["others"])
    return data


def _check_saveable(data):
    problems = {field: [message] for field, message in service.day_problems(data).items()}
    if not data["name"]:
        problems["name"] = ["Give the estimate a project name."]
    if problems:
        raise ApiError("invalid", "Check the highlighted fields.", 400, problems)


def _store(estimate, data):
    for field in INPUT_FIELDS:
        setattr(estimate, field, data[field])
    estimate.save()
    return estimate


def _one(request, estimate, status=200):
    estimate.refresh_from_db()
    inputs = estimate.inputs()
    return Response(EstimateSerializer({
        "id": estimate.pk, "inputs": inputs, "result": service.for_company(request.company, inputs),
        "updated_at": estimate.updated_at,
    }).data, status=status)


class EstimateListView(CompanyAdminAPIView):
    @extend_schema(operation_id="costing_list", responses={200: EstimateListSerializer, **ERRORS})
    def get(self, request):
        rows = service.figures(request.company, Estimate.objects.filter(company=request.company))
        return Response(EstimateListSerializer({"results": rows}).data)

    @extend_schema(request=EstimateInputSerializer, responses={201: EstimateSerializer, **WRITE_ERRORS})
    def post(self, request):
        data = _inputs(request, DEFAULTS)
        _check_saveable(data)
        estimate = _store(Estimate(company=request.company, created_by=request.user), data)
        return _one(request, estimate, status=201)


class EstimateCalcView(CompanyAdminAPIView):
    @extend_schema(request=EstimateInputSerializer, responses={200: ResultSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Works the figures out without saving, for a live preview. Half-typed values count as 0."""
        return Response(ResultSerializer(service.for_company(request.company, _inputs(request, DEFAULTS))).data)


class EstimateDetailView(CompanyAdminAPIView):
    @extend_schema(responses={200: EstimateSerializer, **ERRORS})
    def get(self, request, pk):
        return _one(request, _estimate(request, pk))

    @extend_schema(request=EstimateInputSerializer, responses={200: EstimateSerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        estimate = _estimate(request, pk)
        data = _inputs(request, estimate.inputs())
        _check_saveable(data)
        return _one(request, _store(estimate, data))

    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        _estimate(request, pk).delete()
        return Response(status=204)


class EstimateDuplicateView(CompanyAdminAPIView):
    @extend_schema(request=None, responses={201: EstimateSerializer, **ERRORS})
    def post(self, request, pk):
        return _one(request, service.duplicate(_estimate(request, pk), request.user), status=201)


class EstimateQuoteView(CompanyAdminAPIView):
    @extend_schema(responses={200: QuoteSerializer, **ERRORS})
    def get(self, request, pk):
        estimate = _estimate(request, pk)
        lines, price = service.quote_lines(service.for_company(request.company, estimate.inputs()))
        return Response(QuoteSerializer({
            "name": estimate.name, "client_name": estimate.client_name, "quote_date": estimate.quote_date,
            "lines": lines, "price": price,
        }).data)
