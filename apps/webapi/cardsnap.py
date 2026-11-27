"""CardSnap users, their backed-up cards and scan quality, for admins of the main company only.

Filters, figures, exports and the access log are the website's own functions (`apps.appauth`), so the two cannot
differ. Every look at cards (list, search, one card, export) writes an access-log row. Nothing here may be cached.
"""
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.appauth import cards_web, quality_web, staff, web
from apps.appauth.models import AppAuthEvent, AppCard, AppUser, ScanFeedback
from apps.core.pagination import PAGE_SIZES, paginate
from apps.webapi.base import PlatformAdminAPIView
from apps.webapi.errors import ApiError
from apps.webapi.tickets import ERRORS, WRITE_ERRORS, _page_info, _read

CSV = {(200, "text/csv"): OpenApiTypes.STR, **ERRORS}
PAGING = [OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)]
DATES = [OpenApiParameter("from", str, description="YYYY-MM-DD"), OpenApiParameter("to", str, description="YYYY-MM-DD")]


class AppUserSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    email = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    avatar_url = serializers.CharField(allow_blank=True)
    auth_provider = serializers.ChoiceField(choices=AppUser.PROVIDERS)
    status = serializers.ChoiceField(choices=AppUser.STATUSES)
    email_verified = serializers.BooleanField()
    created_at = serializers.DateTimeField()
    last_login_at = serializers.DateTimeField(allow_null=True)
    revoked_at = serializers.DateTimeField(allow_null=True)
    revoked_reason = serializers.CharField(allow_blank=True)
    deleted_at = serializers.DateTimeField(allow_null=True)
    cloud_backup_enabled = serializers.BooleanField()
    cloud_consent_at = serializers.DateTimeField(allow_null=True)
    cloud_consent_version = serializers.IntegerField(allow_null=True)
    cloud_consent_off_at = serializers.DateTimeField(allow_null=True)


class DailyCountSerializer(serializers.Serializer):
    day = serializers.DateField()
    n = serializers.IntegerField()
    pct = serializers.IntegerField(help_text="Bar height: percent of the busiest day.")


class AppUserStatsSerializer(serializers.Serializer):
    total = serializers.IntegerField(help_text="Everyone not deleted. The other figures count the same people.")
    active_7 = serializers.IntegerField()
    active_30 = serializers.IntegerField()
    new_today = serializers.IntegerField()
    new_week = serializers.IntegerField()
    new_month = serializers.IntegerField()
    google = serializers.IntegerField()
    password = serializers.IntegerField()
    revoked = serializers.IntegerField()
    google_pct = serializers.IntegerField()
    series = DailyCountSerializer(many=True, help_text="Sign-ups on each of the last 30 days.")


class AppUserListSerializer(serializers.Serializer):
    results = AppUserSerializer(many=True)
    stats = AppUserStatsSerializer()
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class AppSessionSerializer(serializers.Serializer):
    created_at = serializers.DateTimeField()
    expires_at = serializers.DateTimeField()
    device_info = serializers.CharField(allow_blank=True)


class AppEventSerializer(serializers.Serializer):
    event = serializers.CharField()
    ip = serializers.CharField(allow_null=True)
    user_agent = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()


class AppUserDetailSerializer(serializers.Serializer):
    user = AppUserSerializer()
    sessions = AppSessionSerializer(many=True, help_text="Signed-in devices.")
    events = AppEventSerializer(many=True, help_text="The latest 25.")
    card_count = serializers.IntegerField()


class RevokeSerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, default="", allow_blank=True, help_text="revoke only; cut at 255.")


class CardOwnerSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    email = serializers.CharField()
    name = serializers.CharField(allow_blank=True)


class CardSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    owner = CardOwnerSerializer(source="user", allow_null=True)
    name = serializers.CharField(allow_blank=True)
    company = serializers.CharField(allow_blank=True)
    designation = serializers.CharField(allow_blank=True)
    phones = serializers.ListField(child=serializers.CharField())
    emails = serializers.ListField(child=serializers.CharField())
    exhibition_name = serializers.CharField(allow_blank=True)
    scan_count = serializers.IntegerField(help_text="Over 1: show a Merged badge.")
    updated_at = serializers.DateTimeField()


class CardDetailSerializer(CardSerializer):
    website = serializers.CharField(allow_blank=True)
    address = serializers.CharField(allow_blank=True)
    notes = serializers.CharField(allow_blank=True)
    linkedin_url = serializers.CharField(allow_blank=True)
    twitter_handle = serializers.CharField(allow_blank=True)
    tags = serializers.ListField(child=serializers.JSONField())
    is_favorite = serializers.BooleanField()
    created_at = serializers.DateTimeField()
    created_at_client = serializers.DateTimeField()
    updated_at_client = serializers.DateTimeField()
    other_cards = serializers.IntegerField(help_text="How many more cards the owner has.")


