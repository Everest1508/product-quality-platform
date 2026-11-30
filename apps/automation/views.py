from django.contrib import messages
from apps.core.pagination import paginate
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from apps.automation.forms import AutoTicketRuleForm
from apps.automation import service
from apps.automation.models import AutoTicketLog
from apps.core.mixins import CompanyMemberRequiredMixin
from apps.products.access import accessible_rules


class RuleListView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        rules = accessible_rules(request.user, request.company)
        search = request.GET.get("q", "").strip()
        trigger = request.GET.get("trigger")
        active = request.GET.get("active")
        sort = request.GET.get("sort", "-created")
        qs = service.filter_rules(request, rules.select_related("product", "assign_to"))

        page = paginate(request, qs)

        recent_logs = AutoTicketLog.objects.filter(rule__in=rules).select_related("rule", "ticket")[:10]

        if request.headers.get("HX-Request") == "true":
            return render(request, "automation/partials/_rule_list_body.html", {
                "page": page,
            })

        return render(request, "automation/rule_list.html", {
            "page": page,
            "recent_logs": recent_logs,
            "search": search,
            "current_trigger": trigger,
            "current_active": active,
            "current_sort": sort,
        })


class RuleCreateView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        form = AutoTicketRuleForm(company=request.company, user=request.user)
        return render(request, "automation/rule_form.html", {"form": form})

    def post(self, request):
        form = AutoTicketRuleForm(request.POST, company=request.company, user=request.user)
        if form.is_valid():
            rule = service.save_rule(form, request.company, request.user)
            messages.success(request, f"Rule '{rule.name}' created.")
            return redirect("automation:rule_list")
        return render(request, "automation/rule_form.html", {"form": form})


class RuleEditView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        rule = get_object_or_404(accessible_rules(request.user, request.company), pk=pk)
        form = AutoTicketRuleForm(instance=rule, company=request.company, user=request.user)
        return render(request, "automation/rule_form.html", {"form": form, "editing": True, "rule": rule})

    def post(self, request, pk):
        rule = get_object_or_404(accessible_rules(request.user, request.company), pk=pk)
        form = AutoTicketRuleForm(request.POST, instance=rule, company=request.company, user=request.user)
        if form.is_valid():
            service.save_rule(form, request.company, request.user)
            messages.success(request, f"Rule '{rule.name}' updated.")
            return redirect("automation:rule_list")
        return render(request, "automation/rule_form.html", {"form": form, "editing": True, "rule": rule})


class RuleDeleteView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        rule = get_object_or_404(accessible_rules(request.user, request.company), pk=pk)
        name = rule.name
        service.delete_rule(rule, request.user)
        messages.success(request, f"Rule '{name}' deleted.")
        return redirect("automation:rule_list")


class RuleToggleView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        rule = get_object_or_404(accessible_rules(request.user, request.company), pk=pk)
        status = service.set_active(rule, not rule.is_active, request.user)
        messages.success(request, f"Rule '{rule.name}' {status}.")

        if request.headers.get("HX-Request") == "true":
            return render(request, "automation/partials/_rule_row.html", {"rule": rule})
        return redirect("automation:rule_list")
