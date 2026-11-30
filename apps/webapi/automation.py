"""Auto-ticket rules for the products you can open. A rule with no product covers every product: owners and admins only.

Field rules are the website's form, changes `apps.automation.service`, access `accessible_rules`, all shared.
Rules run from the `evaluate_rules` job, not when they are saved.
"""
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.automation import service
from apps.automation.forms import AutoTicketRuleForm
from apps.automation.models import AutoTicketLog, AutoTicketRule
from apps.core.pagination import PAGE_SIZES, paginate
from apps.products.access import accessible_rules, accessible_tickets
from apps.webapi.base import CompanyAPIView
from apps.webapi.team import _check
from apps.webapi.tickets import (ERRORS, MAX_ID, WRITE_ERRORS, NamedSerializer, PersonSerializer, _page_info,
                                 _read)

FIELDS = ("name", "trigger_type", "severity", "threshold_count", "window_minutes", "action", "is_active")


class RuleSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    product = NamedSerializer(allow_null=True, help_text="Null: every product.")
    trigger_type = serializers.ChoiceField(choices=AutoTicketRule.TriggerType.choices)
    severity = serializers.CharField(allow_blank=True, help_text="Blank: any severity.")
    threshold_count = serializers.IntegerField()
    window_minutes = serializers.IntegerField()
    action = serializers.ChoiceField(choices=AutoTicketRule.ActionType.choices)
    assign_to = PersonSerializer(allow_null=True)
    is_active = serializers.BooleanField()
    last_triggered_at = serializers.DateTimeField(allow_null=True)
    trigger_count = serializers.IntegerField()
    created_at = serializers.DateTimeField()


class RuleTicketSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    key = serializers.CharField()
    title = serializers.CharField()


class RuleLogSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    rule = NamedSerializer()
    ticket = RuleTicketSerializer(allow_null=True, help_text="Null if none was made or you cannot open it.")
    matched_count = serializers.IntegerField()
    action_taken = serializers.CharField()
    created_at = serializers.DateTimeField()


class RuleListSerializer(serializers.Serializer):
    results = RuleSerializer(many=True)
    recent_logs = RuleLogSerializer(many=True, help_text="The last 10 times your rules fired.")
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class RuleRequestSerializer(serializers.Serializer):
    """On PATCH send only what changes."""
    name = serializers.CharField(required=False, default="", allow_blank=True)
    product = serializers.IntegerField(required=False, default=None, allow_null=True, max_value=MAX_ID)
    trigger_type = serializers.CharField(required=False, default="error_threshold")
    severity = serializers.CharField(required=False, default="", allow_blank=True)
    threshold_count = serializers.IntegerField(required=False, default=10)
    window_minutes = serializers.IntegerField(required=False, default=60, help_text="1 to 525600.")
    action = serializers.CharField(required=False, default="create_ticket")
    assign_to = serializers.IntegerField(required=False, default=None, allow_null=True, max_value=MAX_ID,
                                         help_text="A user_id from team/.")
    is_active = serializers.BooleanField(required=False, default=True)


class RuleActiveSerializer(serializers.Serializer):
    is_active = serializers.BooleanField()


def _rules(request):
    return accessible_rules(request.user, request.company).select_related("product", "assign_to")


def _rule(request, pk):
    return get_object_or_404(_rules(request), pk=pk if pk < MAX_ID else 0)


def _one(rule, status=200):
    return Response(RuleSerializer(rule).data, status=status)


def _save(request, data, instance=None):
    form = AutoTicketRuleForm(data, instance=instance, company=request.company, user=request.user)
    _check(form)
    return service.save_rule(form, request.company, request.user)


class RuleListView(CompanyAPIView):
    @extend_schema(
        operation_id="automation_rules_list",
        parameters=[OpenApiParameter("product", int, description="One product's only."),
                    OpenApiParameter("q", str),
                    OpenApiParameter("trigger", str, enum=AutoTicketRule.TriggerType.values),
                    OpenApiParameter("active", str, enum=["1", "0"]),
                    OpenApiParameter("sort", str, enum=list(service.SORT_MAP), description="Default -created."),
                    OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)],
        responses={200: RuleListSerializer, **ERRORS})
    def get(self, request):
        page = paginate(request, service.filter_rules(request, _rules(request)))
        logs = list(AutoTicketLog.objects.filter(rule__in=accessible_rules(request.user, request.company))
                    .select_related("rule", "ticket__product")[:10])
        # A ticket can be moved to another product after the rule made it.
        visible = set(accessible_tickets(request.user, request.company)
                      .filter(pk__in=[log.ticket_id for log in logs if log.ticket_id]).values_list("pk", flat=True))
        return Response(RuleListSerializer({
            "results": page.object_list,
            "recent_logs": [{
                "id": log.pk, "rule": log.rule, "ticket": log.ticket if log.ticket_id in visible else None,
                "matched_count": log.matched_count, "action_taken": log.action_taken, "created_at": log.created_at,
            } for log in logs],
            **_page_info(page),
        }).data)

    @extend_schema(request=RuleRequestSerializer, responses={201: RuleSerializer, **WRITE_ERRORS})
    def post(self, request):
        return _one(_save(request, _read(RuleRequestSerializer, request)), status=201)


class RuleDetailView(CompanyAPIView):
    @extend_schema(responses={200: RuleSerializer, **ERRORS})
    def get(self, request, pk):
        return _one(_rule(request, pk))

    @extend_schema(request=RuleRequestSerializer, responses={200: RuleSerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        rule = _rule(request, pk)
        changes = _read(RuleRequestSerializer, request, partial=True)
        if not changes:
            return _one(rule)
        # The form saves every field, so start from what is there now.
        current = {**{f: getattr(rule, f) for f in FIELDS}, "product": rule.product_id, "assign_to": rule.assign_to_id}
        _save(request, {**current, **changes}, instance=rule)
        return _one(_rule(request, pk))

    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        service.delete_rule(_rule(request, pk), request.user)
        return Response(status=204)


class RuleToggleView(CompanyAPIView):
    @extend_schema(request=RuleActiveSerializer, responses={200: RuleSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        """Sets on or off (not a flip)."""
        rule = _rule(request, pk)
        active = _read(RuleActiveSerializer, request)["is_active"]
        if active != rule.is_active:
            service.set_active(rule, active, request.user)
        return _one(rule)
