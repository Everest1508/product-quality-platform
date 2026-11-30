"""The Servers page's changes, shared by the HTML page and the web API. Callers check owner or admin first."""
from apps.dashboards.service import log_activity
from apps.serop.models import SeropSharedServer
from apps.serop.views import _fernet


def server_problems(values, password):
    """{field: why} for a new server; empty when it can be added."""
    problems = {}
    for field in ("name", "host", "username"):
        limit = SeropSharedServer._meta.get_field(field).max_length
        if not values[field]:
            problems[field] = "This is required."
        elif len(values[field]) > limit:
            problems[field] = f"Use at most {limit} characters."
    if not password:
        problems["password"] = "This is required."
    return problems


def add_server(company, actor, values, password):
    """The password is encrypted on the way in and never shown again."""
    server = SeropSharedServer.objects.create(
        company=company, owner=actor, connection_type="password",
        encrypted_password=_fernet().encrypt(password.encode()).decode(), **values,
    )
    log_activity(company, "server_added", f"Server '{server.name}' added", actor=actor,
                 target_content_type="serop_server", target_object_id=server.pk)
    return server


def remove_server(server, actor):
    pk, name, company = server.pk, server.name, server.company
    server.delete()
    log_activity(company, "server_removed", f"Server '{name}' removed", actor=actor,
                 target_content_type="serop_server", target_object_id=pk)
    return name
