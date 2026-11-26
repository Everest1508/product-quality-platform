from django.urls import path, re_path
from drf_spectacular.views import SpectacularAPIView
from rest_framework.renderers import JSONRenderer

from apps.webapi import error_groups, home, inbox, products, profile, reports, session, team, tickets, todos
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
    path("v1/home/", home.HomeView.as_view()),
    path("v1/products/", products.ProductListView.as_view()),
    path("v1/products/<int:pk>/", products.ProductDetailView.as_view()),
    path("v1/errors/", error_groups.ErrorListView.as_view()),
    path("v1/errors/<int:pk>/", error_groups.ErrorDetailView.as_view()),
    path("v1/errors/<int:pk>/occurrences/", error_groups.ErrorOccurrencesView.as_view()),
    path("v1/errors/<int:pk>/status/", error_groups.ErrorStatusView.as_view()),
    path("v1/errors/<int:pk>/resolve/", error_groups.ErrorResolveView.as_view()),
    path("v1/errors/<int:pk>/ignore/", error_groups.ErrorIgnoreView.as_view()),
    path("v1/errors/<int:pk>/convert-to-ticket/", error_groups.ErrorConvertView.as_view()),
    path("v1/search/", inbox.SearchView.as_view()),
    path("v1/notifications/", inbox.NotificationListView.as_view()),
    path("v1/notifications/<int:pk>/read/", inbox.NotificationReadView.as_view()),
    path("v1/notifications/read-all/", inbox.NotificationReadAllView.as_view()),
    path("v1/team/", team.TeamListView.as_view()),
    path("v1/team/<int:pk>/", team.TeamMemberView.as_view()),
    path("v1/profile/", profile.ProfileView.as_view()),
    path("v1/profile/notifications/", profile.NotificationSwitchView.as_view()),
    path("v1/profile/apps/", profile.ConnectedAppListView.as_view()),
    path("v1/profile/apps/<int:pk>/", profile.ConnectedAppView.as_view()),
    path("v1/todos/", todos.TodoListView.as_view()),
    path("v1/todos/<int:pk>/", todos.TodoView.as_view()),
    path("v1/todos/<int:pk>/done/", todos.TodoDoneView.as_view()),
    path("v1/todos/clear-done/", todos.TodoClearDoneView.as_view()),
    path("v1/reports/", reports.ReportListView.as_view()),
    path("v1/reports/<slug:key>/", reports.ReportView.as_view()),
    path("v1/schema/", SchemaView.as_view()),
    re_path(r"^.*$", not_found),  # must stay last
]
