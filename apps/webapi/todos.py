"""Your private to-do list. Only its owner can read or change a to-do, whatever their role."""
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.dashboards import todos as service
from apps.dashboards.models import Todo
from apps.webapi.base import CompanyAPIView
from apps.webapi.tickets import ERRORS, MAX_ID, WRITE_ERRORS, _invalid, _read


class TodoSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    text = serializers.CharField()
    priority = serializers.IntegerField(help_text="1 low, 2 medium, 3 high.")
    due = serializers.DateField(allow_null=True)
    done = serializers.BooleanField()
    is_overdue = serializers.SerializerMethodField(help_text="Not done and past its day (India time).")
    completed_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()
    hours_spent = serializers.DecimalField(max_digits=5, decimal_places=2, allow_null=True)
    suggested_time = serializers.CharField(source="suggested_time_input",
                                           help_text="What to prefill the time box with when finishing it.")

    def get_is_overdue(self, todo) -> bool:
        return bool(todo.due and todo.due < timezone.localdate() and not todo.done)


class TodoListSerializer(serializers.Serializer):
    todos = TodoSerializer(many=True, help_text="Open first: overdue, then priority, then soonest due.")


class TodoCreateSerializer(serializers.Serializer):
    text = serializers.CharField(max_length=300)
    priority = serializers.IntegerField(min_value=1, max_value=3, required=False, default=None, allow_null=True)
    due = serializers.DateField(required=False, default=None, allow_null=True)


class TodoDoneSerializer(serializers.Serializer):
    done = serializers.BooleanField()
    hours = serializers.CharField(required=False, allow_blank=True, default="",
                                  help_text="Time spent when finishing: 1h 30m, 45m or 1.5. It goes on today's DSR.")


class DeletedSerializer(serializers.Serializer):
    deleted = serializers.IntegerField()


def _todo(request, pk):
    return get_object_or_404(Todo, pk=pk if pk < MAX_ID else 0, user=request.user)


def _one(todo, status=200):
    todo.refresh_from_db()
    return Response(TodoSerializer(todo).data, status=status)


class TodoListView(CompanyAPIView):
    @extend_schema(operation_id="todos_list", responses={200: TodoListSerializer, **ERRORS})
    def get(self, request):
        return Response(TodoListSerializer({"todos": service.sorted_todos(request.user)}).data)

    @extend_schema(request=TodoCreateSerializer, responses={201: TodoSerializer, **WRITE_ERRORS})
    def post(self, request):
        data = _read(TodoCreateSerializer, request)
        todo = service.add(request.user, request.company, data["text"], priority=data["priority"], due=data["due"])
        return _one(todo, status=201)


class TodoDoneView(CompanyAPIView):
    @extend_schema(request=TodoDoneSerializer, responses={200: TodoSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        """Sets done or not done (not a toggle). Sending the current state changes nothing, time included."""
        todo = _todo(request, pk)
        data = _read(TodoDoneSerializer, request)
        try:
            hours = service.parse_time(data["hours"])
        except ValueError as error:
            raise _invalid("hours", str(error))
        if data["done"] != todo.done:
            service.set_done(todo, request.company, data["done"], hours)
        return _one(todo)


class TodoView(CompanyAPIView):
    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        _todo(request, pk).delete()
        return Response(status=204)


class TodoClearDoneView(CompanyAPIView):
    @extend_schema(request=None, responses={200: DeletedSerializer, **ERRORS})
    def post(self, request):
        deleted, _ = Todo.objects.filter(user=request.user, done=True).delete()
        return Response(DeletedSerializer({"deleted": deleted}).data)
