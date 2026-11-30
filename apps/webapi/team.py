"""Team: everyone can see who is on it; only owners and admins add, change or remove people.

Field rules are the website's own forms and the other rules are `apps.accounts.team`, both shared with the HTML pages.
Email and Discord ids go only to owners, admins and the person themselves.
"""
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.accounts import team
from apps.accounts.forms import TeamCreateMemberForm, TeamEditForm
from apps.accounts.models import Membership
from apps.accounts.overview import member_overview
from apps.core.pagination import PAGE_SIZES, paginate
from apps.tickets.service import display_name
from apps.webapi.base import CompanyAPIView, require_admin
from apps.webapi.errors import ApiError
from apps.webapi.tickets import ERRORS, MAX_ID, WRITE_ERRORS, TicketItemSerializer, _page_info, _read

USER_FIELDS = ("first_name", "last_name", "email", "discord_id")
MEMBER_FIELDS = ("role", "is_leave_approver", "late_exempt")


class MemberSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="The membership id: use it in team/ paths.")
    user_id = serializers.IntegerField(help_text="Use it for tickets' assignees.")
    username = serializers.CharField()
    name = serializers.CharField()
    first_name = serializers.CharField(allow_blank=True)
    last_name = serializers.CharField(allow_blank=True)
    email = serializers.CharField(allow_null=True, help_text="Null unless you are an owner, admin or this person.")
    discord_id = serializers.CharField(allow_null=True, allow_blank=True, help_text="As email.")
    role = serializers.ChoiceField(choices=Membership.Role.choices)
    is_leave_approver = serializers.BooleanField()
    late_exempt = serializers.BooleanField(help_text="Never marked late.")
    joined_at = serializers.DateTimeField()
    is_you = serializers.BooleanField()
    can_edit = serializers.BooleanField()
    can_remove = serializers.BooleanField()


class MemberListSerializer(serializers.Serializer):
    results = MemberSerializer(many=True)
    role_counts = serializers.DictField(child=serializers.IntegerField(), help_text="The whole team, by role.")
    can_manage = serializers.BooleanField(help_text="Whether you may add people.")
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class MemberPageSerializer(serializers.Serializer):
    member = MemberSerializer()
    open_count = serializers.IntegerField(help_text="Their open tickets that you can open.")
    resolved_30d = serializers.IntegerField()
    tickets = TicketItemSerializer(many=True, help_text="At most 10 of the open ones.")
    on_time_streak = serializers.IntegerField()
    milestones = serializers.ListField(child=serializers.CharField())


class MemberEditSerializer(serializers.Serializer):
    """Send only what changes."""
    first_name = serializers.CharField(required=False, allow_blank=True)
    last_name = serializers.CharField(required=False, allow_blank=True)
    email = serializers.CharField(required=False)
    discord_id = serializers.CharField(required=False, allow_blank=True)
    role = serializers.CharField(required=False, help_text="admin, developer, support or viewer.")
    is_leave_approver = serializers.BooleanField(required=False)
    late_exempt = serializers.BooleanField(required=False)


class MemberAddSerializer(serializers.Serializer):
    username = serializers.CharField(required=False, default="")
    email = serializers.CharField(required=False, default="")
    password = serializers.CharField(required=False, default="", write_only=True)
    first_name = serializers.CharField(required=False, allow_blank=True, default="")
    last_name = serializers.CharField(required=False, allow_blank=True, default="")
    role = serializers.CharField(required=False, default="developer",
                                 help_text="admin, developer, support or viewer.")


def _check(form):
    """The website form's own answer, in this API's error shape."""
    if not form.is_valid():
        fields = {name: [str(e) for e in errors] for name, errors in form.errors.items()}
        raise ApiError("invalid", "Check the highlighted fields.", 400, fields)


def _member(request, membership):
    user = membership.user
    admin = request.company_role in ("owner", "admin")
    private = admin or user.pk == request.user.pk
    return {
        "id": membership.pk, "user_id": user.pk, "username": user.username, "name": display_name(user),
        "first_name": user.first_name, "last_name": user.last_name,
        "email": user.email if private else None, "discord_id": user.discord_id if private else None,
        "role": membership.role, "is_leave_approver": membership.is_leave_approver,
        "late_exempt": membership.late_exempt, "joined_at": membership.created_at,
        "is_you": user.pk == request.user.pk,
        "can_edit": admin and not team.edit_problem(membership),
        "can_remove": admin and not team.remove_problem(membership, request.user),
    }


def _saved(request, membership, status=200):
    return Response(MemberSerializer(_member(request, membership)).data, status=status)


def _membership(request, pk):
    return get_object_or_404(Membership.objects.select_related("user"),
                             pk=pk if pk < MAX_ID else 0, company=request.company)


def _refuse(problem):
    if problem:
        raise ApiError("forbidden", problem, 403)


class TeamListView(CompanyAPIView):
    @extend_schema(
        operation_id="team_list",
        parameters=[OpenApiParameter("q", str, description="Name or username; owners and admins can search email."),
                    OpenApiParameter("role", str, enum=Membership.Role.values),
                    OpenApiParameter("sort", str, description="Default -role (owner first).",
                                     enum=[s for k in team.SORT_KEYS for s in (k, "-" + k)]),
                    OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)],
        responses={200: MemberListSerializer, **ERRORS})
    def get(self, request):
        admin = request.company_role in ("owner", "admin")
        qs = Membership.objects.filter(company=request.company).select_related("user")
        page = paginate(request, team.sort_members(request, team.filter_members(request, qs, search_email=admin)))
        return Response(MemberListSerializer({
            "results": [_member(request, m) for m in page.object_list],
            "role_counts": team.role_counts(request.company),
            "can_manage": admin,
            **_page_info(page),
        }).data)

    @extend_schema(request=MemberAddSerializer, responses={201: MemberSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Owners and admins. The person can sign in straight away with this password."""
        require_admin(request)
        form = TeamCreateMemberForm(_read(MemberAddSerializer, request), company=request.company)
        _check(form)
        return _saved(request, team.add_member(form, request.company, request.user), status=201)


class TeamMemberView(CompanyAPIView):
    @extend_schema(responses={200: MemberPageSerializer, **ERRORS})
    def get(self, request, pk):
        membership = _membership(request, pk)
        data = member_overview(request.user, request.company, membership)
        return Response(MemberPageSerializer({
            "member": _member(request, membership), "open_count": data["open_count"],
            "resolved_30d": data["resolved_30d"], "tickets": data["tickets"],
            "on_time_streak": data["streak"], "milestones": data["milestones"],
        }).data)

    @extend_schema(request=MemberEditSerializer, responses={200: MemberSerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        """Owners and admins. The owner cannot be edited here."""
        require_admin(request)
        membership = _membership(request, pk)
        _refuse(team.edit_problem(membership))
        changes = _read(MemberEditSerializer, request, partial=True)
        if not changes:
            return _saved(request, membership)
        # The form saves every field, so start from what is there now.
        current = {**{f: getattr(membership.user, f) for f in USER_FIELDS},
                   **{f: getattr(membership, f) for f in MEMBER_FIELDS}}
        form = TeamEditForm({**current, **changes}, membership=membership)
        _check(form)
        return _saved(request, team.edit_member(form, request.company, request.user))

    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        """Owners and admins. Open tickets lose them and they leave payroll from today."""
        require_admin(request)
        membership = _membership(request, pk)
        _refuse(team.remove_problem(membership, request.user))
        team.remove_member(membership, request.company, request.user)
        return Response(status=204)
