"""Tickets: choices, filter options, list, detail, comments, and every change the HTML pages can make.

Who sees what comes from `apps.products.access`; filtering, search, sorting and history from `apps.tickets.queries`;
changes and their side effects from `apps.tickets.service`. All three are shared with the HTML pages.
Writes queue no Django messages: the React app shows its own.
"""
from django.contrib.auth import get_user_model
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.accounts.models import Membership
from apps.core.icons import PRODUCT_ICONS
from apps.automation.models import AutoTicketRule
from apps.core.pagination import PAGE_SIZES, paginate
from apps.attendance.models import AttendanceCorrection
from apps.dsr.models import DSREntry
from apps.expenses.models import Expense
from apps.feedback.models import Survey
from apps.ingestion.models import ErrorGroup
from apps.leads.models import Lead
from apps.leave.models import LeaveRequest
from apps.products.lifecycle import STAGES
from apps.products.models import Product
from apps.notifications import reads
from apps.notifications.models import Notification
from apps.products.access import (accessible_error_groups, accessible_products, accessible_tickets,
                                  product_users, require_ticket_access, visible_ticket_people)
from apps.tickets import mentions, service
from apps.tickets.models import Ticket
from apps.tickets.queries import (OPEN_EXCLUDED, SORT_KEYS, apply_ticket_filters, filter_status, sort_tickets,
                                  ticket_activity)
from apps.webapi.base import CompanyAPIView, WebAPIView
from apps.webapi.errors import ApiError
from apps.webapi.session import ErrorSerializer

COMMENTS_PAGE_SIZE = 100
ERRORS = {401: ErrorSerializer, 403: ErrorSerializer, 404: ErrorSerializer}
WRITE_ERRORS = {400: ErrorSerializer, **ERRORS}
MAX_ID = 2**62  # larger numbers do not fit the database


class PersonSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.SerializerMethodField(help_text="Full name, or the username when there is none.")

    def get_name(self, user) -> str:
        return service.display_name(user)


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
    error_statuses = ChoiceOptionSerializer(many=True)
    error_severities = ChoiceOptionSerializer(many=True)
    notification_kinds = ChoiceOptionSerializer(many=True)
    lead_statuses = ChoiceOptionSerializer(many=True)
    survey_types = ChoiceOptionSerializer(many=True)
    survey_statuses = ChoiceOptionSerializer(many=True)
    rule_triggers = ChoiceOptionSerializer(many=True)
    rule_actions = ChoiceOptionSerializer(many=True)
    dsr_categories = ChoiceOptionSerializer(many=True)
    dsr_statuses = ChoiceOptionSerializer(many=True)
    leave_statuses = ChoiceOptionSerializer(many=True)
    expense_categories = ChoiceOptionSerializer(many=True)
    correction_statuses = ChoiceOptionSerializer(many=True)
    product_icons = serializers.ListField(child=serializers.CharField())
    product_environments = ChoiceOptionSerializer(many=True)
    project_stages = ChoiceOptionSerializer(many=True)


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


class TicketRowSerializer(TicketItemSerializer):
    is_unread = serializers.BooleanField(help_text="You have not opened it yet.")


class TicketListSerializer(serializers.Serializer):
    results = TicketRowSerializer(many=True)
    count = serializers.IntegerField(help_text="Tickets matching the filters.")
    open_count = serializers.IntegerField(help_text="Of those, the ones not resolved or closed.")
    page = serializers.IntegerField()
    pages = serializers.IntegerField()


class ActivitySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    event_type = serializers.CharField(help_text="Such as ticket_created or ticket_updated. Not a fixed list.")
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
    can_delete = serializers.BooleanField(help_text="Whether this person may delete the ticket.")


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


# ── What the write endpoints accept ────────────────────────────

def _sane_year(value):
    if value and not 1970 <= value.year <= 9000:  # the ends of the calendar overflow when converted to UTC
        raise serializers.ValidationError("Use a year between 1970 and 9000.")


