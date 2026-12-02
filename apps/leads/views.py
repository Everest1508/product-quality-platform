import json

from django.http import Http404, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from apps.accounts.models import User
from apps.leads.forms import LeadForm
from apps.leads.models import Lead, LeadWebhook
from apps.notifications.models import Notification
from apps.notifications.service import notify_many


@method_decorator(csrf_exempt, name="dispatch")
class LeadWebhookView(View):
    """Public endpoint the website form posts to. The token is the credential."""

    def post(self, request, token):
        hook = LeadWebhook.objects.filter(token=token).select_related("company").first()
        if not hook:
            raise Http404
        if request.content_type == "application/json":
            try:
                data = json.loads(request.body or b"{}")
            except ValueError:
                data = None
            if not isinstance(data, dict):
                return JsonResponse({"ok": False, "errors": {"body": "Send a JSON object."}}, status=400)
        else:
            data = request.POST
        form = LeadForm(data)
        if not form.is_valid():
            return JsonResponse({"ok": False, "errors": form.errors.get_json_data()}, status=400)
        d = form.cleaned_data
        lead = Lead.objects.create(
            company=hook.company, full_name=d["full_name"], email=d["email"], phone=d["phone"],
            company_name=d["company"], need=d["need"], details=d["details"], is_submission=True,
        )
        admins = User.objects.filter(
            memberships__company=hook.company, memberships__role__in=("owner", "admin")
        )
        notify_many(
            admins, company=hook.company, kind=Notification.Kind.LEAD,
            title=f"New website lead: {lead.full_name}",
            body=lead.company_name or lead.need or lead.email, url="/leads/website/",
        )
        return JsonResponse({"ok": True}, status=201)
