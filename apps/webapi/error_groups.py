"""Error groups: list, detail, occurrences, and the status, convert and delete actions.

List rules come from `apps.errors.queries` and changes from `apps.errors.service`, both shared with the HTML pages.
An occurrence's raw payloads are never sent: the HTML page does not show them either.
(Named error_groups because `errors.py` here is the API's error shape.)
"""
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.core.pagination import PAGE_SIZES, paginate
from apps.errors import queries, service, trends
from apps.errors.forms import ErrorCreateForm
from apps.errors.queries import linked_tickets
from apps.ingestion.models import ErrorGroup
from apps.notifications import reads
from apps.products.access import accessible_error_groups, require_error_group_access
from apps.webapi.base import CompanyAPIView
from apps.webapi.errors import ApiError
from apps.webapi.tickets import (ERRORS, MAX_ID, WRITE_ERRORS, NamedSerializer, TicketSavedSerializer, _page_info, _read,
                                 _saved)

OCCURRENCES_PAGE_SIZE = 50


class ErrorItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField()
    error_type = serializers.CharField(allow_blank=True)
    severity = serializers.ChoiceField(choices=ErrorGroup.SEVERITY_CHOICES)
    status = serializers.ChoiceField(choices=ErrorGroup.STATUS_CHOICES)
    product = NamedSerializer()
    occurrence_count = serializers.IntegerField()
    affected_user_count = serializers.IntegerField()
    first_seen = serializers.DateTimeField()
    last_seen = serializers.DateTimeField()
    is_unread = serializers.BooleanField()
    is_regression = serializers.BooleanField(help_text="It came back after being resolved, and is still open.")
    regression_count = serializers.IntegerField()
    new_in_release = serializers.BooleanField(help_text="First seen in the current release.")
    first_version = serializers.CharField(source="first_version_label", allow_blank=True)
    daily = serializers.ListField(child=serializers.IntegerField(),
                                  help_text="Occurrences per day, oldest first: 14 in lists, 30 on the detail.")
    rising = serializers.BooleanField(help_text="The last 3 days are well above the 3 before.")


class ErrorListSerializer(serializers.Serializer):
    results = ErrorItemSerializer(many=True)
    count = serializers.IntegerField()
    open_count = serializers.IntegerField(help_text="Of those, the ones not resolved or ignored.")
    regressed_count = serializers.IntegerField(help_text="Matching the other filters, whether or not regressed=1.")
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class LinkedTicketSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    key = serializers.CharField()
    title = serializers.CharField()
    status = serializers.CharField()


class VersionCountSerializer(serializers.Serializer):
    version = serializers.CharField()
    count = serializers.IntegerField()


class ErrorDetailSerializer(ErrorItemSerializer):
    fingerprint = serializers.CharField()
    by_version = VersionCountSerializer(many=True, help_text="The last 30 days, per release.")
    linked_tickets = LinkedTicketSerializer(many=True, help_text="Only ones the person can open.")


class OccurrenceSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    created_at = serializers.DateTimeField()
    environment = serializers.CharField(allow_blank=True)
    version = serializers.CharField(source="version.version_string", default=None, allow_null=True)
    user_ref = serializers.CharField(allow_blank=True)
    page_url = serializers.CharField(source="page", allow_blank=True, help_text="Where in the app it happened.")
    device = serializers.CharField(allow_blank=True)
    os = serializers.CharField(allow_blank=True)
    browser = serializers.CharField(allow_blank=True)
    stacktrace = serializers.CharField(allow_blank=True, help_text="Plain text. Never render as HTML.")


class OccurrenceListSerializer(serializers.Serializer):
    results = OccurrenceSerializer(many=True)
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class ErrorStatusRequestSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=ErrorGroup.STATUS_CHOICES)


def _group(request, pk):
    """The error group, or 404 when it is another company's or in a product this person cannot open."""
    group = get_object_or_404(ErrorGroup.objects.select_related("product"),
                              pk=pk if pk < MAX_ID else 0, company=request.company)
    require_error_group_access(request, group)
    return group


def _items(request, groups):
    """Attach the sparkline, release flags and read state the serializer needs."""
    groups = reads.flag(trends.attach_trends(groups), request.user, "error")
    for g in groups:
        g.daily, g.rising = g.trend["counts"], g.trend["rising"]
    return groups


def _saved_group(request, group, status=200):
    group = ErrorGroup.objects.select_related("product").get(pk=group.pk)
    return Response(ErrorItemSerializer(_items(request, [group])[0]).data, status=status)


class ErrorAddSerializer(serializers.Serializer):
    product_id = serializers.IntegerField(max_value=MAX_ID)
    title = serializers.CharField(required=False, default="", allow_blank=True)
    error_type = serializers.CharField(required=False, default="", allow_blank=True)
    severity = serializers.CharField(required=False, default="medium")
    environment = serializers.CharField(required=False, default="production")
    stacktrace = serializers.CharField(required=False, default="", allow_blank=True, max_length=100000)
    page = serializers.CharField(required=False, default="", allow_blank=True, help_text="Where it happened.")


