"""Sign-in: who am I, log in, log out, switch company."""
from django.conf import settings
from django.contrib.auth import logout
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from apps.accounts import signin, throttle
from apps.accounts.access import NO_WORKSPACE_MESSAGE, pick_membership
from apps.accounts.forms import LoginForm
from apps.accounts.models import Membership
from apps.appauth.access import ADMIN_ROLES, is_platform_admin
from apps.dsr import service as dsr
from apps.leave import service as leave
from apps.products.service import KEY_MANAGER_ROLES
from apps.webapi.base import WebAPIView
from apps.webapi.errors import ApiError


class UserSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField(help_text="Full name, or the username when there is none.")
    email = serializers.CharField(allow_blank=True)


class CompanySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    role = serializers.ChoiceField(choices=Membership.Role.choices)


class PermissionsSerializer(serializers.Serializer):
    """What to show in the active company. The server checks again on every request. Per-item rights come with
    the item (`can_manage`, `can_edit`, `can_delete`, `can_work`, `can_decide`...)."""
    manage_products = serializers.BooleanField(help_text="Create, edit, delete, access, hosting, new projects.")
    manage_api_keys = serializers.BooleanField(help_text="On products the person can open.")
    manage_team = serializers.BooleanField()
    delete_errors = serializers.BooleanField()
    view_audit_log = serializers.BooleanField()
    view_reports = serializers.BooleanField()
    manage_leads = serializers.BooleanField()
    manage_expenses = serializers.BooleanField()
    manage_costing = serializers.BooleanField()
    manage_payroll = serializers.BooleanField()
    manage_attendance = serializers.BooleanField(help_text="Team attendance, timesheets, edits and corrections.")
    manage_leave_policies = serializers.BooleanField()
    approve_leave = serializers.BooleanField(help_text="Owners, admins and leave approvers.")
    manage_servers = serializers.BooleanField()
    see_all_dsr = serializers.BooleanField()


def permissions_for(user, membership):
    admin = membership.role in ADMIN_ROLES
    rules = dict.fromkeys(PermissionsSerializer().fields, admin)
    rules["manage_api_keys"] = membership.role in KEY_MANAGER_ROLES
    rules["approve_leave"] = leave.is_approver(user, membership.company)
    rules["see_all_dsr"] = dsr.is_privileged(user, membership.company)
    return rules


class SessionSerializer(serializers.Serializer):
    user = UserSerializer()
    company = CompanySerializer(allow_null=True, help_text="The active company; null for a staff user with no company.")
    companies = CompanySerializer(many=True)
    platform_admin = serializers.BooleanField(
        help_text="May open CardSnap users, cards, scan quality and email settings in the active company.")
    permissions = PermissionsSerializer(allow_null=True, help_text="Null when there is no company.")


class LoginRequestSerializer(serializers.Serializer):
    username = serializers.CharField(help_text="Email or username.")
    password = serializers.CharField()


class CompanySwitchRequestSerializer(serializers.Serializer):
    company_id = serializers.IntegerField()


class ErrorSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()
    fields_ = serializers.DictField(required=False, help_text="Sent as `fields`: errors per field.")

    def get_fields(self):
        out = super().get_fields()
        out["fields"] = out.pop("fields_")
        return out


def session_payload(request, user):
    memberships = list(Membership.objects.select_related("company").filter(user=user))
    active = pick_membership(request, memberships)
    as_company = lambda m: {"id": m.company_id, "name": m.company.name, "role": m.role}  # noqa: E731
    return SessionSerializer({
        "user": {"id": user.pk, "name": user.get_full_name() or user.username, "email": user.email},
        "company": as_company(active) if active else None,
        "companies": [as_company(m) for m in memberships],
        "platform_admin": bool(active) and is_platform_admin(user, active.company, active.role),
        "permissions": permissions_for(user, active) if active else None,
    }).data


@method_decorator(ensure_csrf_cookie, name="dispatch")  # the cookie must exist before login, so it is set on the 401 too
class SessionView(WebAPIView):
    @extend_schema(responses={200: SessionSerializer, 401: ErrorSerializer})
    def get(self, request):
        return Response(session_payload(request, request.user))


@method_decorator(csrf_protect, name="dispatch")  # DRF only checks CSRF for signed-in requests; login needs it too
class LoginView(WebAPIView):
    permission_classes = [AllowAny]

    @extend_schema(request=LoginRequestSerializer,
                   responses={200: SessionSerializer, 400: ErrorSerializer, 403: ErrorSerializer, 429: ErrorSerializer})
    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        wrong_type = {k: ["This field is required."] for k in ("username", "password") if not isinstance(data.get(k), str)}
        form = LoginForm(data)  # the same cleaning as the HTML page
        if wrong_type or not form.is_valid():
            raise ApiError("invalid", "Check the highlighted fields.", 400,
                           wrong_type or {k: [str(e) for e in v] for k, v in form.errors.items()})
        outcome = signin.sign_in(request._request, form.cleaned_data["username"], form.cleaned_data["password"])
        if outcome == signin.BLOCKED:
            raise ApiError("too_many_attempts", throttle.BLOCKED_MESSAGE, 429)
        if outcome == signin.INVALID:
            raise ApiError("invalid_credentials", signin.INVALID_MESSAGE, 400)
        if outcome == signin.NO_WORKSPACE:
            raise ApiError("no_workspace", NO_WORKSPACE_MESSAGE, 400)
        return Response(session_payload(request, request._request.user))


class LogoutView(WebAPIView):
    @extend_schema(request=None, responses={204: None, 401: ErrorSerializer, 403: ErrorSerializer})
    def post(self, request):
        logout(request._request)
        return Response(status=204)


class CompanySwitchView(WebAPIView):
    @extend_schema(request=CompanySwitchRequestSerializer,
                   responses={200: SessionSerializer, 400: ErrorSerializer, 401: ErrorSerializer, 404: ErrorSerializer})
    def post(self, request):
        company_id = request.data.get("company_id") if isinstance(request.data, dict) else None
        if not isinstance(company_id, int) or isinstance(company_id, bool) or not 0 < company_id < 2**62:
            raise ApiError("invalid", "Check the highlighted fields.", 400, {"company_id": ["Send the company's id as a number."]})
        if not Membership.objects.filter(user=request.user, company_id=company_id).exists():
            raise ApiError("not_found", "Company not found.", 404)
        request.session[settings.ACTIVE_COMPANY_SESSION_KEY] = company_id
        return Response(session_payload(request, request.user))
