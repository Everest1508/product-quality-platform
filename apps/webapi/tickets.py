"""Tickets, read only: choices, filter options, list, detail and comments.

Who sees what comes from `apps.products.access`; filtering, search, sorting and history from `apps.tickets.queries`,
the same code the HTML pages use. Nothing here decides a rule of its own.
"""
from django.contrib.auth import get_user_model
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.accounts.models import Membership
from apps.core.pagination import PAGE_SIZES, paginate
from apps.dashboards.models import ActivityLog
from apps.notifications import reads
from apps.products.access import (accessible_error_groups, accessible_products, accessible_tickets,
                                  require_ticket_access, visible_ticket_people)
from apps.tickets.models import Ticket
from apps.tickets.queries import (OPEN_EXCLUDED, SORT_KEYS, apply_ticket_filters, filter_status, sort_tickets,
                                  ticket_activity)
from apps.webapi.base import CompanyAPIView, WebAPIView
from apps.webapi.session import ErrorSerializer

COMMENTS_PAGE_SIZE = 100
ERRORS = {401: ErrorSerializer, 403: ErrorSerializer, 404: ErrorSerializer}


def display_name(user):
    return user.get_full_name() or user.username


class PersonSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.SerializerMethodField(help_text="Full name, or the username when there is none.")

    def get_name(self, user) -> str:
        return display_name(user)


class MentionSerializer(PersonSerializer):
    username = serializers.CharField(help_text="The body contains @username (any letter case).")


class NamedSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class MilestoneSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField(source="title")


class LinkedErrorSerializer(serializers.Serializer):
    id = serializers.IntegerField()


class ChoiceOptionSerializer(serializers.Serializer):
    value = serializers.CharField()
    label = serializers.CharField()


class MetaSerializer(serializers.Serializer):
    ticket_statuses = ChoiceOptionSerializer(many=True)
    ticket_priorities = ChoiceOptionSerializer(many=True)
    ticket_types = ChoiceOptionSerializer(many=True)
    roles = ChoiceOptionSerializer(many=True)


class TicketFiltersSerializer(serializers.Serializer):
    products = NamedSerializer(many=True)
    assignees = PersonSerializer(many=True)


class TicketItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    key = serializers.CharField(help_text="AUM-014, or #<id> for a ticket with no product.")
    title = serializers.CharField()
    type = serializers.ChoiceField(source="ticket_type", choices=Ticket.TicketType.choices)
    status = serializers.ChoiceField(choices=Ticket.Status.choices)
    priority = serializers.ChoiceField(choices=Ticket.Priority.choices)
    product = NamedSerializer(allow_null=True)
    assignees = PersonSerializer(many=True)
    deadline = serializers.DateTimeField(allow_null=True)
    is_overdue = serializers.BooleanField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


class TicketListSerializer(serializers.Serializer):
    results = TicketItemSerializer(many=True)
    count = serializers.IntegerField(help_text="Tickets matching the filters.")
    open_count = serializers.IntegerField(help_text="Of those, the ones not resolved or closed.")
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class ActivitySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    event_type = serializers.ChoiceField(choices=ActivityLog.EventType.choices)
    title = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    actor = PersonSerializer(allow_null=True)
    created_at = serializers.DateTimeField()


class TicketDetailSerializer(TicketItemSerializer):
    description = serializers.CharField(allow_blank=True, help_text="Plain text. Keep line breaks.")
    source = serializers.ChoiceField(choices=Ticket.Source.choices)
    created_by = PersonSerializer(allow_null=True)
    former_assignees = serializers.CharField(allow_blank=True, help_text="Names of people who left the team.")
    watcher_count = serializers.IntegerField()
    following = serializers.BooleanField()
    linked_error_group = LinkedErrorSerializer(allow_null=True)
    milestone = MilestoneSerializer(allow_null=True)
    activity = ActivitySerializer(many=True, help_text="Oldest first, at most 100, without comment events.")


class CommentSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    author = PersonSerializer(allow_null=True)
    body = serializers.CharField(help_text="Plain text. Keep line breaks.")
    mentions = MentionSerializer(many=True)
    created_at = serializers.DateTimeField()


class CommentListSerializer(serializers.Serializer):
    results = CommentSerializer(many=True)
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


def _with_people(qs):
    users = get_user_model().objects.order_by("pk")
    return qs.select_related("product").prefetch_related(Prefetch("assignees", queryset=users))


def _ticket(request, pk, qs=None):
    """The ticket, or 404 when it is another company's or in a product this person cannot open."""
    ticket = get_object_or_404(qs if qs is not None else Ticket.objects.select_related("product"),
                               pk=pk, company=request.company)
    require_ticket_access(request, ticket)
    return ticket


