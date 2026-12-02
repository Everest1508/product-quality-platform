"""Repeating reminders (daily, weekdays, weekly, monthly). Anyone can make one for themselves or add teammates."""
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.accounts.models import Membership
from apps.reminders import service
from apps.reminders.models import Reminder
from apps.webapi.base import CompanyAPIView
from apps.webapi.tickets import ERRORS, MAX_ID, WRITE_ERRORS, PersonSerializer, _invalid, _read

ADMIN = ("owner", "admin")


class ReminderSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField()
    note = serializers.CharField()
    frequency = serializers.ChoiceField(choices=Reminder.Frequency.choices)
    weekday = serializers.IntegerField(allow_null=True)
    day_of_month = serializers.IntegerField(allow_null=True)
    time = serializers.TimeField(format="%H:%M", help_text="Office time, HH:MM.")
    active = serializers.BooleanField()
    created_by = PersonSerializer()
    recipients = PersonSerializer(many=True)
    can_edit = serializers.SerializerMethodField(help_text="The maker, or an owner or admin.")

    def get_can_edit(self, reminder) -> bool:
        return reminder.created_by_id == self.context["user"].id or self.context["admin"]


class ReminderListSerializer(serializers.Serializer):
    reminders = ReminderSerializer(many=True)
    people = PersonSerializer(many=True, help_text="Teammates who can be added.")


class ReminderInputSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=120)
    note = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    frequency = serializers.ChoiceField(choices=Reminder.Frequency.choices)
    weekday = serializers.IntegerField(min_value=0, max_value=6, required=False, allow_null=True, default=None)
    day_of_month = serializers.IntegerField(min_value=1, max_value=31, required=False, allow_null=True, default=None)
    time = serializers.TimeField(input_formats=["%H:%M"])
    active = serializers.BooleanField(required=False, default=True)
    recipient_ids = serializers.ListField(child=serializers.IntegerField(min_value=1, max_value=MAX_ID), required=False, default=list, max_length=100,
                                          help_text="Teammates to remind. Leave out to remind only yourself.")


class ReminderPatchSerializer(ReminderInputSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.required = False


def _is_admin(request):
    return Membership.objects.filter(user=request.user, company=request.company, role__in=ADMIN).exists()


def _mine(request):
    return (Reminder.objects.filter(company=request.company).filter(Q(created_by=request.user) | Q(recipients=request.user))
            .distinct().select_related("created_by").prefetch_related("recipients"))


def _answer(request, rows, status=200):
    people = [m.user for m in Membership.objects.filter(company=request.company).select_related("user")]
    ctx = {"user": request.user, "admin": _is_admin(request)}
    return Response({"reminders": ReminderSerializer(rows, many=True, context=ctx).data,
                     "people": PersonSerializer(people, many=True).data}, status=status)


def _recipients(request, ids):
    ids = set(ids) if ids else {request.user.id}
    members = service.teammates(request.company, ids)
    if len(members) != len(ids):
        raise _invalid("recipient_ids", "You can only remind people in this company.")
    return [m.user for m in members]


class ReminderListView(CompanyAPIView):
    @extend_schema(operation_id="reminders_list", responses={200: ReminderListSerializer, **ERRORS})
    def get(self, request):
        return _answer(request, _mine(request))

    @extend_schema(request=ReminderInputSerializer, responses={201: ReminderListSerializer, **WRITE_ERRORS})
    def post(self, request):
        data = _read(ReminderInputSerializer, request)
        problem = service.check(data["frequency"], data["weekday"], data["day_of_month"])
        if problem:
            raise _invalid("frequency", problem)
        people = _recipients(request, data["recipient_ids"])
        reminder = Reminder.objects.create(
            company=request.company, created_by=request.user, title=data["title"].strip(), note=data["note"].strip(),
            frequency=data["frequency"], time=data["time"], active=data["active"],
            weekday=data["weekday"] if data["frequency"] == "weekly" else None,
            day_of_month=data["day_of_month"] if data["frequency"] == "monthly" else None)
        reminder.recipients.set(people)
        return _answer(request, _mine(request), status=201)


class ReminderView(CompanyAPIView):
    def _one(self, request, pk):
        row = get_object_or_404(_mine(request), pk=pk if pk < MAX_ID else 0)
        return row

    @extend_schema(request=ReminderPatchSerializer, responses={200: ReminderListSerializer, **WRITE_ERRORS})
    def patch(self, request, pk):
        """Changes only what is sent. Only the maker or an owner or admin."""
        row = self._one(request, pk)
        if row.created_by_id != request.user.id and not _is_admin(request):
            raise _invalid("title", "Only the person who made it can change it.")
        data = _read(ReminderPatchSerializer, request, partial=True)
        for field in ("title", "note", "frequency", "time", "active", "weekday", "day_of_month"):
            if field in data:
                setattr(row, field, data[field])
        if row.frequency != "weekly":
            row.weekday = None
        if row.frequency != "monthly":
            row.day_of_month = None
        problem = service.check(row.frequency, row.weekday, row.day_of_month)
        if problem:
            raise _invalid("frequency", problem)
        row.last_sent_on = None if {"time", "frequency", "weekday", "day_of_month"} & set(data) else row.last_sent_on
        row.save()
        if "recipient_ids" in data:
            row.recipients.set(_recipients(request, data["recipient_ids"]))
        return _answer(request, _mine(request))

    @extend_schema(responses={200: ReminderListSerializer, **ERRORS})
    def delete(self, request, pk):
        """The maker or an owner or admin deletes it. Anyone else on it just leaves it."""
        row = self._one(request, pk)
        if row.created_by_id == request.user.id or _is_admin(request):
            row.delete()
        else:
            row.recipients.remove(request.user)
        return _answer(request, _mine(request))
