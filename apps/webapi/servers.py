"""Servers that projects are hosted on, for the company's owners and admins. A password goes in and never comes out
here: only Server Operator reads it, through its own signed-in endpoints."""
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.serop import service
from apps.serop.models import SeropSharedServer
from apps.webapi.base import CompanyAdminAPIView
from apps.webapi.errors import ApiError
from apps.webapi.tickets import ERRORS, MAX_ID, WRITE_ERRORS, PersonSerializer, _read


class HostedProjectSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    path = serializers.CharField(source="server_path", allow_blank=True)


class ServerSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    host = serializers.CharField()
    username = serializers.CharField()
    connection_type = serializers.CharField()
    has_password = serializers.SerializerMethodField()
    added_by = PersonSerializer(source="owner")
    created_at = serializers.DateTimeField()
    projects = HostedProjectSerializer(source="products", many=True)

    def get_has_password(self, server) -> bool:
        return bool(server.encrypted_password)


class ServerListSerializer(serializers.Serializer):
    results = ServerSerializer(many=True)


class ServerAddSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, default="", allow_blank=True)
    host = serializers.CharField(required=False, default="", allow_blank=True)
    username = serializers.CharField(required=False, default="", allow_blank=True)
    password = serializers.CharField(required=False, default="", allow_blank=True, write_only=True,
                                     trim_whitespace=False)


class ServerListView(CompanyAdminAPIView):
    @extend_schema(operation_id="servers_list", responses={200: ServerListSerializer, **ERRORS})
    def get(self, request):
        servers = (SeropSharedServer.objects.filter(company=request.company)
                   .select_related("owner").prefetch_related("products"))
        return Response(ServerListSerializer({"results": servers}).data)

    @extend_schema(request=ServerAddSerializer, responses={201: ServerSerializer, **WRITE_ERRORS})
    def post(self, request):
        data = _read(ServerAddSerializer, request)
        password = data.pop("password")
        problems = service.server_problems(data, password)
        if problems:
            raise ApiError("invalid", "Check the highlighted fields.", 400, {k: [v] for k, v in problems.items()})
        server = service.add_server(request.company, request.user, data, password)
        return Response(ServerSerializer(server).data, status=201)


class ServerView(CompanyAdminAPIView):
    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk):
        """Projects hosted on it no longer have a server."""
        server = get_object_or_404(SeropSharedServer, pk=pk if pk < MAX_ID else 0, company=request.company)
        service.remove_server(server, request.user)
        return Response(status=204)
