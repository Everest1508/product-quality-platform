"""Product changes: create, edit, delete, versions, access, API keys, hosting and milestones.

Changes and their activity log are `apps.products.service`, shared with the HTML pages. Who may do what matches the
website: owners and admins create, edit, delete, host and give access; developers can also manage API keys; anyone who
can open the product manages its versions and milestones.
"""
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.accounts.models import Membership
from apps.ingestion import docs
from apps.products import service
from apps.products.access import accessible_products
from apps.products.forms import ProductCreateForm, ProductEditForm, VersionCreateForm
from apps.products.keys import unique_key
from apps.products.models import APIKey, Product, ProductMilestone
from apps.serop.models import SeropSharedServer
from apps.webapi import products
from apps.webapi.base import CompanyAPIView, require_admin
from apps.webapi.errors import ApiError
from apps.webapi.products import ProductMilestoneSerializer, VersionSerializer
from apps.webapi.team import _check
from apps.webapi.tickets import ERRORS, MAX_ID, WRITE_ERRORS, PersonSerializer, _invalid, _read

FIELDS = ("name", "key", "icon", "description", "default_environment", "discord_webhook_url")
ADMIN_ROLES = ("owner", "admin")


def _id(pk):
    return pk if pk < MAX_ID else 0


def _product(request, pk):
    return get_object_or_404(accessible_products(request.user, request.company), pk=_id(pk))


def _managed(request, pk):
    require_admin(request)
    return _product(request, pk)


class MilestoneInputSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    target_date = serializers.DateField()


class ProductEditRequestSerializer(serializers.Serializer):
    """On PATCH send only what changes."""
    name = serializers.CharField(required=False, allow_blank=True)
    key = serializers.CharField(required=False, allow_blank=True, help_text="Ticket prefix. Blank: suggested from the name.")
    icon = serializers.CharField(required=False, allow_blank=True, help_text="From meta product_icons.")
    description = serializers.CharField(required=False, allow_blank=True)
    default_environment = serializers.ChoiceField(required=False, choices=Product.ENVIRONMENT_CHOICES)
    discord_webhook_url = serializers.CharField(required=False, allow_blank=True)
    milestones = MilestoneInputSerializer(many=True, required=False, help_text="Added to the product.")


class ProductSettingsSerializer(serializers.Serializer):
    """The edit form's values. Owners and admins only: it holds the Discord webhook."""
    id = serializers.IntegerField()
    name = serializers.CharField()
    key = serializers.CharField()
    icon = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    default_environment = serializers.ChoiceField(choices=Product.ENVIRONMENT_CHOICES)
    discord_webhook_url = serializers.CharField(allow_blank=True)


class KeySuggestionSerializer(serializers.Serializer):
    key = serializers.CharField()


class VersionListSerializer(serializers.Serializer):
    results = VersionSerializer(many=True)


class VersionAddSerializer(serializers.Serializer):
    version = serializers.CharField(required=False, default="", allow_blank=True)
    is_current = serializers.BooleanField(required=False, default=False)


class AccessRowSerializer(serializers.Serializer):
    person = PersonSerializer(source="user")
    role = serializers.ChoiceField(choices=Membership.Role.choices)
    has_access = serializers.BooleanField()
    always = serializers.BooleanField(help_text="Owners and admins open every product; nothing to add or remove.")


class AccessListSerializer(serializers.Serializer):
    results = AccessRowSerializer(many=True)


class AccessAddSerializer(serializers.Serializer):
    user_id = serializers.IntegerField(min_value=1, max_value=MAX_ID)


class APIKeySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    prefix = serializers.CharField(help_text="The first characters, to tell keys apart.")
    state = serializers.ChoiceField(choices=["active", "expiring", "expired", "revoked"])
    created_at = serializers.DateTimeField()
    expires_at = serializers.DateTimeField(allow_null=True)
    revoked_at = serializers.DateTimeField(allow_null=True)
    last_used_at = serializers.DateTimeField(allow_null=True)


class APIKeyListSerializer(serializers.Serializer):
    results = APIKeySerializer(many=True)


class APIKeyNewSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="The whole key. Sent this once and never again.")
    api_key = APIKeySerializer()


class APIKeyNameSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, default="", allow_blank=True)


class APIKeyRotateSerializer(serializers.Serializer):
    grace = serializers.ChoiceField(required=False, default="1d", choices=list(service.ROTATE_GRACE),
                                    help_text="How long the old key keeps working.")


class HostingServerSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    host = serializers.CharField()


class HostingSerializer(serializers.Serializer):
    server_id = serializers.IntegerField(allow_null=True)
    server_path = serializers.CharField(allow_blank=True)
    servers = HostingServerSerializer(many=True, help_text="The choices.")


class HostingEditSerializer(serializers.Serializer):
    server_id = serializers.IntegerField(required=False, allow_null=True, max_value=MAX_ID, help_text="Null clears hosting.")
    server_path = serializers.CharField(required=False, allow_blank=True)


class MilestoneListSerializer(serializers.Serializer):
    results = ProductMilestoneSerializer(many=True)


class MilestoneAddSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    target_date = serializers.DateField()
    order = serializers.IntegerField(required=False, default=1, min_value=1, max_value=service.MAX_ORDER)


def _milestones(data):
    return [(m["name"], m["target_date"]) for m in data.pop("milestones", [])]


def _settings(product, status=200):
    return Response(ProductSettingsSerializer(product).data, status=status)


class ProductListView(products.ProductListView):
    @extend_schema(request=ProductEditRequestSerializer, responses={201: ProductSettingsSerializer, **WRITE_ERRORS})
    def post(self, request):
        require_admin(request)
        data = _read(ProductEditRequestSerializer, request)
        milestones = _milestones(data)
        form = ProductCreateForm({"default_environment": "production", **data}, company=request.company)
        _check(form)
        return _settings(service.create_product(form, request.user, milestones), status=201)


