"""The outgoing email (Mailflare) settings of the whole install, for admins of the main company only.
The API key goes in and never comes out. Rules are `apps.appauth.staff`, shared with the HTML page."""
from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.appauth import mailflare_backend, staff, web
from apps.appauth.models import MailLog
from apps.tickets.service import display_name
from apps.webapi.base import PlatformAdminAPIView
from apps.webapi.cardsnap import DailyCountSerializer
from apps.webapi.errors import ApiError
from apps.webapi.tickets import ERRORS, WRITE_ERRORS, _read


class ActiveMailSerializer(serializers.Serializer):
    api_url = serializers.CharField(source="url")
    mailbox_id = serializers.CharField(allow_blank=True)
    from_address = serializers.CharField(allow_blank=True)
    source = serializers.ChoiceField(choices=["ui", "env"], help_text="ui: saved here. env: server settings.")


class MailStatsSerializer(serializers.Serializer):
    today = serializers.IntegerField()
    week = serializers.IntegerField()
    month = serializers.IntegerField()
    total = serializers.IntegerField()
    failed = serializers.IntegerField(help_text="In the last 30 days.")
    series = DailyCountSerializer(many=True, help_text="Sent on each of the last 30 days.")


class MailLogSerializer(serializers.Serializer):
    to_addrs = serializers.CharField()
    subject = serializers.CharField()
    status = serializers.ChoiceField(choices=["sent", "failed"])
    error = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()


class EmailSettingsSerializer(serializers.Serializer):
    api_url = serializers.CharField(help_text="For the form: the saved value, or the default.")
    mailbox_id = serializers.CharField(allow_blank=True)
    from_address = serializers.CharField(allow_blank=True)
    has_saved_key = serializers.BooleanField(help_text="A blank api_key then keeps it, for the same api_url.")
    updated_at = serializers.DateTimeField(allow_null=True)
    updated_by = serializers.CharField(allow_null=True)
    active = ActiveMailSerializer(allow_null=True, help_text="What email is sent with now; null when not set up.")
    problem = serializers.CharField(allow_blank=True, help_text="Why the saved settings cannot be used.")
    sender_mismatch = serializers.BooleanField(help_text="env only: DEFAULT_FROM_EMAIL is not the allowed mailbox.")
    default_from = serializers.CharField()
    stats = MailStatsSerializer()
    recent = MailLogSerializer(many=True, help_text="The latest 25.")


class EmailSettingsEditSerializer(serializers.Serializer):
    api_url = serializers.CharField(required=False, default="", allow_blank=True, help_text="https only.")
    mailbox_id = serializers.CharField(required=False, default="", allow_blank=True)
    from_address = serializers.CharField(required=False, default="", allow_blank=True)
    api_key = serializers.CharField(required=False, default="", allow_blank=True, write_only=True,
                                    help_text="Blank keeps the saved key. Needed again when api_url changes.")


class TestMailSerializer(serializers.Serializer):
    message = serializers.CharField()


def _state():
    row, cfg, broken, mismatch = web.email_state()
    return Response(EmailSettingsSerializer({
        "api_url": row.api_url if row else mailflare_backend.DEFAULT_URL,
        "mailbox_id": row.mailbox_id if row else "", "from_address": row.from_address if row else "",
        "has_saved_key": bool(row), "updated_at": row.updated_at if row else None,
        "updated_by": display_name(row.updated_by) if row and row.updated_by else None,
        "active": cfg, "problem": broken, "sender_mismatch": mismatch, "default_from": settings.DEFAULT_FROM_EMAIL,
        "stats": web.mail_stats(), "recent": MailLog.objects.all()[:25]}).data)


class EmailSettingsView(PlatformAdminAPIView):
    @extend_schema(responses={200: EmailSettingsSerializer, **ERRORS})
    def get(self, request):
        return _state()

    @extend_schema(request=EmailSettingsEditSerializer, responses={200: EmailSettingsSerializer, **WRITE_ERRORS})
    def put(self, request):
        data = _read(EmailSettingsEditSerializer, request)
        key = data.pop("api_key")
        problems = staff.email_problems(data, key)
        if problems:
            raise ApiError("invalid", "Check the highlighted fields.", 400, {k: [v] for k, v in problems.items()})
        staff.save_email(request.company, request.user, data, key)
        return _state()

    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request):
        """Removes the saved settings and key."""
        staff.clear_email(request.company, request.user)
        return Response(status=204)


class EmailTestView(PlatformAdminAPIView):
    @extend_schema(request=None, responses={200: TestMailSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Sends a test email to your own address. A failure is a 400 with code test_failed and the reason."""
        sent, message = staff.send_test(request.user)
        if not sent:
            raise ApiError("test_failed", message, 400)
        return Response({"message": message})
