"""A project's life: the board, one project's journey and plan, moving it, its log and Crunch items.

A project is a product. The rules are `apps.products.lifecycle`, shared with the HTML pages. Everyone who can open
the product can read; only the lead, the Pod, owners and admins can change it.
"""
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.core.ids import row_id
from apps.core.pagination import PAGE_SIZES, paginate
from apps.products import lifecycle as lc
from apps.products.access import accessible_products
from apps.products.models import CrunchItem, ProjectLogEntry
from apps.products.project_views import _card, _journey, _members, _people, board_cards
from apps.webapi.base import CompanyAPIView, require_admin
from apps.webapi.errors import ApiError
from apps.webapi.product_admin import _id, _product
from apps.webapi.tickets import ERRORS, MAX_ID, WRITE_ERRORS, PersonSerializer, _invalid, _page_info, _read


def _text(**kwargs):
    """A date or a number as the form sends it; the lifecycle rules read it and say what is wrong."""
    return serializers.CharField(required=False, allow_blank=True, allow_null=True, **kwargs)


class StageSerializer(serializers.Serializer):
    key = serializers.ChoiceField(choices=lc.STAGES)
    label = serializers.CharField()


class CrunchSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    feature = serializers.CharField()
    due = serializers.DateField(source="due_date")
    reason = serializers.CharField(allow_blank=True)
    done = serializers.BooleanField()
    done_at = serializers.DateTimeField(allow_null=True)
    state = serializers.SerializerMethodField(help_text="done, late, soon (within 3 days) or open.")

    def get_state(self, item) -> str:
        return lc.crunch_state(item)


class ProjectCardSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="product.pk", help_text="The product id.")
    name = serializers.CharField(source="product.name")
    stage = serializers.ChoiceField(choices=lc.STAGES)
    stage_label = serializers.CharField()
    days = serializers.IntegerField(help_text="Days in this phase.")
    late_days = serializers.IntegerField(help_text="Past the phase's planned end; 0 when on time.")
    lead = PersonSerializer(source="product.lead", allow_null=True)
    pod = PersonSerializer(many=True, help_text="The lead first.")
    phases = serializers.ListField(child=serializers.CharField(), source="enabled", help_text="The phases it uses.")
    start_date = serializers.DateField(source="product.start_date", allow_null=True)
    end_date = serializers.DateField(source="product.end_date", allow_null=True)
    crunch_open = serializers.IntegerField()
    next_crunch = CrunchSerializer(allow_null=True)


class BoardSerializer(serializers.Serializer):
    stages = StageSerializer(many=True, help_text="The columns, in order.")
    results = ProjectCardSerializer(many=True)
    can_add = serializers.BooleanField()


class NodeSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    state = serializers.ChoiceField(choices=["off", "now", "done", "next"])
    since = serializers.DateTimeField(allow_null=True)
    days = serializers.IntegerField(allow_null=True)
    planned_start = serializers.DateField(source="plan.start_date", allow_null=True, default=None)
    planned_end = serializers.DateField(source="plan.end_date", allow_null=True, default=None)
    planned_hours = serializers.FloatField(source="plan.planned_hours", allow_null=True, default=None)


class MentionNameSerializer(serializers.Serializer):
    username = serializers.CharField()
    name = serializers.CharField()


class LifecycleSerializer(ProjectCardSerializer):
    nodes = NodeSerializer(many=True)
    next_stage = serializers.CharField(allow_null=True)
    can_work = serializers.BooleanField(help_text="May move it, write in its log and change its plan.")
    mention_people = MentionNameSerializer(many=True, help_text="Who an @ in the log can name.")


class PhaseRowSerializer(serializers.Serializer):
    phase = serializers.ChoiceField(choices=lc.STAGES)
    start = serializers.DateField(source="start_date", allow_null=True)
    end = serializers.DateField(source="end_date", allow_null=True)
    hours = serializers.FloatField(source="planned_hours", allow_null=True)


