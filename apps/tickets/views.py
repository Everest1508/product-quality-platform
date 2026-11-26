from django.contrib import messages
from django.contrib.auth import get_user_model
from apps.core.pagination import paginate
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from apps.core.mixins import CompanyMemberRequiredMixin
from apps.products.access import (
    accessible_products,
    accessible_tickets,
    require_ticket_access,
)
from apps.products.models import Product
from apps.core.timefmt import t12
from apps.tickets.forms import error_summary, TicketCommentForm, TicketCreateForm, TicketDeadlineForm, TicketEditForm
from apps.tickets import mentions, service
from apps.tickets.models import Ticket
from apps.tickets.queries import OPEN_EXCLUDED, apply_ticket_filters, filter_status, sort_tickets, ticket_activity

User = get_user_model()


def _ticket_redirect(ticket):
    """Return (url_name, kwargs) pointing to the right detail page."""
    if ticket.product_id:
        return "products:product_ticket_detail", {"pk": ticket.product_id, "ticket_pk": ticket.pk}
    return "tickets:ticket_detail", {"pk": ticket.pk}


class TicketListView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        qs = accessible_tickets(request.user, request.company).select_related("product", "assigned_to", "created_by").prefetch_related("assignees")
        qs, ctx = apply_ticket_filters(request, qs)

        status = request.GET.get("status")
        qs = filter_status(request, qs)
        qs = sort_tickets(request, qs, default=("-created_at",))

        page = paginate(request, qs)
        from apps.notifications import reads
        page.object_list = reads.flag(page.object_list, request.user, "ticket")
        open_count = qs.exclude(status__in=OPEN_EXCLUDED).count()

        if request.headers.get("HX-Request") == "true":
            return render(request, "tickets/partials/_ticket_list_results.html", {
                "page": page, "open_count": open_count,
            })

        members = User.objects.filter(memberships__company=request.company).order_by("username")
        products = accessible_products(request.user, request.company).order_by("name")
        return render(request, "tickets/ticket_list.html", {
            **ctx,
            "page": page,
            "open_count": open_count,
            "members": members,
            "products": products,
            "current_status": status,
            "status_choices": Ticket.Status.choices,
        })


KANBAN_CARDS_PER_COLUMN = 30


class TicketKanbanView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        qs = accessible_tickets(request.user, request.company).select_related("product", "assigned_to", "created_by").prefetch_related("assignees")
        qs, ctx = apply_ticket_filters(request, qs)
        qs = sort_tickets(request, qs, default=("-created_at",))

        show_all = request.GET.get("all") == "1"
        columns = []
        for v, label in Ticket.Status.choices:
            every = list(qs.filter(status=v))
            # Drawing hundreds of cards made the page over 1 MB; the rest are one click away.
            shown = every if show_all else every[:KANBAN_CARDS_PER_COLUMN]
            columns.append({"key": v, "label": label, "tickets": shown, "count": len(every), "more": len(every) - len(shown)})
        total = sum(c["count"] for c in columns)
        open_count = sum(c["count"] for c in columns if c["key"] not in OPEN_EXCLUDED)

        if request.headers.get("HX-Request") == "true":
            return render(request, "tickets/partials/_kanban_columns.html", {
                "columns": columns, "total": total, "open_count": open_count,
            })

        members = User.objects.filter(memberships__company=request.company).order_by("username")
        products = accessible_products(request.user, request.company).order_by("name")
        return render(request, "tickets/ticket_kanban.html", {
            **ctx,
            "columns": columns,
            "members": members,
            "products": products,
            "total": total,
            "open_count": open_count,
        })


class TicketCreateView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        # `?product=<id>` pre-selects a product, but only one this person can open.
        initial = {}
        wanted = request.GET.get("product", "")
        if wanted.isdigit():
            from apps.products.access import accessible_products

            product = accessible_products(request.user, request.company).filter(pk=int(wanted)).first()
            if product:
                initial["product"] = product.pk
        form = TicketCreateForm(company=request.company, user=request.user, initial=initial)
        return render(request, "tickets/ticket_form.html", {"form": form})

    def post(self, request):
        # The page offers every member as an assignee whatever the product, so the form must too;
        # people without access to the chosen product are dropped below, with a warning.
        form = TicketCreateForm(request.POST, company=request.company, user=request.user)
        if form.is_valid():
            ticket = form.save(commit=False)
            skipped = service.create_ticket(ticket, request.company, request.user, form.cleaned_data["assignees"])
            if skipped:
                messages.warning(request, service.skipped_message(ticket, skipped))
            messages.success(request, f"Ticket {ticket.key} created.")
            return redirect("tickets:ticket_detail", pk=ticket.pk)
        messages.error(request, error_summary(form))
        return render(request, "tickets/ticket_form.html", {"form": form})