class DeadlineField(serializers.DateTimeField):
    """An optional-null ISO 8601 date and time, India time when it has no offset."""

    def __init__(self, **kwargs):
        super().__init__(allow_null=True, validators=[_sane_year], **kwargs)

    def to_internal_value(self, value):
        try:
            return super().to_internal_value(value)
        except OverflowError:  # DRF itself crashes on year 1 without an offset
            raise serializers.ValidationError("Use a year between 1970 and 9000.")

def _ids(**kwargs):
    return serializers.ListField(child=serializers.IntegerField(min_value=1, max_value=MAX_ID), **kwargs)


class TicketCreateSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=500)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    type = serializers.ChoiceField(choices=Ticket.TicketType.choices, default=Ticket.TicketType.BUG)
    priority = serializers.ChoiceField(choices=Ticket.Priority.choices, default=Ticket.Priority.MEDIUM)
    product = serializers.IntegerField(required=False, allow_null=True, default=None, min_value=1, max_value=MAX_ID)
    assignees = _ids(required=False, default=list)
    deadline = DeadlineField(required=False, default=None, help_text="ISO 8601. Without an offset it is India time.")


class TicketEditSerializer(serializers.Serializer):
    """Send only what changes. Status has its own endpoint; a ticket cannot change product."""
    title = serializers.CharField(max_length=500, required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    type = serializers.ChoiceField(choices=Ticket.TicketType.choices, required=False)
    priority = serializers.ChoiceField(choices=Ticket.Priority.choices, required=False)
    assignees = _ids(required=False)
    deadline = DeadlineField(required=False)


class StatusRequestSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=Ticket.Status.choices)


class PriorityRequestSerializer(serializers.Serializer):
    priority = serializers.ChoiceField(choices=Ticket.Priority.choices)


class AssignRequestSerializer(serializers.Serializer):
    assignees = _ids(allow_empty=True, help_text="The complete new list; [] unassigns everyone.")


class DeadlineRequestSerializer(serializers.Serializer):
    deadline = DeadlineField()


class FollowSerializer(serializers.Serializer):
    following = serializers.BooleanField()


class FollowResultSerializer(FollowSerializer):
    watcher_count = serializers.IntegerField()


class CommentRequestSerializer(serializers.Serializer):
    body = serializers.CharField()


class BulkDeleteRequestSerializer(serializers.Serializer):
    ids = _ids(allow_empty=False, max_length=100)


class BulkDeleteResultSerializer(serializers.Serializer):
    deleted = serializers.IntegerField(help_text="Tickets not yours to delete are skipped, not reported.")


class TicketSavedSerializer(TicketItemSerializer):
    warning = serializers.CharField(allow_null=True, help_text="A sentence to show the person, or null.")


class PeopleSerializer(serializers.Serializer):
    people = MentionSerializer(many=True)


def _read(serializer_class, request, **kwargs):
    """The request body, checked. A bad one raises, and the handler answers 400 with `fields`."""
    serializer = serializer_class(data=request.data, **kwargs)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def _invalid(field, message):
    return ApiError("invalid", message, 400, {field: [message]})


def _people(ids, allowed):
    """The users for `ids`, all of which must be in `allowed` (a user queryset or list)."""
    found = {u.pk: u for u in allowed if u.pk in set(ids)}
    if set(ids) - set(found):
        raise _invalid("assignees", "Some of these people cannot be assigned to this ticket.")
    return list(found.values())


def _assignable(ticket, company):
    """People who can open the ticket, plus whoever is already on it (so saving never has to drop them)."""
    return [*mentions.candidates(ticket, company), *ticket.assignees.all()]