class CardPersonSerializer(CardOwnerSerializer):
    cloud_backup_enabled = serializers.BooleanField()
    card_count = serializers.IntegerField(source="n")
    last_backup = serializers.DateTimeField(source="last")


class CardStatsSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    week = serializers.IntegerField(help_text="Added in the last 7 days.")
    users_on = serializers.IntegerField(help_text="People with backup switched on.")


class CardChoiceSerializer(serializers.Serializer):
    value = serializers.CharField()
    label = serializers.CharField()


class CardListSerializer(serializers.Serializer):
    view = serializers.ChoiceField(choices=["users", "cards"])
    users = CardPersonSerializer(many=True, help_text="Filled when view is users.")
    cards = CardSerializer(many=True, help_text="Filled when view is cards.")
    stats = CardStatsSerializer()
    sort = serializers.CharField(help_text="The sort used, in the cards view.")
    owners = CardChoiceSerializer(many=True, help_text=f"Filter choices, cards view, at most {cards_web.MAX_CHOICES}.")
    exhibitions = CardChoiceSerializer(many=True)
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class QualityRowSerializer(serializers.Serializer):
    field = serializers.CharField()
    label = serializers.CharField()
    scans = serializers.IntegerField()
    ok = serializers.IntegerField()
    edited = serializers.IntegerField()
    added = serializers.IntegerField()
    removed = serializers.IntegerField()
    fixed_format = serializers.IntegerField()
    fixes = serializers.IntegerField()
    fix_rate = serializers.FloatField(allow_null=True, help_text="Percent; null when never reported.")
    confidence = serializers.FloatField(source="conf", allow_null=True, help_text="Average, 0 to 1.")


class QualityCompareRowSerializer(serializers.Serializer):
    field = serializers.CharField()
    label = serializers.CharField()
    a = QualityRowSerializer()
    b = QualityRowSerializer()
    change = serializers.FloatField(allow_null=True, help_text="B minus A in points. Lower is better.")
    tone = serializers.ChoiceField(choices=["good", "bad"], allow_blank=True)


class QualityVersionSerializer(serializers.Serializer):
    app_version = serializers.CharField()
    n = serializers.IntegerField()


class ScanQualitySerializer(serializers.Serializer):
    view = serializers.ChoiceField(choices=["one", "compare"])
    has_any = serializers.BooleanField(help_text="False: no scan was ever reported.")
    versions = CardChoiceSerializer(many=True)
    version = serializers.CharField(allow_blank=True, help_text="one: the version shown, blank for all.")
    scans = serializers.IntegerField()
    rate = serializers.FloatField(allow_null=True)
    rows = QualityRowSerializer(many=True, help_text="one: worst field first.")
    per_version = QualityVersionSerializer(many=True, help_text="one: the five busiest versions.")
    a = serializers.CharField(allow_blank=True)
    b = serializers.CharField(allow_blank=True)
    a_scans = serializers.IntegerField()
    b_scans = serializers.IntegerField()
    a_rate = serializers.FloatField(allow_null=True)
    b_rate = serializers.FloatField(allow_null=True)
    compare_rows = QualityCompareRowSerializer(many=True, help_text="compare, once a and b are both known versions.")


def _app_user(pk):
    return get_object_or_404(AppUser, pk=pk)


class UserListView(PlatformAdminAPIView):
    @extend_schema(operation_id="app_users_list", parameters=[
        OpenApiParameter("status", str, enum=[s for s, _ in AppUser.STATUSES], description="Default: all but deleted."),
        OpenApiParameter("provider", str, enum=[p for p, _ in AppUser.PROVIDERS]), OpenApiParameter("q", str), *DATES,
        OpenApiParameter("sort", str, enum=list(web.SORTS)), *PAGING], responses={200: AppUserListSerializer, **ERRORS})
    def get(self, request):
        page = paginate(request, web._filtered(request))
        return Response(AppUserListSerializer(
            {"results": page.object_list, "stats": web._stats(), **_page_info(page)}).data)


class UserExportView(PlatformAdminAPIView):
    @extend_schema(operation_id="app_users_export", responses=CSV)
    def get(self, request):
        return web.export_users(request)