class TicketEditView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        ticket = get_object_or_404(Ticket, pk=pk, company=request.company)
        require_ticket_access(request, ticket)
        form = TicketEditForm(instance=ticket)
        assignee_selected_ids = [str(a.pk) for a in ticket.assignees.all()]
        return render(request, "tickets/ticket_form.html", {
            "form": form,
            "ticket": ticket,
            "editing": True,
            "assignee_selected_ids": assignee_selected_ids,
        })

    def post(self, request, pk):
        ticket = get_object_or_404(Ticket, pk=pk, company=request.company)
        require_ticket_access(request, ticket)
        form = TicketEditForm(request.POST, instance=ticket)
        if form.is_valid():
            ticket = form.save(commit=False)  # not the assignees yet, so the newly added ones get told
            ticket.save()
            service.finish_edit(ticket, request.company, request.user, form.cleaned_data["assignees"])
            messages.success(request, f"Ticket {ticket.key} updated.")
            url_name, kwargs = _ticket_redirect(ticket)
            return redirect(url_name, **kwargs)
        messages.error(request, error_summary(form))
        assignee_selected_ids = request.POST.getlist("assignees")
        return render(request, "tickets/ticket_form.html", {
            "form": form,
            "ticket": ticket,
            "editing": True,
            "assignee_selected_ids": assignee_selected_ids,
        })


class TicketDetailView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        ticket = get_object_or_404(
            Ticket.objects.select_related("product", "assigned_to", "created_by", "linked_error_group"),
            pk=pk,
            company=request.company,
        )
        require_ticket_access(request, ticket)
        from apps.notifications import reads
        reads.mark(request.user, "ticket", ticket)
        comments = ticket.comments.select_related("author").prefetch_related("mentions").all()
        comment_form = TicketCommentForm()

        members = User.objects.filter(
            memberships__company=request.company
        ).order_by("username")
        if ticket.product:
            from apps.products.access import product_users
            members = product_users(ticket.product, request.company)

        events = list(ticket_activity(ticket, request.company))
        return render(request, "tickets/ticket_detail.html", {
            "events": events,
            "ticket": ticket,
            "comments": comments,
            "comment_form": comment_form,
            "mention_candidates": mentions.candidates_json(ticket, request.company),
            "following": ticket.watchers.filter(pk=request.user.pk).exists(),
            "watcher_count": ticket.watchers.count(),
            "members": members,
            "assignee_selected_ids": [str(pk) for pk in ticket.assignees.values_list("pk", flat=True)],
            "status_choices": Ticket.Status.choices,
            "priority_choices": Ticket.Priority.choices,
        })


class TicketPriorityView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        ticket = get_object_or_404(Ticket, pk=pk, company=request.company)
        require_ticket_access(request, ticket)
        new_priority = request.POST.get("priority")
        if new_priority in dict(Ticket.Priority.choices):
            old_priority = service.change_priority(ticket, request.company, request.user, new_priority)
            messages.success(request, f"{ticket.key}: priority {old_priority} → {ticket.get_priority_display()}.")

        if request.headers.get("HX-Request") == "true":
            return render(request, "tickets/partials/_ticket_priority.html", {
                "ticket": ticket,
                "priority_choices": Ticket.Priority.choices,
            })
        url_name, kwargs = _ticket_redirect(ticket)
        return redirect(url_name, **kwargs)


class TicketStatusView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        ticket = get_object_or_404(Ticket, pk=pk, company=request.company)
        require_ticket_access(request, ticket)
        new_status = request.POST.get("status")

        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

        if not ticket.can_transition_to(new_status):
            msg = (
                f"'{new_status}' is not a valid status."
            )
            if is_ajax:
                return JsonResponse({"ok": False, "error": msg}, status=400)
            messages.error(request, msg)
        else:
            done, warning = service.change_status(ticket, request.company, request.user, new_status)
            if is_ajax:
                return JsonResponse({"ok": True, "status": ticket.status, "message": done, "warning": warning})
            messages.success(request, done)
            if warning:
                messages.warning(request, warning)

        if request.headers.get("HX-Request") == "true":
            members = User.objects.filter(
                memberships__company=request.company
            ).order_by("username")
            return render(request, "tickets/partials/_ticket_status.html", {
                "ticket": ticket,
                "status_choices": Ticket.Status.choices,
                "members": members,
            })
        url_name, kwargs = _ticket_redirect(ticket)
        return redirect(url_name, **kwargs)


