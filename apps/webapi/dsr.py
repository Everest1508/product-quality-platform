"""The daily status report. Everyone has their own sheet; owners and admins can read and fix anyone's.

Today is open to everyone, earlier days only to owners and admins, future days to nobody. Those rules, the
entry form, suggestions and every change are `apps.dsr.service`, shared with the HTML pages and the DSR tool.
"""
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.dsr.summary import log_summary, sheet_summary
from apps.accounts.models import Membership
from apps.dsr import service
from apps.dsr.models import DSREntry
from apps.products.access import accessible_products
from apps.webapi.base import CompanyAPIView
from apps.webapi.errors import ApiError
from apps.webapi.tickets import (ERRORS, MAX_ID, WRITE_ERRORS, NamedSerializer, PersonSerializer, _invalid,
                                 _read)

LOG_LIMIT = 500


class EntryTicketSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    key = serializers.CharField()


class EntrySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    date = serializers.DateField()
    user = PersonSerializer()
    task_name = serializers.CharField()
    product = NamedSerializer(allow_null=True)
    ticket = EntryTicketSerializer(allow_null=True)
    category = serializers.ChoiceField(choices=DSREntry.Category.choices)
    status = serializers.ChoiceField(choices=DSREntry.Status.choices)
    hours_spent = serializers.DecimalField(max_digits=8, decimal_places=2)
    notes = serializers.CharField(allow_blank=True)
    is_auto_logged = serializers.BooleanField()
    unverified = serializers.BooleanField(help_text="Typed in through the DSR tool with nothing to back it.")
    needs_time = serializers.BooleanField(help_text="A long-open ticket waiting for the time actually worked.")
    elapsed = serializers.SerializerMethodField(help_text="How long the ticket was open; blank if unknown.")
    can_edit = serializers.SerializerMethodField(help_text="Whether you can change or delete it now.")

    def get_elapsed(self, entry) -> str:
        return service.elapsed_label(entry)

    def get_can_edit(self, entry) -> bool:
        request, privileged = self.context["request"], self.context["privileged"]
        return ((entry.user_id == request.user.pk or privileged)
                and service.submission_window(entry.date, privileged)[0])


class TodayWorkSerializer(serializers.Serializer):
    logged = serializers.CharField()
    basis = serializers.CharField(help_text="Time at work today, or a full working day with no punch.")
    basis_word = serializers.CharField()
    left = serializers.CharField()
    percent = serializers.IntegerField()
    on_clock = serializers.BooleanField()
    no_punch = serializers.BooleanField()


class TeamDaySerializer(serializers.Serializer):
    person = PersonSerializer()
    total_hours = serializers.DecimalField(max_digits=10, decimal_places=2)
    entries = serializers.IntegerField()
    completed = serializers.IntegerField()


class SheetSerializer(serializers.Serializer):
    date = serializers.DateField()
    person = PersonSerializer()
    can_edit = serializers.BooleanField(help_text="Whether you can add to this day.")
    locked_reason = serializers.CharField(allow_blank=True)
    entries = EntrySerializer(many=True)
    total_hours = serializers.DecimalField(max_digits=10, decimal_places=2)
    summary_text = serializers.CharField(help_text="For the Copy summary button.")
    today_work = TodayWorkSerializer(allow_null=True, help_text="Only on today's sheet.")
    team = TeamDaySerializer(many=True, help_text="Everyone's totals for the day; owners and admins only.")


class LogDaySerializer(serializers.Serializer):
    date = serializers.DateField()
    hours = serializers.DecimalField(max_digits=12, decimal_places=2)
    entries = EntrySerializer(many=True)


class LogSerializer(serializers.Serializer):
    range = serializers.CharField(help_text="today, yesterday, 7d, 30d, day or custom.")
    start = serializers.DateField()
    end = serializers.DateField()
    days = LogDaySerializer(many=True, help_text="Newest first.")
    count = serializers.IntegerField()
    completed = serializers.IntegerField()
    total_hours = serializers.DecimalField(max_digits=12, decimal_places=2)
    truncated = serializers.BooleanField(help_text=f"More than {LOG_LIMIT} rows; only those are here.")
    summary_text = serializers.CharField(help_text="For the Copy summary button.")


class SuggestionSerializer(serializers.Serializer):
    ticket_id = serializers.IntegerField(source="number")
    key = serializers.CharField()
    title = serializers.CharField()
    product = serializers.CharField(allow_blank=True)
    did = serializers.CharField(help_text="What you did on it that day.")
    hours = serializers.DecimalField(max_digits=6, decimal_places=2, help_text="A guess to prefill the box.")
    category = serializers.CharField()
    status = serializers.CharField()


class SuggestionListSerializer(serializers.Serializer):
    suggestions = SuggestionSerializer(many=True)