class UserView(PlatformAdminAPIView):
    @extend_schema(responses={200: AppUserDetailSerializer, **ERRORS})
    def get(self, request, pk):
        user = _app_user(pk)
        sessions = user.refresh_tokens.filter(revoked_at__isnull=True, expires_at__gt=timezone.now())
        return Response(AppUserDetailSerializer({
            "user": user, "sessions": sessions.order_by("-created_at"),
            "events": AppAuthEvent.objects.filter(user=user)[:25],
            "card_count": AppCard.objects.live().filter(user=user).count(),
        }).data)


class UserActionView(PlatformAdminAPIView):
    @extend_schema(request=RevokeSerializer,
                   parameters=[OpenApiParameter("action", str, OpenApiParameter.PATH, enum=staff.ACTIONS)],
                   responses={200: AppUserSerializer, 204: None, 409: ERRORS[404], **WRITE_ERRORS})
    def post(self, request, pk, action):
        """purge removes the row for good and answers 204. A deleted user cannot be revoked, restored or deleted again."""
        user = _app_user(pk)
        if action not in staff.ACTIONS:
            raise ApiError("not_found", "Not found.", 404)
        reason = _read(RevokeSerializer, request)["reason"]
        problem = staff.action_problem(user, action)
        if problem:
            raise ApiError("conflict", problem, 409)
        staff.act(user, action, request, reason)
        if action == "purge":
            return Response(status=204)
        user.refresh_from_db()
        return Response(AppUserSerializer(user).data)


class CardListView(PlatformAdminAPIView):
    @extend_schema(operation_id="cards_list", parameters=[
        OpenApiParameter("view", str, enum=["users", "cards"], description="With no filter the default is users."),
        OpenApiParameter("user", str, description="Owner id."), OpenApiParameter("exhibition", str), *DATES,
        OpenApiParameter("multi", str, enum=["1"], description="Scanned more than once."), OpenApiParameter("q", str),
        OpenApiParameter("sort", str, description="updated, name, company or owner, each also with a leading -."),
        *PAGING], responses={200: CardListSerializer, **ERRORS})
    def get(self, request):
        """Writes an access-log row."""
        q = (request.GET.get("q") or "").strip()[:100]
        by_user = not any(request.GET.get(k) for k in cards_web.FILTERS) and request.GET.get("view") != "cards"
        owners = exhibitions = []
        sort = ""
        if by_user:
            page = paginate(request, cards_web.users_with_cards(q))
            cards_web.audit_users_view(request, q)
        else:
            qs, owner, _, q, sort = cards_web._cards(request)
            page = paginate(request, qs)
            cards_web.audit_cards_view(request, owner, q)
            owners, exhibitions = [[{"value": v, "label": label} for v, label in pairs] for pairs in cards_web.choices()]
        return Response(CardListSerializer({
            "view": "users" if by_user else "cards", "users": page.object_list if by_user else [],
            "cards": [] if by_user else page.object_list, "stats": cards_web._stats(), "sort": sort,
            "owners": owners, "exhibitions": exhibitions, **_page_info(page)}).data)


class CardExportView(PlatformAdminAPIView):
    @extend_schema(operation_id="cards_export", responses=CSV)
    def get(self, request):
        """The list's filters. Writes an access-log row."""
        return cards_web.export_cards(request)


class CardView(PlatformAdminAPIView):
    @extend_schema(responses={200: CardDetailSerializer, **ERRORS})
    def get(self, request, pk):
        """Writes an access-log row."""
        card, card.other_cards = cards_web.card_for_view(request, pk)
        return Response(CardDetailSerializer(card).data)


class ScanQualityView(PlatformAdminAPIView):
    @extend_schema(operation_id="scan_quality", parameters=[
        OpenApiParameter("view", str, enum=["compare"]), OpenApiParameter("version", str), OpenApiParameter("a", str),
        OpenApiParameter("b", str), *DATES, OpenApiParameter("mode", str, enum=ScanFeedback.MODES),
        OpenApiParameter("parser", str, enum=ScanFeedback.PARSERS)], responses={200: ScanQualitySerializer, **ERRORS})
    def get(self, request):
        data = quality_web.quality(request.GET)
        compare = data.get("compare", False)
        blank = {"version": "", "scans": 0, "rate": None, "per_version": [], "a": "", "b": "", "a_scans": 0,
                 "b_scans": 0, "a_rate": None, "b_rate": None}
        rows = data.pop("rows", [])
        return Response(ScanQualitySerializer({
            **blank, **data, "view": "compare" if compare else "one", "rows": [] if compare else rows,
            "compare_rows": rows if compare else [],
            "versions": [{"value": v, "label": label} for v, label in data["version_choices"]]}).data)


class ScanQualityExportView(PlatformAdminAPIView):
    @extend_schema(operation_id="scan_quality_export", responses=CSV)
    def get(self, request):
        return quality_web.export_quality(request)
