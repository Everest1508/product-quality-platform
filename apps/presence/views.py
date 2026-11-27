import json

from django.http import JsonResponse
from django.views.decorators.http import require_POST

from apps.presence import service


@require_POST
def beat(request):
    """HTTP stand-in for the presence socket.

    A tab falls back to this when its WebSocket cannot connect, which happens
    behind a proxy that does not forward the Upgrade header. It does what the
    socket does: records that this tab is here and returns who else is. It is a
    POST because it writes, so Django's CSRF check applies as usual.
    """
    if not request.user.is_authenticated:
        return JsonResponse({"error": "sign in"}, status=401)
    company = getattr(request, "company", None)
    if company is None:
        return JsonResponse({"error": "no workspace"}, status=403)

    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        body = {}
    return JsonResponse({"users": service.beat(request.user, company, body)})