class AddedSerializer(serializers.Serializer):
    added = serializers.IntegerField()
    message = serializers.CharField()


class WhoSerializer(serializers.Serializer):
    user_id = serializers.IntegerField(required=False, max_value=MAX_ID,
                                       help_text="Owners and admins, for a colleague. Default you.")


class DayWriteSerializer(WhoSerializer):
    date = serializers.CharField(required=False, allow_blank=True, help_text="YYYY-MM-DD. Default today.")


class EntryEditSerializer(serializers.Serializer):
    """On PATCH send only what changes."""
    task_name = serializers.CharField(required=False, allow_blank=True)
    product = serializers.IntegerField(required=False, allow_null=True, max_value=MAX_ID)
    category = serializers.CharField(required=False)
    status = serializers.CharField(required=False)
    hours = serializers.CharField(required=False, allow_blank=True, help_text="1h 30m, 45m or 1.5. At most 24.")
    notes = serializers.CharField(required=False, allow_blank=True)


class EntryCreateSerializer(DayWriteSerializer, EntryEditSerializer):
    pass


class SuggestionAddSerializer(DayWriteSerializer):
    ticket_id = serializers.IntegerField(max_value=MAX_ID)
    hours = serializers.CharField(allow_blank=True)


WHO = OpenApiParameter("user_id", str, description="Owners and admins, for a colleague.")
DAY = OpenApiParameter("date", str, description="YYYY-MM-DD, default today.")


def _target(request, raw):
    """Whose sheet: yours, or a colleague's for owners and admins."""
    if raw in (None, "") or str(raw) == str(request.user.pk):
        return request.user
    if not service.is_privileged(request.user, request.company):
        raise ApiError("forbidden", "Only owners and admins can open someone else's DSR.", 403)
    raw = str(raw)
    pk = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 18 else 0
    return get_object_or_404(Membership.objects.select_related("user"), user_id=pk, company=request.company).user


def _open_day(day, privileged):
    can, reason = service.submission_window(day, privileged)
    if not can:
        raise ApiError("forbidden", reason, 403)


def _write_day(raw):
    day = service.parse_day(raw, None) if raw else timezone.localdate()
    if day is None:
        raise _invalid("date", "Use a date like 2026-11-27.")
    return day


def _context(request):
    return {"request": request, "privileged": service.is_privileged(request.user, request.company)}


def _form_error(form):
    fields = {("hours" if k == "hours_spent" else k): [str(e) for e in v] for k, v in form.errors.items()}
    return ApiError("invalid", "Check the highlighted fields.", 400, fields)


def _form_data(data):
    """The website's form calls the typed time `hours_spent`."""
    out = {k: ("" if v is None else v) for k, v in data.items() if k not in ("user_id", "date", "hours")}
    if "hours" in data:
        out["hours_spent"] = data["hours"]
    return out


def _entry_response(request, entry, status=200):
    entry = DSREntry.objects.select_related("user", "product", "ticket__product").get(pk=entry.pk)
    return Response(EntrySerializer(entry, context=_context(request)).data, status=status)


def _mine_or_managed(request, pk):
    entry = get_object_or_404(DSREntry.objects.select_related("user"), pk=pk if pk < MAX_ID else 0,
                              company=request.company)
    privileged = service.is_privileged(request.user, request.company)
    if entry.user_id != request.user.pk and not privileged:
        raise ApiError("not_found", "Not found.", 404)
    _open_day(entry.date, privileged)
    return entry


def _total(entries):
    return sum((e.hours_spent for e in entries), Decimal("0.00"))


class SheetView(CompanyAPIView):
    @extend_schema(operation_id="dsr_sheet", parameters=[DAY, WHO], responses={200: SheetSerializer, **ERRORS})
    def get(self, request):
        today = timezone.localdate()
        day = service.parse_day(request.GET.get("date"), today)
        person = _target(request, request.GET.get("user_id"))
        context = _context(request)
        entries = list(DSREntry.objects.filter(company=request.company, user=person, date=day)
                       .select_related("user", "product", "ticket__product"))
        can, reason = service.submission_window(day, context["privileged"])
        team = []
        if context["privileged"]:
            on_day = Q(user__dsr_entries__company=request.company, user__dsr_entries__date=day)
            members = (Membership.objects.filter(company=request.company).select_related("user")
                       .annotate(total=Sum("user__dsr_entries__hours_spent", filter=on_day),
                                 rows=Count("user__dsr_entries", filter=on_day),
                                 done=Count("user__dsr_entries",
                                            filter=on_day & Q(user__dsr_entries__status="completed")))
                       .order_by("user__username"))
            team = [{"person": m.user, "total_hours": m.total or 0, "entries": m.rows, "completed": m.done}
                    for m in members]
        return Response(SheetSerializer({
            "date": day, "person": person, "can_edit": can, "locked_reason": reason, "entries": entries,
            "total_hours": _total(entries), "summary_text": sheet_summary(person, day, entries),
            "today_work": service.today_work(request.company, person, today) if day == today else None,
            "team": team,
        }, context=context).data)

    @extend_schema(request=EntryCreateSerializer, responses={201: EntrySerializer, **WRITE_ERRORS})
    def post(self, request):
        data = _read(EntryCreateSerializer, request)
        person = _target(request, data.get("user_id"))
        day = _write_day(data.get("date"))
        _open_day(day, service.is_privileged(request.user, request.company))
        fields = {"category": DSREntry.Category.TICKET, "status": DSREntry.Status.COMPLETED, **_form_data(data)}
        entry, form = service.add_entry(request.company, request.user, person, day, fields,
                                        accessible_products(person, request.company))
        if entry is None:
            raise _form_error(form)
        return _entry_response(request, entry, status=201)