class ErrorListView(CompanyAPIView):
    @extend_schema(
        operation_id="errors_list",
        parameters=[OpenApiParameter("q", str, description="Part of the title."),
                    OpenApiParameter("status", str, enum=[v for v, _ in ErrorGroup.STATUS_CHOICES]),
                    OpenApiParameter("severity", str, enum=[v for v, _ in ErrorGroup.SEVERITY_CHOICES]),
                    OpenApiParameter("product", int),
                    OpenApiParameter("regressed", str, description="1 for errors that came back."),
                    OpenApiParameter("sort", str, description="Default -last_seen.",
                                     enum=[s for k in queries.SORT_KEYS for s in (k, "-" + k)]),
                    OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)],
        responses={200: ErrorListSerializer, **ERRORS})
    def get(self, request):
        qs = accessible_error_groups(request.user, request.company).select_related("product")
        qs = queries.apply_error_filters(request, queries.filter_product(request, qs))
        regressed_count = qs.filter(regression_count__gt=0).count()
        if request.GET.get("regressed") == "1":
            qs = qs.filter(regression_count__gt=0)
        qs = queries.sort_errors(request, qs)
        page = paginate(request, qs)
        return Response(ErrorListSerializer({
            "results": _items(request, page.object_list),
            "open_count": qs.exclude(status__in=queries.OPEN_EXCLUDED).count(),
            "regressed_count": regressed_count,
            **_page_info(page),
        }).data)

    @extend_schema(request=ErrorAddSerializer, responses={201: ErrorItemSerializer, 200: ErrorItemSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Record an error by hand. The same title, type and stack trace joins the existing group and answers 200."""
        data = _read(ErrorAddSerializer, request)
        form = ErrorCreateForm({**data, "product": data["product_id"]}, company=request.company, user=request.user)
        if not form.is_valid():
            fields = {("product_id" if k == "product" else k): [str(x) for x in v] for k, v in form.errors.items()}
            raise ApiError("invalid", "Check the highlighted fields.", 400, fields)
        group = form.save(company=request.company, user=request.user)
        return _saved_group(request, group, status=201 if group.occurrence_count == 1 else 200)


class ErrorDetailView(CompanyAPIView):
    @extend_schema(responses={200: ErrorDetailSerializer, **ERRORS})
    def get(self, request, pk):
        group = _group(request, pk)
        reads.mark(request.user, "error", group)  # opening an error reads it, as on the HTML page
        _items(request, [group])
        trend = trends.detail_trend(group)
        group.daily = [bar["count"] for bar in trend["bars"]]
        group.by_version = trend["by_version"]
        group.linked_tickets = linked_tickets(request, group)
        return Response(ErrorDetailSerializer(group).data)

    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        group = _group(request, pk)
        if request.company_role not in ("owner", "admin"):
            raise ApiError("forbidden", "Only owners and admins can delete errors.", 403)
        service.delete(group, request.company, request.user)
        return Response(status=204)


class ErrorOccurrencesView(CompanyAPIView):
    @extend_schema(
        parameters=[OpenApiParameter("page", int),
                    OpenApiParameter("per_page", int, enum=PAGE_SIZES, description="Default 50.")],
        responses={200: OccurrenceListSerializer, **ERRORS})
    def get(self, request, pk):
        group = _group(request, pk)
        rows = group.occurrences.select_related("version").defer("raw_data", "request_payload")
        page = paginate(request, rows.order_by("-created_at", "-id"), default=OCCURRENCES_PAGE_SIZE)
        return Response(OccurrenceListSerializer({"results": page.object_list, **_page_info(page)}).data)


class ErrorStatusView(CompanyAPIView):
    @extend_schema(request=ErrorStatusRequestSerializer, responses={200: ErrorItemSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        group = _group(request, pk)
        status = request.data.get("status") if isinstance(request.data, dict) else None
        if not isinstance(status, str) or status not in dict(ErrorGroup.STATUS_CHOICES):
            message = "That is not a valid status."
            raise ApiError("invalid_status", message, 400, {"status": [message]})
        if status != group.status:  # a repeated request writes no second history row
            service.change_status(group, request.company, request.user, status)
        return _saved_group(request, group)


class _ActionView(CompanyAPIView):
    action = status = None

    @extend_schema(request=None, responses={200: ErrorItemSerializer, **ERRORS})
    def post(self, request, pk):
        group = _group(request, pk)
        if group.status != self.status:
            getattr(service, self.action)(group, request.company, request.user)
        return _saved_group(request, group)


class ErrorResolveView(_ActionView):
    action, status = "resolve", "resolved"


class ErrorIgnoreView(_ActionView):
    action, status = "ignore", "ignored"


class ErrorConvertView(CompanyAPIView):
    @extend_schema(request=None, responses={201: TicketSavedSerializer, **ERRORS})
    def post(self, request, pk):
        """Makes a new ticket every time, as the HTML button does. Do not retry it automatically."""
        group = _group(request, pk)
        return _saved(service.convert_to_ticket(group, request.company, request.user), status=201)