class TicketAssignView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        ticket = get_object_or_404(Ticket, pk=pk, company=request.company)
        require_ticket_access(request, ticket)
        assignee_ids = request.POST.getlist("assignees")

        old_status = ticket.status
        assignees = User.objects.filter(pk__in=assignee_ids, memberships__company=request.company)
        names = service.assign(ticket, request.company, request.user, assignees)
        moved = f" Status is now {ticket.get_status_display()}." if ticket.status != old_status else ""
        messages.success(
            request,
            f"{ticket.key} is now unassigned.{moved}" if names == "nobody" else f"{ticket.key} assigned to {names}.{moved}",
        )

        if request.headers.get("HX-Request") == "true":
            members = User.objects.filter(
                memberships__company=request.company
            ).order_by("username")
            if ticket.product:
                from apps.products.access import product_users
                members = product_users(ticket.product, request.company)
            return render(request, "tickets/partials/_ticket_assignee.html", {
                "ticket": ticket,
                "members": members,
                "assignee_selected_ids": [str(pk) for pk in ticket.assignees.values_list("pk", flat=True)],
            })
        url_name, kwargs = _ticket_redirect(ticket)
        return redirect(url_name, **kwargs)


class TicketCommentView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        ticket = get_object_or_404(Ticket, pk=pk, company=request.company)
        require_ticket_access(request, ticket)
        form = TicketCommentForm(request.POST)

        if form.is_valid():
            service.add_comment(ticket, request.company, request.user, form.cleaned_data["body"])
            messages.success(request, "Comment added.")

        if request.headers.get("HX-Request") == "true":
            comments = ticket.comments.select_related("author").prefetch_related("mentions").all()
            return render(request, "tickets/partials/_comment_list.html", {
                "comments": comments,
            })
        url_name, kwargs = _ticket_redirect(ticket)
        return redirect(url_name, **kwargs)


class TicketFollowView(CompanyMemberRequiredMixin, View):
    """Follow or unfollow a ticket without being assigned to it."""

    def post(self, request, pk):
        ticket = get_object_or_404(Ticket, pk=pk, company=request.company)
        require_ticket_access(request, ticket)
        follow = not ticket.watchers.filter(pk=request.user.pk).exists()
        service.set_following(ticket, request.company, request.user, follow)
        messages.success(request, f"You are following {ticket.key}. You will be told about comments and status changes."
                         if follow else f"You unfollowed {ticket.key}.")
        if request.headers.get("HX-Request") == "true":
            return render(request, "tickets/partials/_ticket_follow.html", {
                "ticket": ticket, "following": ticket.watchers.filter(pk=request.user.pk).exists(),
                "watcher_count": ticket.watchers.count(),
            })
        url_name, kwargs = _ticket_redirect(ticket)
        return redirect(url_name, **kwargs)


class TicketDeadlineView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        ticket = get_object_or_404(Ticket, pk=pk, company=request.company)
        require_ticket_access(request, ticket)
        form = TicketDeadlineForm(request.POST)

        if form.is_valid():
            service.change_deadline(ticket, request.company, request.user, form.cleaned_data["deadline"])
            messages.success(
                request,
                f"{ticket.key}: deadline set to {ticket.deadline:%b %d, %Y} {t12(ticket.deadline)}."
                if ticket.deadline else f"{ticket.key}: deadline cleared.",
            )

        if request.headers.get("HX-Request") == "true":
            return render(request, "tickets/partials/_ticket_deadline.html", {
                "ticket": ticket,
                "deadline_error": form.errors.get("deadline"),
            })
        url_name, kwargs = _ticket_redirect(ticket)
        return redirect(url_name, **kwargs)


class TicketDeleteView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        ticket = get_object_or_404(Ticket, pk=pk, company=request.company)
        require_ticket_access(request, ticket)
        if not service.can_delete(ticket, request.user, request.company_role):
            return HttpResponseForbidden("You can only delete tickets you created.")
        product_id = ticket.product_id
        key = service.delete_ticket(ticket, request.company, request.user)
        messages.success(request, f"Ticket {key} deleted.")

        if product_id:
            return redirect("products:product_board", pk=product_id)
        return redirect("tickets:ticket_board")


class TicketBulkDeleteView(CompanyMemberRequiredMixin, View):
    def post(self, request):
        ticket_ids = request.POST.getlist("ticket_ids[]")
        if not ticket_ids:
            return JsonResponse({"error": "No tickets selected."}, status=400)
        return JsonResponse({"deleted": service.delete_many(
            ticket_ids, request.company, request.user, request.company_role)})
