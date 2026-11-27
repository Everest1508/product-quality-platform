"""Search and notifications. Search is the same one the top bar uses; notifications are only ever your own."""
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.core import search
from apps.core.pagination import PAGE_SIZES, paginate
from apps.notifications import reads, service
from apps.notifications.models import Notification
from apps.webapi.base import CompanyAPIView
from apps.webapi.tickets import ERRORS, MAX_ID, WRITE_ERRORS, _page_info, _read


class SearchItemSerializer(serializers.Serializer):
    id = serializers.IntegerField(
        allow_null=True, default=None,
        help_text="Id of the thing named by the group's kind (log: the product; people: the user). Null for pages.")
    title = serializers.CharField()
    subtitle = serializers.CharField(allow_blank=True)
    snippet = serializers.CharField(allow_blank=True, default="", help_text="Plain text around the match.")
    url = serializers.CharField(help_text="The path on the current website. For pages, the only way to tell which.")


class SearchGroupSerializer(serializers.Serializer):
    kind = serializers.CharField(help_text="errors, products, people, pages and so on. Can repeat (leave).")
    label = serializers.CharField()
    items = SearchItemSerializer(many=True)


class SearchSerializer(serializers.Serializer):
    groups = SearchGroupSerializer(many=True)


class NotificationSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    kind = serializers.ChoiceField(choices=Notification.Kind.choices)
    title = serializers.CharField()
    body = serializers.CharField(allow_blank=True)
    url = serializers.CharField(allow_blank=True, help_text="Where it points, as a path on the current website.")
    actor = serializers.SerializerMethodField(help_text="Who caused it, or null.")
    read = serializers.BooleanField(source="is_read")
    created_at = serializers.DateTimeField()

    def get_actor(self, n) -> str | None:
        return (n.actor.get_full_name() or n.actor.username) if n.actor else None


class NotificationListSerializer(serializers.Serializer):
    results = NotificationSerializer(many=True)
    unread = serializers.IntegerField(help_text="All unread, whatever the filters.")
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class UnreadSerializer(serializers.Serializer):
    unread = serializers.IntegerField()


class SearchView(CompanyAPIView):
    @extend_schema(
        parameters=[OpenApiParameter("q", str, description="At least 2 characters. Fewer gives pages only.")],
        responses={200: SearchSerializer, **ERRORS})
    def get(self, request):
        groups = search.search(request, request.GET.get("q", ""))
        return Response(SearchSerializer({"groups": groups}).data)


def _unread(request):
    return Response(UnreadSerializer({"unread": service.unread_count(request.user, request.company)}).data)


class NotificationListView(CompanyAPIView):
    @extend_schema(
        operation_id="notifications_list",
        parameters=[OpenApiParameter("filter", str, enum=["unread"]),
                    OpenApiParameter("kind", str, enum=Notification.Kind.values),
                    OpenApiParameter("page", int), OpenApiParameter("per_page", int, enum=PAGE_SIZES)],
        responses={200: NotificationListSerializer, **ERRORS})
    def get(self, request):
        rows = service.mine(request.user, request.company).order_by("-created_at", "-id")
        if request.GET.get("filter") == "unread":
            rows = rows.filter(read_at__isnull=True)
        kind = request.GET.get("kind")
        if kind:
            rows = rows.filter(kind=kind)
        page = paginate(request, rows)
        return Response(NotificationListSerializer({
            "results": page.object_list,
            "unread": service.unread_count(request.user, request.company),
            **_page_info(page),
        }).data)


class NotificationReadView(CompanyAPIView):
    @extend_schema(request=None, responses={200: UnreadSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        row = get_object_or_404(service.mine(request.user, request.company), pk=pk if pk < MAX_ID else 0)
        service.mark_read(request.user, request.company, ids=[row.pk])
        return _unread(request)


class NotificationReadAllView(CompanyAPIView):
    @extend_schema(request=None, responses={200: UnreadSerializer, **WRITE_ERRORS})
    def post(self, request):
        service.mark_read(request.user, request.company)
        return _unread(request)


class BadgesSerializer(serializers.Serializer):
    """The sidebar's counts, as on the website. Tickets and errors: open and not yet opened by you."""
    open_tickets = serializers.IntegerField()
    open_errors = serializers.IntegerField()
    unread_notifications = serializers.IntegerField()
    pending_corrections = serializers.IntegerField(help_text="0 unless you are an owner or admin.")
    new_leads = serializers.IntegerField(help_text="0 unless you are an owner or admin.")


class MarkReadSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["ticket", "error"])
    ids = serializers.ListField(child=serializers.IntegerField(), max_length=500)


class MarkedSerializer(serializers.Serializer):
    marked = serializers.IntegerField(help_text="Ones you cannot open are left out.")
    badges = BadgesSerializer()


class BadgesView(CompanyAPIView):
    @extend_schema(operation_id="badges", responses={200: BadgesSerializer, **ERRORS})
    def get(self, request):
        return Response(reads.badges(request.user, request.company, request.company_role))


class MarkReadView(CompanyAPIView):
    @extend_schema(operation_id="mark_read", request=MarkReadSerializer,
                   responses={200: MarkedSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Mark selected tickets or errors as read. Opening one already does."""
        data = _read(MarkReadSerializer, request)
        marked = reads.mark_selected(request.user, request.company, data["kind"], data["ids"])
        return Response({"marked": marked, "badges": reads.badges(request.user, request.company, request.company_role)})
