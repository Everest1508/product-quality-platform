from django.urls import path, re_path
from drf_spectacular.views import SpectacularAPIView
from rest_framework.renderers import JSONRenderer

from apps.webapi import session, tickets
from apps.webapi.base import SessionAuth, WebAPIView
from apps.webapi.errors import exception_handler, not_found


class SchemaView(SpectacularAPIView):
    """The OpenAPI schema, for signed-in people. `manage.py spectacular` writes the same thing to a file."""
    authentication_classes = [SessionAuth]
    permission_classes = WebAPIView.permission_classes
    throttle_classes = WebAPIView.throttle_classes

    def get_exception_handler(self):
        return exception_handler

    def handle_exception(self, exc):  # the schema itself is YAML, its errors are JSON like every other
        self.request.accepted_renderer, self.request.accepted_media_type = JSONRenderer(), "application/json"
        return super().handle_exception(exc)


urlpatterns = [
    path("v1/session/", session.SessionView.as_view()),
    path("v1/session/login/", session.LoginView.as_view()),
    path("v1/session/logout/", session.LogoutView.as_view()),
    path("v1/session/company/", session.CompanySwitchView.as_view()),
    path("v1/meta/", tickets.MetaView.as_view()),
    path("v1/tickets/", tickets.TicketListView.as_view()),
    path("v1/tickets/filters/", tickets.TicketFiltersView.as_view()),
    path("v1/tickets/<int:pk>/", tickets.TicketDetailView.as_view()),
    path("v1/tickets/<int:pk>/comments/", tickets.TicketCommentsView.as_view()),
    path("v1/tickets/<int:pk>/status/", tickets.TicketStatusView.as_view()),
    path("v1/tickets/<int:pk>/priority/", tickets.TicketPriorityView.as_view()),
    path("v1/tickets/<int:pk>/assign/", tickets.TicketAssignView.as_view()),
    path("v1/tickets/<int:pk>/deadline/", tickets.TicketDeadlineView.as_view()),
    path("v1/tickets/<int:pk>/follow/", tickets.TicketFollowView.as_view()),
    path("v1/tickets/people/", tickets.TicketPeopleView.as_view()),
    path("v1/tickets/bulk-delete/", tickets.TicketBulkDeleteView.as_view()),
    path("v1/schema/", SchemaView.as_view()),
    re_path(r"^.*$", not_found),  # must stay last
]
