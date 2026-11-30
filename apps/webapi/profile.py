"""Your own profile, notification switches and connected apps. Nothing here reaches anyone else's."""
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.webapi.product_admin import SdkFrameworkSerializer
from apps.ingestion import docs
from apps.accounts import team
from apps.accounts.forms import ProfileForm
from apps.accounts.overview import connected_apps, my_overview
from apps.notifications import service as notes
from apps.tickets.service import display_name
from apps.webapi.base import CompanyAPIView
from apps.webapi.errors import ApiError
from apps.webapi.team import USER_FIELDS, _check
from apps.webapi.tickets import ERRORS, MAX_ID, WRITE_ERRORS, _read


class StatSerializer(serializers.Serializer):
    label = serializers.CharField()
    value = serializers.CharField(help_text="Ready to show, such as 3 or 2h 30m.")


class RecentSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    event_type = serializers.CharField()
    title = serializers.CharField()
    created_at = serializers.DateTimeField()


class ProfileSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    username = serializers.CharField()
    name = serializers.CharField()
    first_name = serializers.CharField(allow_blank=True)
    last_name = serializers.CharField(allow_blank=True)
    email = serializers.CharField(allow_blank=True)
    discord_id = serializers.CharField(allow_blank=True)
    role = serializers.CharField()
    joined_at = serializers.DateTimeField(allow_null=True)
    last_login = serializers.DateTimeField(allow_null=True)
    stats = StatSerializer(many=True)
    recent = RecentSerializer(many=True, help_text="Your last 8 actions.")
    on_time_streak = serializers.IntegerField()
    milestones = serializers.ListField(child=serializers.CharField())


class ProfileEditSerializer(serializers.Serializer):
    """Send only what changes. The username cannot be changed."""
    first_name = serializers.CharField(required=False, allow_blank=True)
    last_name = serializers.CharField(required=False, allow_blank=True)
    email = serializers.CharField(required=False, allow_blank=True)
    discord_id = serializers.CharField(required=False, allow_blank=True)


class SwitchSerializer(serializers.Serializer):
    kind = serializers.CharField()
    label = serializers.CharField()
    enabled = serializers.BooleanField()
    locked = serializers.BooleanField(help_text="Cannot be switched off.")


class SwitchListSerializer(serializers.Serializer):
    kinds = SwitchSerializer(many=True)


class SwitchRequestSerializer(serializers.Serializer):
    kind = serializers.CharField()
    enabled = serializers.BooleanField()


class ConnectedAppSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField(source="client_id")
    signed_in_at = serializers.DateTimeField(source="created_at")
    last_used_at = serializers.DateTimeField(allow_null=True)
    last_used_ip = serializers.CharField(allow_null=True)
    expires_at = serializers.DateTimeField(allow_null=True)


class ConnectedAppListSerializer(serializers.Serializer):
    apps = ConnectedAppSerializer(many=True)


def _profile(request):
    user = request.user
    data = my_overview(user, request.company)
    return Response(ProfileSerializer({
        "id": user.pk, "username": user.username, "name": display_name(user),
        **{f: getattr(user, f) for f in USER_FIELDS},
        "role": request.company_role, "joined_at": data["joined"], "last_login": data["last_login"],
        "stats": [{"label": label, "value": value} for label, value in data["stats"]],
        "recent": data["recent"], "on_time_streak": data["streak"], "milestones": data["milestones"],
    }).data)


class ProfileView(CompanyAPIView):
    @extend_schema(responses={200: ProfileSerializer, **ERRORS})
    def get(self, request):
        return _profile(request)

    @extend_schema(request=ProfileEditSerializer, responses={200: ProfileSerializer, **WRITE_ERRORS})
    def patch(self, request):
        changes = _read(ProfileEditSerializer, request, partial=True)
        if changes:
            # A copy: a rejected form must not leave its values on request.user.
            person = get_user_model().objects.get(pk=request.user.pk)
            current = {f: getattr(person, f) for f in USER_FIELDS}
            form = ProfileForm({**current, **changes}, instance=person)
            _check(form)
            team.save_profile(form, request.company, person)
            for name in USER_FIELDS:
                setattr(request.user, name, getattr(person, name))
        return _profile(request)


def _switches(user):
    return Response(SwitchListSerializer({"kinds": notes.settings_for(user)}).data)


class NotificationSwitchView(CompanyAPIView):
    @extend_schema(responses={200: SwitchListSerializer, **ERRORS})
    def get(self, request):
        return _switches(request.user)

    @extend_schema(request=SwitchRequestSerializer, responses={200: SwitchListSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Sets one switch, for every workspace you belong to."""
        data = _read(SwitchRequestSerializer, request)
        if not notes.set_enabled(request.user, data["kind"], data["enabled"]):
            message = "That kind of notification can't be changed."
            raise ApiError("invalid", message, 400, {"kind": [message]})
        return _switches(request.user)


class ConnectedAppListView(CompanyAPIView):
    @extend_schema(responses={200: ConnectedAppListSerializer, **ERRORS})
    def get(self, request):
        return Response(ConnectedAppListSerializer({"apps": connected_apps(request.user)}).data)


class ConnectedAppView(CompanyAPIView):
    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        """Signs that app out."""
        token = get_object_or_404(connected_apps(request.user), pk=pk if pk < MAX_ID else 0)
        token.revoked_at = timezone.now()
        token.save(update_fields=["revoked_at"])
        return Response(status=204)


class SdkGuideSerializer(serializers.Serializer):
    base_url = serializers.CharField()
    sdk_guide = SdkFrameworkSerializer(many=True)
    sdk_check = serializers.CharField()


class SdkGuideView(CompanyAPIView):
    @extend_schema(operation_id="sdk_guide", responses={200: SdkGuideSerializer, **ERRORS})
    def get(self, request):
        """The profile page's setup guide. Each product's `api-docs/` has it too, with the field lists."""
        base = request.build_absolute_uri("/")
        return Response(SdkGuideSerializer(
            {"base_url": base, "sdk_guide": docs.sdk_guide(base), "sdk_check": docs.SDK_CHECK}).data)
