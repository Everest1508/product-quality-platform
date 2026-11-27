"""Products, read only. Only ones the person can open. API keys, webhooks, hosting and access lists are never sent."""
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.appauth.access import ADMIN_ROLES
from apps.products import lifecycle as lc
from apps.products.service import KEY_MANAGER_ROLES
from apps.core.context_processors import _attach_product_counts
from apps.core.pagination import PAGE_SIZES, paginate
from apps.dashboards.service import _build_product_cards
from apps.products import queries
from apps.products.access import accessible_products
from apps.webapi.base import CompanyAPIView
from apps.webapi.tickets import ERRORS, MAX_ID, PersonSerializer, _page_info

HEALTH = ["healthy", "warning", "critical"]


class ProductItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    key = serializers.CharField(help_text="The ticket prefix, such as AUM.")
    name = serializers.CharField()
    icon = serializers.CharField(allow_blank=True, help_text="Icon name; blank means the default.")
    description = serializers.CharField(allow_blank=True)
    health = serializers.ChoiceField(choices=HEALTH)
    open_errors = serializers.IntegerField()
    open_tickets = serializers.IntegerField()
    stale_tickets = serializers.IntegerField(help_text="Open tickets untouched for 7 days.")
    avg_score = serializers.FloatField(allow_null=True, help_text="Average survey score.")


class ProductRowSerializer(ProductItemSerializer):
    version_count = serializers.IntegerField()
    errors_this_week = serializers.IntegerField(help_text="Error occurrences in the last 7 days.")
    daily_errors = serializers.ListField(child=serializers.IntegerField(), help_text="Those 7 days, oldest first.")


class ProductSummarySerializer(serializers.Serializer):
    products = serializers.IntegerField()
    open_errors = serializers.IntegerField()
    open_tickets = serializers.IntegerField()
    attention = serializers.IntegerField(help_text="Products that are not healthy.")


class ProductListSerializer(serializers.Serializer):
    results = ProductRowSerializer(many=True)
    summary = ProductSummarySerializer(help_text="Every product the person can open, whatever the search.")
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class VersionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    version = serializers.CharField(source="version_string")
    released_at = serializers.DateTimeField(allow_null=True)
    is_current = serializers.BooleanField()


class ProductMilestoneSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField(source="title")
    description = serializers.CharField(allow_blank=True)
    target_date = serializers.DateField()
    status = serializers.CharField(source="computed_status", help_text="upcoming, in_progress, completed or overdue.")


class ProductRightsSerializer(serializers.Serializer):
    """Anyone who can open the product may also add and delete its versions and milestones."""
    can_manage = serializers.BooleanField(help_text="Edit, delete, access and hosting.")
    can_manage_keys = serializers.BooleanField()
    can_work = serializers.BooleanField(help_text="Move the project, write in its log and change its plan.")


class ProductDetailSerializer(ProductItemSerializer):
    permissions = ProductRightsSerializer()
    default_environment = serializers.CharField()
    stage = serializers.CharField()
    start_date = serializers.DateField(allow_null=True)
    end_date = serializers.DateField(allow_null=True)
    lead = PersonSerializer(allow_null=True)
    survey_count = serializers.IntegerField()
    rule_count = serializers.IntegerField()
    versions = VersionSerializer(many=True)
    milestones = ProductMilestoneSerializer(many=True)


def _row(card):
    """A product with its card numbers on it. Plain attributes for the serializer; nothing is saved."""
    product = card["product"]
    for name in ("health", "open_errors", "open_tickets", "avg_score"):
        setattr(product, name, card[name])
    product.stale_tickets = card["stale_count"]
    return product


class ProductListView(CompanyAPIView):
    @extend_schema(
        operation_id="products_list",
        parameters=[OpenApiParameter("q", str, description="Part of the name."),
                    OpenApiParameter("sort", str, enum=list(queries.SORT_MAP), description="Default name."),
                    OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)],
        responses={200: ProductListSerializer, **ERRORS})
    def get(self, request):
        mine = accessible_products(request.user, request.company)
        page = paginate(request, queries.filter_and_sort(request, mine).prefetch_related("versions"))
        cards = _build_product_cards(request.company, list(mine.values_list("pk", flat=True)))
        by_id = {c["product"].pk: c for c in cards}
        daily = queries.daily_errors(request.company, [p.pk for p in page.object_list])
        rows = []
        for product in page.object_list:
            row = _row(by_id[product.pk])
            row.daily_errors = daily[product.pk]
            row.errors_this_week = sum(row.daily_errors)
            row.version_count = len(product.versions.all())  # prefetched
            rows.append(row)
        return Response(ProductListSerializer(
            {"results": rows, "summary": queries.summary(cards), **_page_info(page)}).data)


class ProductDetailView(CompanyAPIView):
    @extend_schema(responses={200: ProductDetailSerializer, **ERRORS})
    def get(self, request, pk):
        if pk >= MAX_ID:
            pk = 0
        product = get_object_or_404(accessible_products(request.user, request.company), pk=pk)
        row = _row(_build_product_cards(request.company, [product.pk])[0])
        _attach_product_counts(row)
        row.permissions = {
            "can_manage": request.company_role in ADMIN_ROLES,
            "can_manage_keys": request.company_role in KEY_MANAGER_ROLES,
            "can_work": lc.can_work(request.user, row, request.company_role),
        }
        return Response(ProductDetailSerializer(row).data)