class ProductDetailView(products.ProductDetailView):
    @extend_schema(operation_id="products_partial_update", request=ProductEditRequestSerializer,
                   responses={200: ProductSettingsSerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        product = _managed(request, pk)
        data = _read(ProductEditRequestSerializer, request, partial=True)
        milestones = _milestones(data)
        current = {name: getattr(product, name) for name in FIELDS}
        form = ProductEditForm({**current, **data}, instance=product)
        _check(form)
        return _settings(service.update_product(form, request.user, milestones))

    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        """Deletes the product and what belongs to it. It cannot be undone."""
        service.delete_product(_managed(request, pk), request.user)
        return Response(status=204)


class ProductSettingsView(CompanyAPIView):
    @extend_schema(responses={200: ProductSettingsSerializer, **ERRORS})
    def get(self, request, pk):
        return _settings(_managed(request, pk))


class KeySuggestionView(CompanyAPIView):
    @extend_schema(parameters=[OpenApiParameter("name", str), OpenApiParameter(
        "product", int, description="The product being edited, whose own key is not a clash.")],
        responses={200: KeySuggestionSerializer, **ERRORS})
    def get(self, request):
        require_admin(request)
        taken = Product.objects.filter(company=request.company)
        own = request.GET.get("product", "")
        if own.isascii() and own.isdigit() and int(own) < MAX_ID:
            taken = taken.exclude(pk=int(own))
        return Response({"key": unique_key(request.GET.get("name", "")[:255], set(taken.values_list("key", flat=True)))})


class VersionListView(CompanyAPIView):
    @extend_schema(operation_id="versions_list", responses={200: VersionListSerializer, **ERRORS})
    def get(self, request, pk):
        return Response(VersionListSerializer({"results": _product(request, pk).versions.all()}).data)

    @extend_schema(request=VersionAddSerializer, responses={201: VersionSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        product = _product(request, pk)
        data = _read(VersionAddSerializer, request)
        form = VersionCreateForm({"version_string": data["version"], "is_current": data["is_current"]}, product=product)
        if not form.is_valid():
            raise _invalid("version", " ".join(e for errors in form.errors.values() for e in errors))
        return Response(VersionSerializer(service.add_version(form, product, request.user)).data, status=201)


class VersionView(CompanyAPIView):
    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk, version_pk):
        product = _product(request, pk)
        service.delete_version(get_object_or_404(product.versions, pk=_id(version_pk)), product, request.user)
        return Response(status=204)


def _access(request, product):
    allowed = set(product.access_records.values_list("user_id", flat=True))
    rows = Membership.objects.filter(company=request.company).select_related("user").order_by("user__username")
    for row in rows:
        row.always = row.role in ADMIN_ROLES
        row.has_access = row.always or row.user_id in allowed
    return Response(AccessListSerializer({"results": rows}).data)


class AccessListView(CompanyAPIView):
    @extend_schema(operation_id="product_access_list", responses={200: AccessListSerializer, **ERRORS})
    def get(self, request, pk):
        return _access(request, _managed(request, pk))

    @extend_schema(request=AccessAddSerializer, responses={200: AccessListSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        product = _managed(request, pk)
        user_id = _read(AccessAddSerializer, request)["user_id"]
        row = Membership.objects.filter(company=request.company, user_id=user_id).select_related("user").first()
        if not row:
            raise _invalid("user_id", "That person is not on the team.")
        service.grant_access(product, row.user, request.user)
        return _access(request, product)


class AccessView(CompanyAPIView):
    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk, user_id):
        product = _managed(request, pk)
        user = get_object_or_404(get_user_model(), pk=_id(user_id))
        if not service.revoke_access(product, user, request.user):
            raise ApiError("not_found", "Not found.", 404)
        return Response(status=204)


def _require_key_manager(request):
    if request.company_role not in service.KEY_MANAGER_ROLES:
        raise ApiError("forbidden", "Only owners, admins and developers can manage API keys.", 403)


def _key(request, pk):
    key = get_object_or_404(APIKey.objects.select_related("product"), pk=_id(pk),
                            product__in=accessible_products(request.user, request.company))
    _require_key_manager(request)
    return key


class ErrorCodeSerializer(serializers.Serializer):
    code = serializers.CharField()
    text = serializers.CharField()


class DocFieldSerializer(serializers.Serializer):
    name = serializers.CharField()
    type = serializers.CharField()
    required = serializers.BooleanField()
    limits = serializers.CharField(allow_blank=True)
    note = serializers.CharField(allow_blank=True)


class DocEndpointSerializer(serializers.Serializer):
    key = serializers.CharField()
    title = serializers.CharField()
    method = serializers.CharField()
    path = serializers.CharField()
    summary = serializers.CharField()
    notes = serializers.ListField(child=serializers.CharField())
    fields_ = DocFieldSerializer(many=True)
    response = serializers.CharField(help_text="An example, as JSON text.")
    snippets = serializers.DictField(child=serializers.CharField(), help_text="Code by language.")

    def get_fields(self):
        out = super().get_fields()
        out["fields"] = out.pop("fields_")
        return out


class SdkStepSerializer(serializers.Serializer):
    title = serializers.CharField()
    lang = serializers.CharField()
    code = serializers.CharField()


class SdkFrameworkSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    lang = serializers.CharField()
    install = serializers.CharField(allow_blank=True)
    steps = SdkStepSerializer(many=True)


class ApiDocsSerializer(serializers.Serializer):
    """Text may hold backticks or plain text only; show it as text, never as HTML."""
    base_url = serializers.CharField(help_text="This site's address, ending in /.")
    endpoints = DocEndpointSerializer(many=True)
    error_codes = ErrorCodeSerializer(many=True)
    sdk_guide = SdkFrameworkSerializer(many=True)
    sdk_check = serializers.CharField()
    can_manage_keys = serializers.BooleanField(help_text="When true, `api-keys/` lists and makes keys.")


class ApiDocsView(CompanyAPIView):
    @extend_schema(operation_id="product_api_docs", responses={200: ApiDocsSerializer, **ERRORS})
    def get(self, request, pk):
        """How to send errors, feedback and tickets to this product."""
        _product(request, pk)
        base = request.build_absolute_uri("/")
        return Response(ApiDocsSerializer({
            "base_url": base, "endpoints": docs.build(base),
            "error_codes": [{"code": str(code), "text": text} for code, text in docs.ERRORS],
            "sdk_guide": docs.sdk_guide(base), "sdk_check": docs.SDK_CHECK,
            "can_manage_keys": request.company_role in service.KEY_MANAGER_ROLES}).data)


class _NoStore(CompanyAPIView):
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response


def _new_key(row, raw):
    return Response(APIKeyNewSerializer({"key": raw, "api_key": row}).data, status=201)


class APIKeyListView(_NoStore):
    @extend_schema(operation_id="api_keys_list", responses={200: APIKeyListSerializer, **ERRORS})
    def get(self, request, pk):
        product = _product(request, pk)
        _require_key_manager(request)
        return Response(APIKeyListSerializer({"results": product.api_keys.all()}).data)

    @extend_schema(request=APIKeyNameSerializer, responses={201: APIKeyNewSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        """Do not retry automatically: each call makes another key."""
        product = _product(request, pk)
        _require_key_manager(request)
        return _new_key(*service.create_key(product, _read(APIKeyNameSerializer, request)["name"], request.user))


class APIKeyRotateView(_NoStore):
    @extend_schema(request=APIKeyRotateSerializer,
                   responses={201: APIKeyNewSerializer, 409: ERRORS[404], **WRITE_ERRORS})
    def post(self, request, pk):
        key = _key(request, pk)
        grace = _read(APIKeyRotateSerializer, request)["grace"]
        if not key.is_usable:
            raise ApiError("conflict", "Only a working key can be rotated.", 409)
        return _new_key(*service.rotate_key(key, grace, request.user))


class APIKeyRevokeView(_NoStore):
    @extend_schema(request=None, responses={200: APIKeySerializer, **ERRORS})
    def post(self, request, pk):
        key = _key(request, pk)
        if not key.revoked_at:  # a repeated request keeps the first time and writes no second history row
            service.revoke_key(key, request.user)
        return Response(APIKeySerializer(key).data)


def _hosting(request, product):
    return Response(HostingSerializer({
        "server_id": product.server_id, "server_path": product.server_path,
        "servers": SeropSharedServer.objects.filter(company=request.company),
    }).data)


class HostingView(CompanyAPIView):
    @extend_schema(responses={200: HostingSerializer, **ERRORS})
    def get(self, request, pk):
        return _hosting(request, _managed(request, pk))

    @extend_schema(request=HostingEditSerializer, responses={200: HostingSerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        product = _managed(request, pk)
        data = _read(HostingEditSerializer, request, partial=True)
        server_id = data.get("server_id", product.server_id)
        server = None
        if server_id is not None:
            server = SeropSharedServer.objects.filter(pk=server_id if server_id > 0 else 0, company=request.company).first()
            if not server:
                raise _invalid("server_id", "That server does not exist.")
        path = service.clean_server_path(data.get("server_path", product.server_path))
        if server and service.path_problem(path):
            raise _invalid("server_path", service.path_problem(path))
        service.set_hosting(product, server, path, request.user)
        return _hosting(request, product)


def _milestone(request, pk):
    return get_object_or_404(ProductMilestone.objects.select_related("product"), pk=_id(pk), company=request.company,
                             product__in=accessible_products(request.user, request.company))


class MilestoneListView(CompanyAPIView):
    @extend_schema(operation_id="milestones_list", responses={200: MilestoneListSerializer, **ERRORS})
    def get(self, request, pk):
        return Response(MilestoneListSerializer({"results": _product(request, pk).milestones.all()}).data)

    @extend_schema(request=MilestoneAddSerializer, responses={201: ProductMilestoneSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        product = _product(request, pk)
        data = _read(MilestoneAddSerializer, request)
        milestone = service.add_milestone(product, request.user, data["name"], data["target_date"], data["order"])
        return Response(ProductMilestoneSerializer(milestone).data, status=201)


class MilestoneView(CompanyAPIView):
    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        service.delete_milestone(_milestone(request, pk), request.user)
        return Response(status=204)


class MilestoneToggleView(CompanyAPIView):
    @extend_schema(request=None, responses={200: ProductMilestoneSerializer, **ERRORS})
    def post(self, request, pk):
        """Moves one step: upcoming, in progress, completed, upcoming. Do not retry automatically."""
        return Response(ProductMilestoneSerializer(service.toggle_milestone(_milestone(request, pk), request.user)).data)