def _saved(ticket, warning=None, status=200):
    ticket = _with_people(Ticket.objects.all()).get(pk=ticket.pk)
    ticket.warning = warning or None
    return Response(TicketSavedSerializer(ticket).data, status=status)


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
            "error_statuses": _options(ErrorGroup.STATUS_CHOICES),
            "error_severities": _options(ErrorGroup.SEVERITY_CHOICES),
            "notification_kinds": _options(Notification.Kind.choices),
            "lead_statuses": _options(Lead.Status.choices),
            "survey_types": _options(Survey.SurveyType.choices),
            "survey_statuses": _options(Survey.Status.choices),
            "rule_triggers": _options(AutoTicketRule.TriggerType.choices),
            "rule_actions": _options(AutoTicketRule.ActionType.choices),
            "dsr_categories": _options(DSREntry.Category.choices),
            "dsr_statuses": _options(DSREntry.Status.choices),
            "leave_statuses": _options(LeaveRequest.Status.choices),
            "expense_categories": _options(Expense.Category.choices),
            "correction_statuses": _options(AttendanceCorrection.Status.choices),
            "product_icons": list(PRODUCT_ICONS),
            "product_environments": _options(Product.ENVIRONMENT_CHOICES),
            "project_stages": _options(STAGES),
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


class TicketPeopleView(CompanyAPIView):
    @extend_schema(parameters=[_param("product", "Product id. Leave out for a ticket with no product.")],
                   responses={200: PeopleSerializer, **ERRORS})
    def get(self, request):
        """Who can be assigned to, or mentioned on, a ticket in this product."""
        product_id = request.GET.get("product", "")
        if not product_id:
            people = mentions.candidates(Ticket(company=request.company), request.company)
        else:
            if not (product_id.isascii() and product_id.isdigit() and int(product_id) < MAX_ID):
                raise ApiError("not_found", "Not found.", 404)
            product = get_object_or_404(accessible_products(request.user, request.company), pk=int(product_id))
            people = product_users(product, request.company)
        return Response(PeopleSerializer({"people": people}).data)