class MemberRoleSerializer(PersonSerializer):
    role = serializers.CharField(source="pj_role", allow_blank=True)


class PlanSerializer(serializers.Serializer):
    start_date = serializers.DateField(allow_null=True)
    end_date = serializers.DateField(allow_null=True)
    tech_stack = serializers.ListField(child=serializers.CharField())
    srs = serializers.CharField(allow_blank=True)
    srs_updated_at = serializers.DateTimeField(allow_null=True)
    phases = serializers.ListField(child=serializers.CharField())
    schedule = PhaseRowSerializer(many=True)
    lead = PersonSerializer(allow_null=True)
    pod = PersonSerializer(many=True)
    can_work = serializers.BooleanField()
    presets = serializers.DictField(child=serializers.ListField(child=serializers.CharField()),
                                    help_text="Ready-made sets of phases.")
    members = MemberRoleSerializer(many=True, help_text="Who can be lead or on the Pod.")


class PhaseInputSerializer(serializers.Serializer):
    phase = serializers.ChoiceField(choices=lc.STAGES)
    start = _text(help_text="YYYY-MM-DD")
    end = _text(help_text="YYYY-MM-DD")
    hours = _text()


class PlanEditSerializer(serializers.Serializer):
    """On PATCH send only what changes. `schedule`, when sent, replaces the whole schedule."""
    start_date = _text()
    end_date = _text()
    tech_stack = serializers.ListField(child=serializers.CharField(max_length=60, allow_blank=True), required=False)
    srs = serializers.CharField(required=False, allow_blank=True, max_length=100000)
    phases = serializers.ListField(child=serializers.ChoiceField(choices=lc.STAGES), required=False)
    schedule = PhaseInputSerializer(many=True, required=False)
    lead_id = serializers.IntegerField(required=False, allow_null=True, max_value=MAX_ID)
    pod_ids = serializers.ListField(child=serializers.IntegerField(max_value=MAX_ID), required=False, max_length=200)


class CrunchAddSerializer(serializers.Serializer):
    feature = serializers.CharField(required=False, default="", allow_blank=True)
    due = serializers.CharField(required=False, default="", allow_blank=True, help_text="YYYY-MM-DD")
    reason = serializers.CharField(required=False, default="", allow_blank=True)


class ProjectAddSerializer(PlanEditSerializer):
    """A name alone is the board's quick add."""
    name = serializers.CharField(max_length=255)
    stage = serializers.ChoiceField(required=False, choices=lc.STAGES, help_text="Default: the first phase.")
    description = serializers.CharField(required=False, allow_blank=True, default="")
    crunch = CrunchAddSerializer(many=True, required=False)


class StageMoveSerializer(serializers.Serializer):
    to = serializers.CharField(required=False, default="", allow_blank=True)
    reason = serializers.CharField(required=False, default="", allow_blank=True, max_length=5000)


class LogEntrySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    kind = serializers.ChoiceField(choices=ProjectLogEntry.Kind.choices)
    kind_label = serializers.CharField(source="get_kind_display")
    author = PersonSerializer(allow_null=True)
    body = serializers.CharField(allow_blank=True)
    from_stage = serializers.CharField(allow_blank=True)
    to_stage = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()


class LogListSerializer(serializers.Serializer):
    results = LogEntrySerializer(many=True, help_text="Newest first.")
    can_work = serializers.BooleanField()
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class LogAddSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(required=False, default="update", choices=lc.WRITE_KINDS)
    body = serializers.CharField(required=False, default="", allow_blank=True, max_length=5000)


class CrunchListSerializer(serializers.Serializer):
    results = CrunchSerializer(many=True)
    can_work = serializers.BooleanField()


def _can_work(request, product):
    return lc.can_work(request.user, product, request.company_role)


def _require_work(request, product):
    if not _can_work(request, product):
        raise ApiError("forbidden", "Only the project lead, the Pod, owners and admins can change this project.", 403)


