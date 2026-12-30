"""Beforth Retail licence keys: issue one for a shop's PC, see what was issued, check a pasted key.
Admins of the main company only. The signing key lives in the server's environment (see apps/licensing/service.py)."""
from datetime import date

from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.licensing import service
from apps.licensing.models import IssuedLicense
from apps.webapi.base import PlatformAdminAPIView
from apps.webapi.errors import ApiError
from apps.webapi.session import ErrorSerializer
from apps.webapi.tickets import ERRORS, WRITE_ERRORS, PersonSerializer, _invalid, _read

LIST_LIMIT = 500


class LicenceSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    customer = serializers.CharField()
    machine = serializers.CharField()
    issued_on = serializers.DateField()
    expires_on = serializers.DateField()
    days = serializers.IntegerField()
    note = serializers.CharField()
    key = serializers.CharField(help_text="Paste this into the app's licence screen, as one piece.")
    issued_by = PersonSerializer(allow_null=True)
    created_at = serializers.DateTimeField()


class LicenceListSerializer(serializers.Serializer):
    configured = serializers.BooleanField(help_text="False until the server has LICENSE_PRIVATE_KEY, so no key can be made yet.")
    licences = LicenceSerializer(many=True)


class LicenceInputSerializer(serializers.Serializer):
    customer = serializers.CharField(max_length=120)
    machine = serializers.CharField(max_length=40, help_text="XXXX-XXXX-XXXX-XXXX, from the app's licence screen.")
    days = serializers.IntegerField(min_value=1, max_value=service.MAX_DAYS)
    start = serializers.DateField(required=False, allow_null=True, default=None, help_text="First valid day. Today when left out.")
    note = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")


class CheckInputSerializer(serializers.Serializer):
    key = serializers.CharField(max_length=2000)
    machine = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")


class CheckSerializer(serializers.Serializer):
    valid = serializers.BooleanField()
    message = serializers.CharField()
    customer = serializers.CharField()
    machine = serializers.CharField()
    issued_on = serializers.DateField(allow_null=True)
    expires_on = serializers.DateField(allow_null=True)
    days_left = serializers.IntegerField()


def _answer():
    rows = IssuedLicense.objects.select_related("issued_by")[:LIST_LIMIT]
    return Response(LicenceListSerializer({"configured": service.configured(), "licences": rows}).data)


class LicenceListView(PlatformAdminAPIView):
    @extend_schema(operation_id="licences_list", responses={200: LicenceListSerializer, **ERRORS})
    def get(self, request):
        return _answer()

    @extend_schema(operation_id="licences_issue", request=LicenceInputSerializer,
                   responses={201: LicenceSerializer, 503: ErrorSerializer, **WRITE_ERRORS})
    def post(self, request):
        data = _read(LicenceInputSerializer, request)
        customer = data["customer"].strip()
        if not customer:
            raise _invalid("customer", "Enter the shop or customer name.")
        machine = service.normalise_machine(data["machine"])
        if not service.MACHINE_RE.match(machine):
            raise _invalid("machine", "A machine ID looks like 1A2B-3C4D-5E6F-7A8B. Copy it from the app's licence screen.")
        start = data["start"] or date.today()
        try:
            key, expires = service.issue(customer, machine, data["days"], start, data["note"].strip())
        except service.NotConfigured:
            raise ApiError("licence_key_missing", "This server cannot sign licences yet: the signing key is not set up.", 503)
        row = IssuedLicense.objects.create(
            issued_by=request.user, customer=customer, machine=machine, issued_on=start, expires_on=expires,
            days=data["days"], note=data["note"].strip(), key=key)
        return Response(LicenceSerializer(row).data, status=201)


class LicenceCheckView(PlatformAdminAPIView):
    @extend_schema(operation_id="licences_check", request=CheckInputSerializer,
                   responses={200: CheckSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Says what a pasted key is: genuine or not, who it is for, when it ends. Nothing is stored."""
        data = _read(CheckInputSerializer, request)
        result = service.check(data["key"], data["machine"] or None)
        return Response({"valid": result.valid, "message": result.message, "customer": result.customer,
                         "machine": result.machine, "issued_on": result.issued, "expires_on": result.expires,
                         "days_left": result.days_left})