class TicketListView(CompanyAPIView):
    @extend_schema(operation_id="tickets_list", parameters=LIST_PARAMETERS, responses={200: TicketListSerializer, **ERRORS})
    def get(self, request):
        qs = _with_people(accessible_tickets(request.user, request.company))
        qs, _ = apply_ticket_filters(request, qs)
        qs = sort_tickets(request, filter_status(request, qs), default=("-created_at",))
        page = paginate(request, qs)
        return Response(TicketListSerializer({
            "results": reads.flag(page.object_list, request.user, "ticket"),
            "open_count": qs.exclude(status__in=OPEN_EXCLUDED).count(),
            **_page_info(page),
        }).data)

    @extend_schema(request=TicketCreateSerializer, responses={201: TicketSavedSerializer, **WRITE_ERRORS})
    def post(self, request):
        data = _read(TicketCreateSerializer, request)
        product = None
        if data["product"] is not None:
            product = accessible_products(request.user, request.company).filter(pk=data["product"]).first()
            if not product:
                raise _invalid("product", "Choose a product you can open.")
        members = get_user_model().objects.filter(memberships__company=request.company)
        assignees = _people(data["assignees"], members)
        ticket = Ticket(title=data["title"], description=data["description"], ticket_type=data["type"],
                        priority=data["priority"], product=product, deadline=data["deadline"])
        skipped = service.create_ticket(ticket, request.company, request.user, assignees)
        return _saved(ticket, service.skipped_message(ticket, skipped), status=201)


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
        ticket.can_delete = service.can_delete(ticket, request.user, request.company_role)
        data = TicketDetailSerializer(ticket).data
        data["linked_error_group"] = LinkedErrorSerializer(error).data if error else None
        data["milestone"] = MilestoneSerializer(milestone).data if milestone else None
        return Response(data)


    @extend_schema(operation_id="tickets_partial_update", request=TicketEditSerializer,
                   responses={200: TicketSavedSerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        ticket = _ticket(request, pk)
        for name, why in (("status", "Change the status with the status endpoint."),
                          ("product", "A ticket cannot be moved to another product.")):
            if isinstance(request.data, dict) and name in request.data:
                raise _invalid(name, why)
        data = _read(TicketEditSerializer, request, partial=True)
        if not data:
            return _saved(ticket)
        assignees = _people(data["assignees"], _assignable(ticket, request.company)) if "assignees" in data else None
        for sent, field in (("title", "title"), ("description", "description"), ("type", "ticket_type"),
                            ("priority", "priority"), ("deadline", "deadline")):
            if sent in data:
                setattr(ticket, field, data[sent])
        ticket.save()
        service.finish_edit(ticket, request.company, request.user, assignees)
        return _saved(ticket)

    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        ticket = _ticket(request, pk)
        if not service.can_delete(ticket, request.user, request.company_role):
            raise ApiError("forbidden", "You can only delete tickets you created.", 403)
        service.delete_ticket(ticket, request.company, request.user)
        return Response(status=204)


class TicketStatusView(CompanyAPIView):
    @extend_schema(request=StatusRequestSerializer, responses={200: TicketSavedSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        ticket = _ticket(request, pk)
        status = request.data.get("status") if isinstance(request.data, dict) else None
        if not isinstance(status, str) or not ticket.can_transition_to(status):
            message = "That is not a valid status."  # the input is not echoed back: it may not even be valid text
            raise ApiError("invalid_status", message, 400, {"status": [message]})
        warning = None
        if status != ticket.status:  # a repeated request must not notify everyone twice
            _, warning = service.change_status(ticket, request.company, request.user, status)
        return _saved(ticket, warning)


class TicketPriorityView(CompanyAPIView):
    @extend_schema(request=PriorityRequestSerializer, responses={200: TicketSavedSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        ticket = _ticket(request, pk)
        priority = _read(PriorityRequestSerializer, request)["priority"]
        if priority != ticket.priority:
            service.change_priority(ticket, request.company, request.user, priority)
        return _saved(ticket)


class TicketAssignView(CompanyAPIView):
    @extend_schema(request=AssignRequestSerializer, responses={200: TicketSavedSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        ticket = _ticket(request, pk)
        ids = _read(AssignRequestSerializer, request)["assignees"]
        users = _people(ids, _assignable(ticket, request.company))
        if {u.pk for u in users} != {u.pk for u in ticket.assignees.all()}:
            service.assign(ticket, request.company, request.user, users)
        return _saved(ticket)


class TicketDeadlineView(CompanyAPIView):
    @extend_schema(request=DeadlineRequestSerializer, responses={200: TicketSavedSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        ticket = _ticket(request, pk)
        deadline = _read(DeadlineRequestSerializer, request)["deadline"]
        if deadline != ticket.deadline:
            service.change_deadline(ticket, request.company, request.user,
                                    timezone.localtime(deadline) if deadline else None)  # history shows India time
        return _saved(ticket)


class TicketFollowView(CompanyAPIView):
    @extend_schema(request=FollowSerializer, responses={200: FollowResultSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        ticket = _ticket(request, pk)
        following = _read(FollowSerializer, request)["following"]
        service.set_following(ticket, request.company, request.user, following)
        return Response(FollowResultSerializer({"following": following, "watcher_count": ticket.watchers.count()}).data)


class TicketBulkDeleteView(CompanyAPIView):
    @extend_schema(request=BulkDeleteRequestSerializer, responses={200: BulkDeleteResultSerializer, **WRITE_ERRORS})
    def post(self, request):
        ids = _read(BulkDeleteRequestSerializer, request)["ids"]
        deleted = service.delete_many(ids, request.company, request.user, request.company_role)
        return Response(BulkDeleteResultSerializer({"deleted": deleted}).data)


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

    @extend_schema(request=CommentRequestSerializer, responses={201: CommentSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        ticket = _ticket(request, pk)
        body = _read(CommentRequestSerializer, request)["body"]
        comment = service.add_comment(ticket, request.company, request.user, body)
        return Response(CommentSerializer(comment).data, status=201)
