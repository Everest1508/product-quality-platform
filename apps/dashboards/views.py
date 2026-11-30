from datetime import datetime, timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from apps.core.pagination import paginate
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View

from apps.core.mixins import CompanyAdminRequiredMixin, CompanyMemberRequiredMixin
from apps.dashboards import quotes, todos as todo_service
from apps.dashboards.models import ActivityLog, Todo
from apps.dashboards.service import (
    audit_log,
    audit_stats,
    report_dates,
    get_personal_dashboard_data,
    get_product_dashboard_data,
    get_summary_report,
)
from apps.products.access import require_product_access
from apps.products.models import Product

User = get_user_model()


def _parse_date(value, default):
    if not value:
        return default
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return default


class DashboardView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        data = get_personal_dashboard_data(request.user, request.company)
        todo_service.notify_overdue(request.user, request.company)
        hour = timezone.localtime().hour
        from apps.core import kudos

        from apps.dsr.service import today_work

        todos = todo_service.sorted_todos(request.user)
        data["todos"] = todos
        data["todo_total"] = len(todos)
        data["todo_done"] = sum(t.done for t in todos)
        data["priority_choices"] = [(str(v), label) for v, label in Todo.Priority.choices]

        data["dsr_today"] = today_work(request.company, request.user, timezone.localdate())
        data["now"] = timezone.localtime()
        data["streak"] = kudos.on_time_streak(request.company, request.user)
        data["milestones"] = kudos.milestones(request.company, request.user)
        data["greeting"] = (
            "Good morning" if hour < 12
            else "Good afternoon" if hour < 18
            else "Good evening"
        )

        if request.headers.get("HX-Request") == "true":
            return render(request, "dashboards/partials/_dashboard_content.html", data)

        # Same line all day for one person, so a reload does not reshuffle it.
        from apps.dashboards import greetings

        data["greetings"] = greetings.as_json_data()
        from apps.dsr.forms import DSREntryForm
        from apps.products.access import accessible_products

        data["dsr_form"] = DSREntryForm(
            id_prefix="hm-dsr",
            products=accessible_products(request.user, request.company).order_by("name"),
        )
        data["quote"] = quotes.pick(seed=timezone.localdate().toordinal() + request.user.pk)
        return render(request, "dashboards/dashboard.html", data)


class QuoteView(CompanyMemberRequiredMixin, View):
    """"Another one": swaps just the quote, without reloading the page."""

    def get(self, request):
        return render(request, "dashboards/partials/_quote.html", {
            "quote": quotes.pick(exclude=request.GET.get("current", "")),
        })


class ProductDashboardView(CompanyMemberRequiredMixin, View):
    def get(self, request, product_pk):
        product = get_object_or_404(
            Product.objects.select_related("company"),
            pk=product_pk,
            company=request.company,
        )
        require_product_access(request, product)
        data = get_product_dashboard_data(request.company, product)

        if request.headers.get("HX-Request") == "true":
            return render(request, "dashboards/partials/_product_dashboard_content.html", data)

        return render(request, "dashboards/product_dashboard.html", data)


class AuditLogView(CompanyAdminRequiredMixin, View):
    def get(self, request):
        qs, date_from, date_to = audit_log(request.company, request.GET)
        category = request.GET.get("category", "").strip().lower()
        preset = request.GET.get("preset", "").strip().lower()
        event_type = request.GET.get("type")
        actor_id = request.GET.get("actor")
        search = request.GET.get("q", "").strip()

        page = paginate(request, qs)

        members = User.objects.filter(memberships__company=request.company).order_by("username")
        event_types = ActivityLog.EventType.choices

        context = {
            "page": page,
            "members": members,
            "event_types": event_types,
            "current_type": event_type,
            "current_actor": actor_id,
            "current_from": date_from,
            "current_to": date_to,
            "current_category": category,
            "current_preset": preset,
            "search": search,
            "stats": audit_stats(request.company),
        }

        if request.headers.get("HX-Request") == "true":
            return render(request, "dashboards/partials/_audit_log_rows.html", context)

        return render(request, "dashboards/audit_log.html", context)


class ReportsView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        today = timezone.localdate()
        start_date, end_date = report_dates(request.GET, today)

        data = get_summary_report(request.company, start_date, end_date, user=request.user)
        data.update({
            "today": today,
            "yesterday": today - timedelta(days=1),
            "week_ago": today - timedelta(days=6),
            "presets": [
                ("Today", today, today),
                ("Yesterday", today - timedelta(days=1), today - timedelta(days=1)),
                ("Last 7 days", today - timedelta(days=6), today),
                ("Last 30 days", today - timedelta(days=29), today),
                ("This month", today.replace(day=1), today),
            ],
        })

        if request.headers.get("HX-Request") == "true":
            return render(request, "dashboards/partials/_report_content.html", data)

        return render(request, "dashboards/reports.html", data)


class TodoMixin(CompanyMemberRequiredMixin):
    def render_list(self, request):
        todos = todo_service.sorted_todos(request.user)
        ctx = {
            "todos": todos,
            "todo_total": len(todos),
            "todo_done": sum(t.done for t in todos),
            "today": timezone.localdate(),
            "priority_choices": [(str(v), label) for v, label in Todo.Priority.choices],
        }
        return render(request, "dashboards/partials/_todos.html", ctx)


class TodoListView(TodoMixin, View):
    def get(self, request):
        if request.headers.get("HX-Request") != "true":
            if "text/html" in request.headers.get("Accept", "") or request.headers.get("Sec-Fetch-Mode") == "navigate":
                return redirect("dashboards:index")
        return self.render_list(request)

    def post(self, request):
        text = request.POST.get("text", "").strip()[:300]
        if text:
            priority = request.POST.get("priority")
            todo_service.add(
                request.user, request.company, text,
                priority=int(priority) if priority in ("1", "2", "3") else None,
                due=_parse_date(request.POST.get("due"), None),
            )
            messages.success(request, f'Added "{text}".')
        else:
            messages.error(request, "To-do text can't be empty.")
        return self.render_list(request)


class TodoToggleView(TodoMixin, View):
    def post(self, request, pk):
        todo = get_object_or_404(Todo, pk=pk, user=request.user)
        try:
            hours = todo_service.parse_time(request.POST.get("hours", "").strip())
        except ValueError:
            hours = None  # the to-do is still ticked off; an unusable time is left out
        todo_service.set_done(todo, request.company, not todo.done, hours)
        time_msg = f" ({todo.hours_display} logged to DSR)" if (todo.done and todo.hours_spent) else ""
        messages.success(
            request,
            f'Marked "{todo.text}" done{time_msg}.' if todo.done else f'Reopened "{todo.text}".',
        )
        return self.render_list(request)


class TodoDeleteView(TodoMixin, View):
    def post(self, request, pk):
        todo = get_object_or_404(Todo, pk=pk, user=request.user)
        text = todo.text
        todo.delete()
        messages.success(request, f'Deleted "{text}".')
        return self.render_list(request)


class TodoClearDoneView(TodoMixin, View):
    def post(self, request):
        removed, _ = Todo.objects.filter(user=request.user, done=True).delete()
        if removed:
            messages.success(
                request,
                f"Cleared {removed} completed to-do{'s' if removed != 1 else ''}.",
            )
        return self.render_list(request)