def _page_info(page):
    return {"count": page.paginator.count, "page": page.number, "pages": page.paginator.num_pages}


def _options(choices):
    return [{"value": value, "label": label} for value, label in choices]


class MetaView(WebAPIView):
    @extend_schema(responses={200: MetaSerializer, 401: ErrorSerializer})
    def get(self, request):
        return Response(MetaSerializer({
            "ticket_statuses": _options(Ticket.Status.choices),
            "ticket_priorities": _options(Ticket.Priority.choices),
            "ticket_types": _options(Ticket.TicketType.choices),
            "roles": _options(Membership.Role.choices),
        }).data)


class TicketFiltersView(CompanyAPIView):
    @extend_schema(responses={200: TicketFiltersSerializer, **ERRORS})
    def get(self, request):
        return Response(TicketFiltersSerializer({
            "products": accessible_products(request.user, request.company).order_by("name", "id"),
            "assignees": visible_ticket_people(request.user, request.company),
        }).data)


def _param(name, description, **kwargs):
    return OpenApiParameter(name, str, description=description, **kwargs)


LIST_PARAMETERS = [
    _param("q", "Part of the title, or a ticket key: AUM-014, aum 14, AUM, #12."),
    _param("status", "A status value.", enum=Ticket.Status.values),
    _param("priority", "A priority value.", enum=Ticket.Priority.values),
    _param("type", "A ticket type value.", enum=Ticket.TicketType.values),
    _param("product", "Product id."),
    _param("assigned", "me, unassigned, or a user id."),
    _param("overdue", "Send 1 for overdue only. Any non-empty value counts; leave it out otherwise."),
    _param("sort", "Default -created.", enum=[s for key in SORT_KEYS for s in (key, "-" + key)]),
    OpenApiParameter("page", int, description="From 1. Not a number: page 1. Out of range: the last page."),
    OpenApiParameter("per_page", int, enum=PAGE_SIZES, description="Default 20."),
]


class TicketListView(CompanyAPIView):
    @extend_schema(operation_id="tickets_list", parameters=LIST_PARAMETERS, responses={200: TicketListSerializer, **ERRORS})
    def get(self, request):
        qs = _with_people(accessible_tickets(request.user, request.company))
        qs, _ = apply_ticket_filters(request, qs)
        qs = sort_tickets(request, filter_status(request, qs), default=("-created_at",))
        page = paginate(request, qs)
        return Response(TicketListSerializer({
            "results": page.object_list,
            "open_count": qs.exclude(status__in=OPEN_EXCLUDED).count(),
            **_page_info(page),
        }).data)


class TicketDetailView(CompanyAPIView):
    @extend_schema(responses={200: TicketDetailSerializer, **ERRORS})
    def get(self, request, pk):
        ticket = _ticket(request, pk, _with_people(Ticket.objects.select_related(
            "created_by", "linked_error_group", "milestone")))
        reads.mark(request.user, "ticket", ticket)  # opening a ticket reads it, as on the HTML page
        # A ticket moved between products can still point at the old product's error or milestone.
        error = ticket.linked_error_group
        if error and not accessible_error_groups(request.user, request.company).filter(pk=error.pk).exists():
            error = None
        milestone = ticket.milestone
        if milestone and not accessible_products(request.user, request.company).filter(pk=milestone.product_id).exists():
            milestone = None
        # Plain attributes for the serializer; nothing is saved.
        ticket.watcher_count = ticket.watchers.count()
        ticket.following = ticket.watchers.filter(pk=request.user.pk).exists()
        ticket.activity = list(ticket_activity(ticket, request.company))
        data = TicketDetailSerializer(ticket).data
        data["linked_error_group"] = LinkedErrorSerializer(error).data if error else None
        data["milestone"] = MilestoneSerializer(milestone).data if milestone else None
        return Response(data)


class TicketCommentsView(CompanyAPIView):
    @extend_schema(
        parameters=[OpenApiParameter("page", int),
                    OpenApiParameter("per_page", int, enum=PAGE_SIZES, description="Default 100.")],
        responses={200: CommentListSerializer, **ERRORS})
    def get(self, request, pk):
        ticket = _ticket(request, pk)
        comments = ticket.comments.select_related("author").prefetch_related("mentions").order_by("created_at", "id")
        page = paginate(request, comments, default=COMMENTS_PAGE_SIZE)
        return Response(CommentListSerializer({"results": page.object_list, **_page_info(page)}).data)
