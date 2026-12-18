"""First-run company setup, web push, the presence polling fallback, and the version and changelog."""
from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.accounts import team
from apps.accounts.forms import CompanyCreateForm
from apps.core.changelog import get_changelog, get_version_info
from apps.notifications import service as notifications
from apps.presence import service as presence
from apps.webapi.base import CompanyAPIView, WebAPIView
from apps.webapi.errors import ApiError
from apps.webapi.session import SessionSerializer, session_payload
from apps.webapi.team import _check
from apps.webapi.tickets import ERRORS, WRITE_ERRORS, _invalid, _read


class CompanyAddSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, default="", allow_blank=True)


class PushKeySerializer(serializers.Serializer):
    public_key = serializers.CharField(allow_blank=True, help_text="Blank: web push is not set up on this server.")


class PushSubscribeSerializer(serializers.Serializer):
    """What `PushSubscription.toJSON()` gives in the browser."""
    endpoint = serializers.CharField(required=False, default="", allow_blank=True, max_length=2000)
    keys = serializers.DictField(required=False, default=dict, help_text="p256dh and auth.")


class PushUnsubscribeSerializer(serializers.Serializer):
    endpoint = serializers.CharField(max_length=2000)


class BeatSerializer(serializers.Serializer):
    tab = serializers.CharField(required=False, help_text="A random id for this browser tab.")
    path = serializers.CharField(required=False, help_text="The matching website path, such as /tickets/12/.")
    active = serializers.BooleanField(required=False)


class PresenceUserSerializer(serializers.Serializer):
    user_id = serializers.IntegerField()
    name = serializers.CharField()
    username = serializers.CharField()
    role = serializers.CharField(allow_blank=True)
    status = serializers.ChoiceField(choices=["online", "away"])
    activity = serializers.CharField()
    tabs = serializers.IntegerField()
    ticket_id = serializers.IntegerField(allow_null=True)
    clocked_in_at = serializers.CharField(allow_null=True)
    tickets_in_progress = serializers.IntegerField()
    since = serializers.CharField()


class PresenceSerializer(serializers.Serializer):
    users = PresenceUserSerializer(many=True)


class VersionInfoSerializer(serializers.Serializer):
    version = serializers.CharField()
    latest_release = serializers.CharField(allow_null=True)
    name = serializers.CharField(allow_blank=True, help_text="This version's release name.")
    latest_release_date = serializers.CharField(allow_null=True)
    has_unreleased = serializers.BooleanField()
    release_count = serializers.IntegerField()


class ChangelogSerializer(VersionInfoSerializer):
    releases = serializers.ListField(child=serializers.JSONField(),
                                     help_text="Each: tag, name, date, title, released, summary, sections.")


class CompanyListView(WebAPIView):
    @extend_schema(request=CompanyAddSerializer, responses={201: SessionSerializer, 409: ERRORS[404], **WRITE_ERRORS})
    def post(self, request):
        """First-run setup, for a signed-in person with no company yet. Answers the new session."""
        if request.company:
            raise ApiError("conflict", "You are already in a company.", 409)
        form = CompanyCreateForm(_read(CompanyAddSerializer, request))
        _check(form)
        company = team.create_company(form, request.user)
        request.session[settings.ACTIVE_COMPANY_SESSION_KEY] = company.pk
        return Response(session_payload(request, request.user), status=201)


class PushView(CompanyAPIView):
    @extend_schema(operation_id="push_key", responses={200: PushKeySerializer, **ERRORS})
    def get(self, request):
        return Response({"public_key": getattr(settings, "WEBPUSH_VAPID_PUBLIC_KEY", "")})


class PushSubscribeView(CompanyAPIView):
    @extend_schema(request=PushSubscribeSerializer, responses={204: None, **WRITE_ERRORS})
    def post(self, request):
        data = _read(PushSubscribeSerializer, request)
        if not data["endpoint"].startswith("https://"):
            raise _invalid("endpoint", "Invalid endpoint.")
        p256dh, auth = data["keys"].get("p256dh"), data["keys"].get("auth")
        if not all(isinstance(k, str) and 0 < len(k) <= 255 for k in (p256dh, auth)):
            raise _invalid("keys", "Invalid subscription.")
        notifications.subscribe_push(request.user, data["endpoint"], p256dh, auth, request.headers.get("User-Agent", ""))
        return Response(status=204)


class PushUnsubscribeView(CompanyAPIView):
    @extend_schema(request=PushUnsubscribeSerializer, responses={204: None, **WRITE_ERRORS})
    def post(self, request):
        """Only your own subscription is removed."""
        notifications.unsubscribe_push(request.user, _read(PushUnsubscribeSerializer, request)["endpoint"])
        return Response(status=204)


class PresenceBeatView(CompanyAPIView):
    @extend_schema(request=BeatSerializer, responses={200: PresenceSerializer, **ERRORS})
    def post(self, request):
        """For when the /ws/presence/ socket cannot connect. Send every 25 seconds."""
        return Response({"users": presence.beat(request.user, request.company, request.data)})


class PresenceTicketSerializer(serializers.Serializer):
    ticket = serializers.CharField(help_text="Open /ws/presence/?ticket=<this> within 60 seconds.")
    expires_in = serializers.IntegerField(help_text="Seconds the ticket is good for.")


class PresenceTicketView(CompanyAPIView):
    @extend_schema(request=None, responses={200: PresenceTicketSerializer, **ERRORS})
    def post(self, request):
        """For a page on another host than the API, whose session cookie the socket cannot see."""
        return Response({"ticket": presence.make_ticket(request.user, request.company.pk), "expires_in": presence.TICKET_MAX_AGE})


class VersionView(WebAPIView):
    @extend_schema(operation_id="app_version", responses={200: VersionInfoSerializer, 401: ERRORS[401]})
    def get(self, request):
        return Response(get_version_info())


class ChangelogView(WebAPIView):
    @extend_schema(operation_id="changelog", responses={200: ChangelogSerializer, 401: ERRORS[401]})
    def get(self, request):
        """get_version_info plus `releases`, newest first. Item HTML is already escaped."""
        return Response({**get_version_info(), "releases": get_changelog()})
