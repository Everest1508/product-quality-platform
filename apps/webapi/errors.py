"""One error shape for everything under /api/web/: {"code", "message", "fields"?}. Never HTML, never a redirect."""
import logging

from django.http import Http404, JsonResponse
from django.views.csrf import csrf_failure as django_csrf_failure
from django.views.decorators.csrf import csrf_exempt
from rest_framework import exceptions
from rest_framework.response import Response

from apps.accounts.access import NO_WORKSPACE_MESSAGE
from apps.webapi import WEB_API_PREFIX

logger = logging.getLogger("django.request")

CSRF_MESSAGE = "Your page has expired. Reload and try again."


class ApiError(exceptions.APIException):
    def __init__(self, code, message, status, fields=None):
        super().__init__(message)
        self.code, self.message, self.status_code, self.fields = code, message, status, fields


def body(code, message, fields=None):
    return {"code": code, "message": message, **({"fields": fields} if fields else {})}


def exception_handler(exc, context):
    headers = {}
    fields = None
    if isinstance(exc, ApiError):
        status, code, message, fields = exc.status_code, exc.code, exc.message, exc.fields
    elif isinstance(exc, (exceptions.NotAuthenticated, exceptions.AuthenticationFailed)):
        status, code, message = 401, "not_authenticated", "Sign in to continue."
        if getattr(context["request"], "removed_from_workspace", False):
            code, message = "no_workspace", NO_WORKSPACE_MESSAGE
    elif isinstance(exc, exceptions.PermissionDenied):
        status = 403
        if str(exc.detail).startswith("CSRF Failed"):
            code, message = "csrf_failed", CSRF_MESSAGE
        else:
            code, message = "forbidden", "You do not have access to this."
    elif isinstance(exc, (Http404, exceptions.NotFound)):
        status, code, message = 404, "not_found", "Not found."
    elif isinstance(exc, exceptions.Throttled):
        status, code, message = 429, "rate_limited", "Too many requests. Wait a moment and try again."
        if exc.wait:
            headers["Retry-After"] = str(int(exc.wait) + 1)
    elif isinstance(exc, exceptions.ValidationError):
        status, code, message = 400, "invalid", "Check the highlighted fields."
        fields = exc.detail if isinstance(exc.detail, dict) else {"non_field_errors": exc.detail}
    elif isinstance(exc, exceptions.ParseError):
        status, code, message = 400, "invalid_json", "The request is not valid JSON."
    elif isinstance(exc, exceptions.APIException):  # method not allowed, unsupported media type, not acceptable
        status, code, message = exc.status_code, exc.default_code, str(exc.detail)
    else:
        return None  # a real crash: JsonServerErrorMiddleware answers it
    if status == 401:
        headers["WWW-Authenticate"] = "Session"
    return Response(body(code, message, fields), status=status, headers=headers)


@csrf_exempt
def not_found(request, *args, **kwargs):
    """The catch-all: unknown paths (including a missing final slash) are JSON 404s, not HTML pages or redirects."""
    return JsonResponse(body("not_found", "Not found."), status=404)


def csrf_failure(request, reason=""):
    if request.path.startswith(WEB_API_PREFIX):
        return JsonResponse(body("csrf_failed", CSRF_MESSAGE), status=403)
    return django_csrf_failure(request, reason=reason)


class JsonServerErrorMiddleware:
    """A crash under /api/web/ is a JSON 500, also with DEBUG on. It is still logged with its traceback."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        if not request.path.startswith(WEB_API_PREFIX) or isinstance(exception, Http404):
            return None
        logger.error("Internal Server Error: %s", request.path, exc_info=exception, extra={"request": request, "status_code": 500})
        return JsonResponse(body("server_error", "Something went wrong on our side. Try again."), status=500)
