"""Surveys, their answers, and the customer success summary, for the products you can open.

Rules come from `apps.feedback.service` and `accessible_surveys`, shared with the HTML pages.
The public page where customers answer stays on the website (`public_url`).
"""
from django.db.models import Count
from django.shortcuts import get_object_or_404
from django.urls import reverse
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.core.pagination import PAGE_SIZES, paginate
from apps.feedback import service
from apps.feedback.forms import SurveyCreateForm
from apps.feedback.models import SentimentRecord, Survey
from apps.products.access import accessible_surveys
from apps.webapi.base import CompanyAPIView
from apps.webapi.team import _check
from apps.webapi.tickets import (ERRORS, MAX_ID, WRITE_ERRORS, NamedSerializer, PersonSerializer, _page_info,
                                 _read)


class SurveySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    survey_type = serializers.ChoiceField(choices=Survey.SurveyType.choices)
    status = serializers.ChoiceField(choices=Survey.Status.choices)
    product = NamedSerializer()
    created_by = PersonSerializer(allow_null=True)
    created_at = serializers.DateTimeField()
    response_count = serializers.IntegerField()
    public_url = serializers.SerializerMethodField(help_text="The page customers answer on; null unless active.")

    def get_public_url(self, survey) -> str | None:
        if survey.status != Survey.Status.ACTIVE:
            return None
        return self.context["request"].build_absolute_uri(reverse("feedback:public_survey", args=[survey.pk]))


class SurveyListSerializer(serializers.Serializer):
    results = SurveySerializer(many=True)
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class AnswerSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    score = serializers.IntegerField()
    score_label = serializers.CharField(help_text="Such as Promoter, Satisfied or Difficult.")
    comment = serializers.CharField(allow_blank=True, help_text="Plain text typed by the public.")
    contact_name = serializers.CharField(allow_blank=True)
    contact_email = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()


class ScoreCountSerializer(serializers.Serializer):
    score = serializers.IntegerField()
    count = serializers.IntegerField()


class SurveyDetailSerializer(serializers.Serializer):
    survey = SurveySerializer()
    average = serializers.FloatField(allow_null=True)
    nps = serializers.IntegerField(allow_null=True, help_text="-100 to 100; null unless an NPS survey with answers.")
    distribution = ScoreCountSerializer(many=True, help_text="Every score on this survey's scale.")
    responses = AnswerSerializer(many=True, help_text="The newest 50.")


class SurveyCreateRequestSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, default="", allow_blank=True)
    description = serializers.CharField(required=False, default="", allow_blank=True)
    survey_type = serializers.CharField(required=False, default="nps")
    status = serializers.CharField(required=False, default="draft")
    product = serializers.IntegerField(max_value=MAX_ID)


class SurveyStatusRequestSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=Survey.Status.choices)


class HubProductSerializer(serializers.Serializer):
    product = NamedSerializer()
    survey_count = serializers.IntegerField()
    response_count = serializers.IntegerField()
    average = serializers.FloatField(source="avg_score", allow_null=True)


class SentimentPointSerializer(serializers.Serializer):
    date = serializers.DateField(source="recorded_at")
    score = serializers.FloatField(help_text="-1 to 1.")
    source = serializers.CharField()


class SentimentSerializer(serializers.Serializer):
    product = NamedSerializer()
    records = SentimentPointSerializer(many=True, help_text="Newest first, at most 30.")


class HubSerializer(serializers.Serializer):
    products = HubProductSerializer(many=True)
    total_responses = serializers.IntegerField()
    average = serializers.FloatField(allow_null=True)
    active_surveys = SurveySerializer(many=True)
    sentiment = SentimentSerializer(many=True)


def _surveys(request):
    return accessible_surveys(request.user, request.company).select_related("product", "created_by")


def _survey(request, pk):
    return get_object_or_404(_surveys(request), pk=pk if pk < MAX_ID else 0)


def _one(request, survey, status=200):
    return Response(SurveySerializer(survey, context={"request": request}).data, status=status)


class SurveyListView(CompanyAPIView):
    @extend_schema(
        operation_id="feedback_list",
        parameters=[OpenApiParameter("product", int, description="One product's only."),
                    OpenApiParameter("q", str), OpenApiParameter("status", str, enum=Survey.Status.values),
                    OpenApiParameter("type", str, enum=Survey.SurveyType.values),
                    OpenApiParameter("sort", str, enum=list(service.SORT_MAP), description="Default -created."),
                    OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)],
        responses={200: SurveyListSerializer, **ERRORS})
    def get(self, request):
        page = paginate(request, service.sort_surveys(request, service.filter_surveys(request, _surveys(request))))
        return Response(SurveyListSerializer({"results": page.object_list, **_page_info(page)},
                                             context={"request": request}).data)

    @extend_schema(request=SurveyCreateRequestSerializer, responses={201: SurveySerializer, **WRITE_ERRORS})
    def post(self, request):
        form = SurveyCreateForm(_read(SurveyCreateRequestSerializer, request), company=request.company,
                                user=request.user)
        _check(form)
        return _one(request, service.create_survey(form, request.company, request.user), status=201)


class SurveyDetailView(CompanyAPIView):
    @extend_schema(responses={200: SurveyDetailSerializer, **ERRORS})
    def get(self, request, pk):
        survey = _survey(request, pk)
        data = service.results(survey)
        answers = list(data["responses"])
        for answer in answers:
            answer.score_label = survey.score_label(answer.score)
        return Response(SurveyDetailSerializer({
            "survey": survey, "average": data["avg_score"], "nps": data["nps_score"],
            "distribution": [{"score": s, "count": n} for s, n in data["response_distribution"].items()],
            "responses": answers,
        }, context={"request": request}).data)

    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        """The answers are deleted with it."""
        service.delete_survey(_survey(request, pk), request.user)
        return Response(status=204)


class SurveyStatusView(CompanyAPIView):
    @extend_schema(request=SurveyStatusRequestSerializer, responses={200: SurveySerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        survey = _survey(request, pk)
        status = _read(SurveyStatusRequestSerializer, request)["status"]
        if status != survey.status:
            service.set_status(survey, status, request.user)
        return _one(request, survey)


class HubView(CompanyAPIView):
    @extend_schema(responses={200: HubSerializer, **ERRORS})
    def get(self, request):
        totals = service.hub_totals(request.user, request.company)
        records = SentimentRecord.objects.filter(company=request.company, product__in=totals["products"])
        by_product = {}
        for record in records.select_related("product").order_by("-recorded_at", "-pk"):
            entry = by_product.setdefault(record.product_id, {"product": record.product, "records": []})
            if len(entry["records"]) < 30:
                entry["records"].append(record)
        active = totals["surveys"].filter(status=Survey.Status.ACTIVE).select_related("created_by")
        return Response(HubSerializer({
            "products": totals["product_stats"], "total_responses": totals["total_responses"],
            "average": totals["avg_all"], "active_surveys": active.annotate(answers=Count("responses")),
            "sentiment": list(by_product.values()),
        }, context={"request": request}).data)
