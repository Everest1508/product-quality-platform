import json

from django.contrib import messages
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from apps.accounts.models import User
from apps.core.mixins import CompanyAdminRequiredMixin
from apps.core.pagination import paginate
from apps.core.redirects import safe_next
from apps.leads.forms import LeadForm, NewLeadForm
from apps.leads import service
from apps.leads.models import Lead, LeadLog, LeadWebhook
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


class LeadBoardView(CompanyAdminRequiredMixin, View):
    """The sales pipeline: one column per stage, drag a card to move it."""

    def get(self, request):
        service.clear_bell(request.user, request.company)
        columns, leads = service.pipeline(request.company)
        return render(request, "leads/lead_board.html", {"columns": columns, "total": len(leads)})


class LeadCreateView(CompanyAdminRequiredMixin, View):
    def post(self, request):
        form = NewLeadForm(request.POST)
        if form.is_valid():
            lead = service.add_by_hand(request.company, request.user, form.cleaned_data)
            messages.success(request, f"Added {lead.full_name}.")
        else:
            messages.error(request, "Could not add the lead: " + "; ".join(
                f"{f.replace('_', ' ')}: {e[0]}" for f, e in form.errors.items()))
        return redirect("leads:lead_board")


class LeadListView(CompanyAdminRequiredMixin, View):
    def get(self, request):
        hook = service.webhook(request.company)
        leads = Lead.objects.filter(company=request.company).order_by("-created_at")
        page = paginate(request, leads)
        service.clear_bell(request.user, request.company)
        return render(request, "leads/lead_list.html", {
            "page": page,
            "webhook_url": request.build_absolute_uri(f"/api/v1/leads/{hook.token}/"),
        })


class LeadWebhookRotateView(CompanyAdminRequiredMixin, View):
    def post(self, request):
        service.rotate_webhook(request.company)
        messages.success(request, "New webhook URL created. The old one no longer works.")
        return redirect("leads:lead_list")


class LeadDetailView(CompanyAdminRequiredMixin, View):
    """One lead: who they are, what was done on it, and the button that turns it into a project."""

    def get(self, request, pk):
        lead = get_object_or_404(Lead.objects.select_related("product"), pk=pk, company=request.company)
        return render(request, "leads/lead_detail.html", {
            "lead": lead,
            "logs": lead.logs.select_related("author"),
            "log_kinds": [(k, l) for k, l in LeadLog.Kind.choices if k in service.LOGGABLE],
            "statuses": Lead.Status.choices,
        })


class LeadLogView(CompanyAdminRequiredMixin, View):
    """Write down something that happened: a call, an email, a meeting."""

    def post(self, request, pk):
        lead = get_object_or_404(Lead, pk=pk, company=request.company, is_submission=False)
        if service.log_entry(lead, request.user, request.POST.get("kind", ""),
                             request.POST.get("title", ""), request.POST.get("text", "")):
            messages.success(request, "Added to the activity.")
        else:
            messages.error(request, "Write a title or some details first.")
        return redirect("leads:lead_detail", pk=lead.pk)


class LeadStatusView(CompanyAdminRequiredMixin, View):
    """Move a lead to a stage. Quotation sent and Won must come with the amount."""

    def post(self, request, pk):
        lead = get_object_or_404(Lead, pk=pk, company=request.company, is_submission=False)
        status = request.POST.get("status", "")
        amount = service.parse_amount(request.POST.get("amount"))
        reason = request.POST.get("reason", "").strip()[:1000]
        problem = service.move_problem(lead, status, amount, reason)
        error = problem[1] if problem else None
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            if error:
                return JsonResponse({"error": error}, status=400)
            service.set_status(lead, status, request.user, amount, reason)
            return JsonResponse({"ok": True})
        if error:
            messages.error(request, error)
        else:
            service.set_status(lead, status, request.user, amount, reason)
            messages.success(request, f"Moved to {lead.get_status_display().lower()}.")
        return redirect("leads:lead_detail", pk=lead.pk)


class LeadConvertView(CompanyAdminRequiredMixin, View):
    """Won leads can be turned into a project, once."""

    def post(self, request, pk):
        lead = get_object_or_404(Lead, pk=pk, company=request.company, is_submission=False)
        problem = service.convert_problem(lead)
        if problem:
            messages.error(request, problem)
        else:
            product = service.convert(lead, request.user)
            messages.success(request, f"Created the project {product.name}.")
        return redirect("leads:lead_detail", pk=lead.pk)


class LeadPromoteView(CompanyAdminRequiredMixin, View):
    """A website form submission becomes a lead in the pipeline, once an admin says so."""

    def post(self, request, pk):
        submission = get_object_or_404(Lead, pk=pk, company=request.company)
        if not submission.is_submission:
            messages.error(request, "This is already a lead.")
            return redirect("leads:lead_detail", pk=submission.pk)
        service.promote(submission, request.user)
        messages.success(request, f"{submission.full_name} is now a lead.")
        back = safe_next(request.POST.get("next"))
        if back:
            return redirect(back)
        return redirect("leads:lead_detail", pk=submission.pk)


class LeadDeleteView(CompanyAdminRequiredMixin, View):
    """Admins can remove a submission or a lead. Its activity goes with it; a project made from it stays."""

    def post(self, request, pk):
        lead = get_object_or_404(Lead, pk=pk, company=request.company)
        name = lead.full_name
        service.delete_lead(lead, request.user)
        messages.success(request, f"Deleted {name}.")
        return redirect("leads:lead_list")
