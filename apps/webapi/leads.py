"""The sales pipeline and website form submissions. Owners and admins only.

Stage rules and every change come from `apps.leads.service`, shared with the HTML pages. The public address the
website's form posts to is `/api/v1/leads/<token>/` and is not part of this API.
"""
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.core.pagination import PAGE_SIZES, paginate
from apps.leads import service
from apps.leads.forms import NewLeadForm
from apps.leads.models import Lead, LeadLog
from apps.webapi.base import CompanyAdminAPIView
from apps.webapi.errors import ApiError
from apps.webapi.team import _check
from apps.webapi.tickets import (ERRORS, MAX_ID, WRITE_ERRORS, ChoiceOptionSerializer, NamedSerializer,
                                 PersonSerializer, _invalid, _options, _page_info, _read)

CONFLICT = {409: ERRORS[404]}


def _money(**kwargs):
    return serializers.DecimalField(max_digits=20, decimal_places=2, allow_null=True, **kwargs)


class LeadItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    full_name = serializers.CharField()
    email = serializers.CharField(allow_blank=True)
    phone = serializers.CharField(allow_blank=True)
    company_name = serializers.CharField(allow_blank=True)
    industry = serializers.CharField(allow_blank=True)
    need = serializers.CharField(allow_blank=True)
    details = serializers.CharField(help_text="Plain text, possibly typed by a stranger on the website.")
    is_submission = serializers.BooleanField(help_text="A website form post not yet made into a lead.")
    status = serializers.ChoiceField(choices=Lead.Status.choices)
    quoted_amount = _money()
    won_amount = _money()
    product = NamedSerializer(allow_null=True, help_text="The project made from this lead.")
    converted_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()


class LeadColumnSerializer(serializers.Serializer):
    value = serializers.CharField(source="key")
    label = serializers.CharField()
    count = serializers.SerializerMethodField()
    total = _money(help_text="Money in this column; only Quotation sent and Won have one.")

    def get_count(self, column) -> int:
        return len(column["leads"])


class LeadBoardSerializer(serializers.Serializer):
    columns = LeadColumnSerializer(many=True)
    leads = LeadItemSerializer(many=True, help_text="Every lead on the board, newest first. Group by status.")


class SubmissionListSerializer(serializers.Serializer):
    results = LeadItemSerializer(many=True, help_text="Every lead and form post, newest first.")
    webhook_url = serializers.CharField(help_text="Secret: where the website form posts to.")
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class WebhookSerializer(serializers.Serializer):
    webhook_url = serializers.CharField()


class LeadLogSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    kind = serializers.ChoiceField(choices=LeadLog.Kind.choices)
    title = serializers.CharField(allow_blank=True)
    text = serializers.CharField(allow_blank=True)
    from_status = serializers.CharField(allow_blank=True)
    to_status = serializers.CharField(allow_blank=True)
    amount = _money()
    author = PersonSerializer(allow_null=True)
    created_at = serializers.DateTimeField()


class LeadDetailSerializer(serializers.Serializer):
    lead = LeadItemSerializer()
    logs = LeadLogSerializer(many=True, help_text="Newest first.")
    log_kinds = ChoiceOptionSerializer(many=True, help_text="The kinds you can add.")


class LeadCreateSerializer(serializers.Serializer):
    full_name = serializers.CharField(required=False, default="", allow_blank=True)
    details = serializers.CharField(required=False, default="", allow_blank=True)
    company_name = serializers.CharField(required=False, default="", allow_blank=True)
    industry = serializers.CharField(required=False, default="", allow_blank=True)
    email = serializers.CharField(required=False, default="", allow_blank=True)
    phone = serializers.CharField(required=False, default="", allow_blank=True)


class LeadStatusRequestSerializer(serializers.Serializer):
    status = serializers.CharField()
    reason = serializers.CharField(required=False, default="", allow_blank=True, max_length=1000)
    amount = serializers.CharField(required=False, default="", allow_blank=True,
                                   help_text="Needed to move to quote_sent or won. Commas and ₹ are fine.")


class LeadLogRequestSerializer(serializers.Serializer):
    kind = serializers.CharField(required=False, default="note", help_text="Anything unknown is saved as a note.")
    title = serializers.CharField(required=False, default="", allow_blank=True, max_length=200)
    text = serializers.CharField(required=False, default="", allow_blank=True, max_length=2000)


def _lead(request, pk):
    return get_object_or_404(Lead.objects.select_related("product"), pk=pk if pk < MAX_ID else 0,
                             company=request.company)


def _conflict(problem):
    if problem:
        raise ApiError("conflict", problem, 409)


def _on_board(lead):
    if lead.is_submission:
        _conflict("This is still a form submission. Make it a lead first.")


