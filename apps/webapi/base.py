"""The base every web API view builds on: session cookie, CSRF, JSON only, its own throttles and error shape."""
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import SessionAuthentication
from rest_framework.parsers import JSONParser
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from apps.accounts import throttle
from apps.appauth.access import is_platform_admin
from apps.webapi.errors import ApiError, exception_handler


class SessionAuth(SessionAuthentication):
    """The ordinary session cookie. Naming a header makes DRF answer 401 (not 403) when signed out.
    CSRF is enforced by the parent class for every signed-in write."""

    def authenticate_header(self, request):
        return "Session"


class SessionAuthScheme(OpenApiAuthenticationExtension):
    target_class = SessionAuth
    name = "sessionCookie"

    def get_security_definition(self, auto_schema):
        return {"type": "apiKey", "in": "cookie", "name": "sessionid"}


class _WebThrottle(SimpleRateThrottle):
    def key_for(self, request):
        user = request.user
        # Signed out: REMOTE_ADDR only, like the login throttle. DRF's default trusts X-Forwarded-For, which a
        # caller can change on every request to get a fresh allowance.
        return str(user.pk) if user and user.is_authenticated else throttle.client_ip(request)

    def get_cache_key(self, request, view):
        return f"throttle_{self.scope}_{self.key_for(request)}" if self.applies(request) else None


class AnonThrottle(_WebThrottle):
    scope, rate = "web_anon", "20/min"

    def applies(self, request):
        return not (request.user and request.user.is_authenticated)


class UserThrottle(_WebThrottle):
    scope, rate = "web_user", "600/min"

    def applies(self, request):
        return bool(request.user and request.user.is_authenticated)


class WriteThrottle(_WebThrottle):
    scope, rate = "web_write", "120/min"

    def applies(self, request):
        return request.method not in ("GET", "HEAD", "OPTIONS")


class WebAPIView(APIView):
    authentication_classes = [SessionAuth]
    permission_classes = [IsAuthenticated]
    throttle_classes = [AnonThrottle, UserThrottle, WriteThrottle]
    renderer_classes = [JSONRenderer]
    parser_classes = [JSONParser]

    def get_exception_handler(self):
        return exception_handler


class HasCompany(BasePermission):
    """Company data needs a company. Only a staff user without one gets this far without it."""

    def has_permission(self, request, view):
        if not request.company:
            raise ApiError("no_company", "You are not in a company yet.", 403)
        return True


def require_admin(request):
    if request.company_role not in ("owner", "admin"):
        raise ApiError("forbidden", "Only owners and admins can do this.", 403)


class IsCompanyAdmin(BasePermission):
    def has_permission(self, request, view):
        require_admin(request)
        return True


class IsPlatformAdmin(BasePermission):
    def has_permission(self, request, view):
        if not is_platform_admin(request.user, request.company, request.company_role):
            raise ApiError("forbidden", "Only admins of the main company can do this.", 403)
        return True


class CompanyAPIView(WebAPIView):
    permission_classes = [IsAuthenticated, HasCompany]


class CompanyAdminAPIView(WebAPIView):
    permission_classes = [IsAuthenticated, HasCompany, IsCompanyAdmin]


class PlatformAdminAPIView(WebAPIView):
    """What belongs to the whole install, not one company: CardSnap data and email settings. Never cached."""
    permission_classes = [IsAuthenticated, HasCompany, IsPlatformAdmin]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response