def _apply(rule, *args, **kwargs):
    """Run a lifecycle rule; what it refuses is a 400 with its sentence."""
    try:
        return rule(*args, **kwargs)
    except lc.LifecycleError as exc:
        raise ApiError("invalid", str(exc), 400)


def _team(request, data, product=None):
    """(lead, other members) from lead_id and pod_ids, keeping what was not sent."""
    lead_id = data.get("lead_id", product.lead_id if product else None)
    if "pod_ids" in data:
        ids = set(data["pod_ids"])
    else:
        ids = set(product.pod_members.values_list("user_id", flat=True)) if product else set()
    wanted = ids | ({lead_id} if lead_id is not None else set())
    users = {u.pk: u for u in _members(request).filter(pk__in=wanted)}
    for field, sent in (("lead_id", {data.get("lead_id")} - {None}), ("pod_ids", set(data.get("pod_ids", [])))):
        if sent - set(users):
            raise _invalid(field, "Choose people on the team.")
    return users.get(lead_id), [users[i] for i in ids if i in users and i != lead_id]


def _schedule(rows):
    return {row["phase"]: {"start": row.get("start"), "end": row.get("end"), "hours": row.get("hours")} for row in rows}


def _card_response(product, status=200):
    return Response(ProjectCardSerializer(_card(product, timezone.localdate())).data, status=status)


class BoardView(CompanyAPIView):
    @extend_schema(operation_id="projects_list", parameters=[
        OpenApiParameter("q", str, description="Part of the name."), OpenApiParameter("lead", str, description="A user id, or none."),
        OpenApiParameter("late", str, enum=["1"]), OpenApiParameter("crunch", str, enum=["1"])],
        responses={200: BoardSerializer, **ERRORS})
    def get(self, request):
        return Response(BoardSerializer({
            "stages": [{"key": k, "label": v} for k, v in lc.STAGES], "results": board_cards(request),
            "can_add": request.company_role in ("owner", "admin")}).data)

    @extend_schema(request=ProjectAddSerializer, responses={201: ProjectCardSerializer, **WRITE_ERRORS})
    def post(self, request):
        require_admin(request)
        data = _read(ProjectAddSerializer, request)
        lead, members = _team(request, data)
        product = _apply(
            lc.create_project, request.company, request.user, request.company_role, data["name"], stage=data.get("stage"),
            description=data["description"], start=data.get("start_date"), end=data.get("end_date"),
            tech_stack=data.get("tech_stack", []), srs=data.get("srs", ""), phases=data.get("phases"),
            schedule=_schedule(data.get("schedule", [])), lead=lead, members=members,
            crunch=[(c["feature"], c["due"], c["reason"]) for c in data.get("crunch", [])])
        return _card_response(product, status=201)


class LifecycleView(CompanyAPIView):
    @extend_schema(responses={200: LifecycleSerializer, **ERRORS})
    def get(self, request, pk):
        product = _product(request, pk)
        card = _card(product, timezone.localdate())
        return Response(LifecycleSerializer({
            **card, "nodes": _journey(card, product), "next_stage": lc.next_stage(product),
            "can_work": _can_work(request, product),
            "mention_people": [{"username": u.username, "name": u.get_full_name() or u.username}
                               for u in lc.taggable_users(product)]}).data)