class EntryView(CompanyAPIView):
    @extend_schema(request=EntryEditSerializer, responses={200: EntrySerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        entry = _mine_or_managed(request, pk)
        changes = _form_data(_read(EntryEditSerializer, request, partial=True))
        if changes:
            saved, form = service.update_entry(request.company, request.user, entry, changes,
                                               accessible_products(entry.user, request.company))
            if saved is None:
                raise _form_error(form)
        return _entry_response(request, entry)

    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        service.delete_entry(request.company, request.user, _mine_or_managed(request, pk))
        return Response(status=204)


class LogView(CompanyAPIView):
    @extend_schema(
        parameters=[OpenApiParameter("range", str, enum=["today", "yesterday", "7d", "30d"], description="Default 7d."),
                    DAY, OpenApiParameter("from", str), OpenApiParameter("to", str, description="Up to a year."),
                    OpenApiParameter("user_id", str, description="Owners and admins: a member's id, or all."),
                    OpenApiParameter("q", str),
                    OpenApiParameter("export", str, enum=["csv"], description="Answers the file. Use a plain link.")],
        responses={200: LogSerializer, **ERRORS})
    def get(self, request):
        today = timezone.localdate()
        name, start, end = service.log_range(request.GET, today)
        context = _context(request)
        who = request.GET.get("user_id")
        if who == "all":
            if not context["privileged"]:
                raise ApiError("forbidden", "Only owners and admins can see everyone's DSR.", 403)
            person = None
        else:
            person = _target(request, who)
        qs = service.log_entries(request.company, person, start, end, request.GET.get("q"))
        total_rows = qs.count()
        entries = list(qs[:LOG_LIMIT])
        if request.GET.get("export") == "csv":
            return service.log_csv(entries, start, end)
        days = {}
        for entry in entries:
            days.setdefault(entry.date, []).append(entry)
        return Response(LogSerializer({
            "range": name, "start": start, "end": end,
            "days": [{"date": d, "hours": _total(rows), "entries": rows} for d, rows in days.items()],
            "count": len(entries), "completed": sum(1 for e in entries if e.status == "completed"),
            "total_hours": _total(entries), "truncated": total_rows > LOG_LIMIT,
            "summary_text": log_summary(entries, person is None),
        }, context=context).data)


class SuggestionListView(CompanyAPIView):
    @extend_schema(parameters=[DAY, WHO], responses={200: SuggestionListSerializer, **ERRORS})
    def get(self, request):
        """Tickets worked on that day that are not on the sheet yet. Empty for a day you cannot add to."""
        day = service.parse_day(request.GET.get("date"), timezone.localdate())
        person = _target(request, request.GET.get("user_id"))
        can, _ = service.submission_window(day, service.is_privileged(request.user, request.company))
        rows = service.suggestions(request.company, person, day) if can else []
        return Response(SuggestionListSerializer({"suggestions": rows}).data)


class SuggestionAddView(CompanyAPIView):
    @extend_schema(request=SuggestionAddSerializer, responses={201: EntrySerializer, **WRITE_ERRORS})
    def post(self, request):
        data = _read(SuggestionAddSerializer, request)
        person = _target(request, data.get("user_id"))
        day = _write_day(data.get("date"))
        _open_day(day, service.is_privileged(request.user, request.company))
        entry, message = service.add_suggested(request.company, request.user, person, day, data["ticket_id"],
                                               data["hours"])
        if entry is None:
            raise _invalid("ticket_id" if message.startswith("That ticket") else "hours", message)
        return _entry_response(request, entry, status=201)


class SuggestionAddAllView(CompanyAPIView):
    @extend_schema(request=WhoSerializer, responses={200: AddedSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Adds every suggestion for today at its suggested hours."""
        data = _read(WhoSerializer, request)
        person = _target(request, data.get("user_id"))
        entries, message = service.add_all_suggested(request.company, request.user, person, timezone.localdate())
        return Response(AddedSerializer({"added": len(entries), "message": message}).data)
