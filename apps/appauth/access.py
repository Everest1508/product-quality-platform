"""Who may see what belongs to the whole install rather than to one company: CardSnap users and cards,
scan quality, and the outgoing email settings.

"Owner or admin of the current company" is not enough: anyone with an account can create a company
(through the Server Operator API) and so become an owner.
"""
from django.conf import settings
from django.http import HttpResponseForbidden

from apps.accounts.models import Company
from apps.core.mixins import CompanyMemberRequiredMixin

ADMIN_ROLES = ("owner", "admin")


def is_platform_admin(user, company, role):
    """Owners and admins of the main company (`PLATFORM_COMPANY_ID`). With no setting: Django superusers,
    plus the owners and admins while this is the only company."""
    if company is None:
        return False
    main = settings.PLATFORM_COMPANY_ID
    if main:
        return role in ADMIN_ROLES and str(company.pk) == main
    if user.is_superuser:
        return True
    return role in ADMIN_ROLES and not Company.objects.exclude(pk=company.pk).exists()


class PlatformAdminRequiredMixin(CompanyMemberRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if (request.user.is_authenticated and request.company
                and not is_platform_admin(request.user, request.company, request.company_role)):
            return HttpResponseForbidden("Only admins of the main company can open this.")
        return super().dispatch(request, *args, **kwargs)