def _item(lead, status=200):
    return Response(LeadItemSerializer(lead).data, status=status)


def _detail(lead):
    return Response(LeadDetailSerializer({
        "lead": lead, "logs": lead.logs.select_related("author"),
        "log_kinds": _options([c for c in LeadLog.Kind.choices if c[0] in service.LOGGABLE]),
    }).data)


def _webhook_url(request, hook):
    return request.build_absolute_uri(f"/api/v1/leads/{hook.token}/")


class LeadListView(CompanyAdminAPIView):
    @extend_schema(operation_id="leads_board", responses={200: LeadBoardSerializer, **ERRORS})
    def get(self, request):
        """The board. Opening it marks your new-lead notifications read."""
        service.clear_bell(request.user, request.company)
        columns, _ = service.pipeline(request.company)
        leads = Lead.objects.filter(company=request.company, is_submission=False).select_related("product")
        return Response(LeadBoardSerializer({"columns": columns, "leads": leads.order_by("-created_at")}).data)

    @extend_schema(request=LeadCreateSerializer, responses={201: LeadItemSerializer, **WRITE_ERRORS})
    def post(self, request):
        form = NewLeadForm(_read(LeadCreateSerializer, request))
        _check(form)
        return _item(service.add_by_hand(request.company, request.user, form.cleaned_data), status=201)


class SubmissionListView(CompanyAdminAPIView):
    @extend_schema(parameters=[OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)],
                   responses={200: SubmissionListSerializer, **ERRORS})
    def get(self, request):
        """Opening it marks your new-lead notifications read."""
        hook = service.webhook(request.company)
        leads = Lead.objects.filter(company=request.company).select_related("product").order_by("-created_at")
        page = paginate(request, leads)
        service.clear_bell(request.user, request.company)
        return Response(SubmissionListSerializer({
            "results": page.object_list, "webhook_url": _webhook_url(request, hook), **_page_info(page),
        }).data)


class WebhookRotateView(CompanyAdminAPIView):
    @extend_schema(request=None, responses={200: WebhookSerializer, **ERRORS})
    def post(self, request):
        """A new secret address. The website form stops working until it is given the new one."""
        hook = service.rotate_webhook(request.company)
        return Response(WebhookSerializer({"webhook_url": _webhook_url(request, hook)}).data)


class LeadDetailView(CompanyAdminAPIView):
    @extend_schema(responses={200: LeadDetailSerializer, **ERRORS})
    def get(self, request, pk):
        return _detail(_lead(request, pk))

    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        """The activity goes too. A project made from it stays."""
        service.delete_lead(_lead(request, pk), request.user)
        return Response(status=204)


class LeadLogView(CompanyAdminAPIView):
    @extend_schema(request=LeadLogRequestSerializer, responses={200: LeadDetailSerializer, **WRITE_ERRORS, **CONFLICT})
    def post(self, request, pk):
        lead = _lead(request, pk)
        _on_board(lead)
        data = _read(LeadLogRequestSerializer, request)
        if not service.log_entry(lead, request.user, data["kind"], data["title"], data["text"]):
            raise _invalid("title", "Write a title or some details first.")
        return _detail(lead)


class LeadStatusView(CompanyAdminAPIView):
    @extend_schema(request=LeadStatusRequestSerializer, responses={200: LeadItemSerializer, **WRITE_ERRORS, **CONFLICT})
    def post(self, request, pk):
        """Moves to a stage. A reason is always needed; quote_sent and won also need the amount."""
        lead = _lead(request, pk)
        _on_board(lead)
        data = _read(LeadStatusRequestSerializer, request)
        amount, reason = service.parse_amount(data["amount"]), data["reason"].strip()
        problem = service.move_problem(lead, data["status"], amount, reason)
        if problem:
            field, message = problem
            if field:
                raise _invalid(field, message)
            _conflict(message)
        service.set_status(lead, data["status"], request.user, amount, reason)
        return _item(lead)


class LeadConvertView(CompanyAdminAPIView):
    @extend_schema(request=None, responses={200: LeadItemSerializer, **ERRORS, **CONFLICT})
    def post(self, request, pk):
        """A won lead becomes a project, once."""
        lead = _lead(request, pk)
        _on_board(lead)
        _conflict(service.convert_problem(lead))
        service.convert(lead, request.user)
        return _item(lead)


class LeadPromoteView(CompanyAdminAPIView):
    @extend_schema(request=None, responses={200: LeadItemSerializer, **ERRORS, **CONFLICT})
    def post(self, request, pk):
        """A website form submission joins the board."""
        lead = _lead(request, pk)
        if not lead.is_submission:
            _conflict("This is already a lead.")
        service.promote(lead, request.user)
        return _item(lead)