class StageView(CompanyAPIView):
    @extend_schema(request=StageMoveSerializer, responses={200: ProjectCardSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        product = _product(request, pk)
        _require_work(request, product)
        data = _read(StageMoveSerializer, request)
        _apply(lc.move_stage, product, data["to"], data["reason"], request.user, request.company_role)
        return _card_response(product)


def _plan(request, product):
    people = _people(request)
    return Response(PlanSerializer({
        "start_date": product.start_date, "end_date": product.end_date, "tech_stack": product.tech_stack,
        "srs": product.srs, "srs_updated_at": product.srs_updated_at, "phases": lc.enabled_phases(product),
        "schedule": sorted(product.phase_plans.all(), key=lambda p: lc.KEYS.index(p.phase) if p.phase in lc.KEYS else 99),
        "lead": product.lead, "pod": lc.pod_users(product), "can_work": _can_work(request, product),
        "presets": lc.PRESETS, "members": people}).data)


class PlanView(CompanyAPIView):
    @extend_schema(responses={200: PlanSerializer, **ERRORS})
    def get(self, request, pk):
        return _plan(request, _product(request, pk))

    @extend_schema(request=PlanEditSerializer, responses={200: PlanSerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        product = _product(request, pk)
        _require_work(request, product)
        data = _read(PlanEditSerializer, request, partial=True)
        change_team = "lead_id" in data or "pod_ids" in data
        team = _team(request, data, product) if change_team else None
        if "schedule" in data:
            schedule = _schedule(data["schedule"])
        else:  # the rules replace the schedule, so what was not sent is passed back as it is
            schedule = {p.phase: {"start": p.start_date, "end": p.end_date, "hours": p.planned_hours}
                        for p in product.phase_plans.all()}
        with transaction.atomic():
            _apply(lc.save_plan, product, user=request.user, start=data.get("start_date", product.start_date),
                   end=data.get("end_date", product.end_date), tech_stack=data.get("tech_stack"), srs=data.get("srs"),
                   phases=data.get("phases"), schedule=schedule)
            if team:
                lc.set_team(product, *team, request.user)
        product.refresh_from_db()
        return _plan(request, product)


class LogView(CompanyAPIView):
    @extend_schema(operation_id="project_log_list", parameters=[
        OpenApiParameter("kind", str, enum=ProjectLogEntry.Kind.values), OpenApiParameter("who", int),
        OpenApiParameter("mine", str, enum=["1"], description="Only entries that mention you."),
        OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)],
        responses={200: LogListSerializer, **ERRORS})
    def get(self, request, pk):
        product = _product(request, pk)
        entries = product.log_entries.select_related("author")
        if request.GET.get("mine") == "1":
            entries = entries.filter(mentions=request.user)
        if request.GET.get("kind") in ProjectLogEntry.Kind.values:
            entries = entries.filter(kind=request.GET["kind"])
        who = row_id(request.GET.get("who", ""))
        if who:
            entries = entries.filter(author_id=who)
        page = paginate(request, entries)
        return Response(LogListSerializer(
            {"results": page.object_list, "can_work": _can_work(request, product), **_page_info(page)}).data)

    @extend_schema(request=LogAddSerializer, responses={201: LogEntrySerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        product = _product(request, pk)
        _require_work(request, product)
        data = _read(LogAddSerializer, request)
        entry = _apply(lc.add_entry, product, request.user, request.company_role, data["kind"], data["body"])
        return Response(LogEntrySerializer(entry).data, status=201)


class CrunchListView(CompanyAPIView):
    @extend_schema(operation_id="crunch_list", responses={200: CrunchListSerializer, **ERRORS})
    def get(self, request, pk):
        product = _product(request, pk)
        return Response(CrunchListSerializer(
            {"results": product.crunch_items.all(), "can_work": _can_work(request, product)}).data)

    @extend_schema(request=CrunchAddSerializer, responses={201: CrunchSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        product = _product(request, pk)
        _require_work(request, product)
        data = _read(CrunchAddSerializer, request)
        item = _apply(lc.add_crunch, product, request.user, request.company_role, data["feature"], data["due"], data["reason"])
        item.refresh_from_db()
        return Response(CrunchSerializer(item).data, status=201)


class CrunchDoneView(CompanyAPIView):
    @extend_schema(request=None, responses={200: CrunchSerializer, **ERRORS})
    def post(self, request, pk):
        item = get_object_or_404(CrunchItem.objects.select_related("product"), pk=_id(pk), company=request.company,
                                 product__in=accessible_products(request.user, request.company))
        _require_work(request, item.product)
        return Response(CrunchSerializer(_apply(lc.finish_crunch, item, request.user, request.company_role)).data)
