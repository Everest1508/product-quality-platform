from django.contrib import messages
from apps.core.pagination import paginate
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from apps.core.mixins import CompanyAdminRequiredMixin, CompanyMemberRequiredMixin
from apps.errors import queries, service, trends
from apps.errors.forms import ErrorCreateForm
from apps.ingestion.models import ErrorGroup, ErrorOccurrence
from apps.products.access import (
    accessible_error_groups,
    accessible_products,
    require_error_group_access,
)


def _error_redirect(error_group):
    if error_group.product_id:
        return "products:product_error_detail", {"pk": error_group.product_id, "error_pk": error_group.pk}
    return "errors:error_detail", {"pk": error_group.pk}


class ErrorListView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        qs = accessible_error_groups(request.user, request.company).select_related("product")

        qs = queries.apply_error_filters(request, queries.filter_product(request, qs))
        product_id = request.GET.get("product")
        status = request.GET.get("status")
        severity = request.GET.get("severity")
        search = request.GET.get("q", "").strip()

        # Counted before the tab narrows the list, so the badge always shows how many exist.
        regressed_count = qs.filter(regression_count__gt=0).count()
        regressed = request.GET.get("regressed") == "1"
        if regressed:
            qs = qs.filter(regression_count__gt=0)

        sort = request.GET.get("sort", "-last_seen")
        qs = queries.sort_errors(request, qs)

        page = paginate(request, qs)
        page.object_list = trends.attach_trends(page.object_list)
        from apps.notifications import reads
        page.object_list = reads.flag(page.object_list, request.user, "error")
        open_count = qs.exclude(status__in=queries.OPEN_EXCLUDED).count()

        products = accessible_products(request.user, request.company)

        if request.headers.get("HX-Request") == "true":
            return render(request, "errors/partials/_error_list_body.html", {
                "page": page,
                "open_count": open_count,
            })

        return render(request, "errors/error_list.html", {
            "page": page,
            "open_count": open_count,
            "products": products,
            "current_product": product_id,
            "current_status": status,
            "current_severity": severity,
            "search": search,
            "current_sort": sort,
            "regressed": regressed,
            "regressed_count": regressed_count,
        })


def linked_tickets(request, error_group):
    """Tickets raised from this error, limited to ones the person may open."""
    from apps.products.access import accessible_tickets

    return list(
        accessible_tickets(request.user, request.company)
        .filter(linked_error_group=error_group)
        .select_related("product")
        .order_by("-created_at")
    )


class ErrorDetailView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        error_group = get_object_or_404(
            ErrorGroup.objects.select_related("product"),
            pk=pk,
            company=request.company,
        )
        require_error_group_access(request, error_group)
        occurrences = error_group.occurrences.all()[:50]

        if request.headers.get("HX-Request") != "true":
            from apps.notifications import reads
            reads.mark(request.user, "error", error_group)

        if request.headers.get("HX-Request") == "true":
            return render(request, "errors/partials/_occurrence_list.html", {
                "occurrences": occurrences,
            })

        return render(request, "errors/error_detail.html", {
            "error_group": error_group,
            "occurrences": occurrences,
            "status_choices": ErrorGroup.STATUS_CHOICES,
            "trend": trends.detail_trend(error_group),
            "first_version": error_group.first_version,
            "linked_tickets": linked_tickets(request, error_group),
        })


class ErrorStatusView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk, error_pk=None):
        target_pk = error_pk or pk
        error_group = get_object_or_404(
            ErrorGroup,
            pk=target_pk,
            company=request.company,
        )
        require_error_group_access(request, error_group)
        new_status = request.POST.get("status")
        valid_choices = [c[0] for c in ErrorGroup.STATUS_CHOICES]
        if new_status in valid_choices:
            service.change_status(error_group, request.company, request.user, new_status)
            messages.success(request, f"Status changed to '{new_status}'.")

        if request.headers.get("HX-Request") == "true":
            return render(request, "errors/partials/_error_status_badge.html", {
                "error_group": error_group,
            })
        url_name, kwargs = _error_redirect(error_group)
        return redirect(url_name, **kwargs)


class ErrorIgnoreView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk, error_pk=None):
        target_pk = error_pk or pk
        error_group = get_object_or_404(
            ErrorGroup,
            pk=target_pk,
            company=request.company,
        )
        require_error_group_access(request, error_group)
        service.ignore(error_group, request.company, request.user)
        messages.success(request, "Error group ignored.")

        if request.headers.get("HX-Request") == "true":
            return render(request, "errors/partials/_error_status_badge.html", {
                "error_group": error_group,
            })
        url_name, kwargs = _error_redirect(error_group)
        return redirect(url_name, **kwargs)


class ErrorResolveView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk, error_pk=None):
        target_pk = error_pk or pk
        error_group = get_object_or_404(
            ErrorGroup,
            pk=target_pk,
            company=request.company,
        )
        require_error_group_access(request, error_group)
        service.resolve(error_group, request.company, request.user)
        messages.success(request, "Error group resolved.")

        if request.headers.get("HX-Request") == "true":
            return render(request, "errors/partials/_error_status_badge.html", {
                "error_group": error_group,
            })
        url_name, kwargs = _error_redirect(error_group)
        return redirect(url_name, **kwargs)


class ErrorCreateView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        initial = {}
        product_id = request.GET.get("product")
        if product_id:
            initial["product"] = product_id
        form = ErrorCreateForm(company=request.company, user=request.user, initial=initial)
        return render(request, "errors/error_form.html", {"form": form})

    def post(self, request):
        form = ErrorCreateForm(request.POST, company=request.company, user=request.user)
        if form.is_valid():
            group = form.save(company=request.company, user=request.user)
            messages.success(request, f"Error #{group.pk} created.")
            url_name, kwargs = _error_redirect(group)
            return redirect(url_name, **kwargs)
        return render(request, "errors/error_form.html", {"form": form})


class ErrorConvertToTicketView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk, error_pk=None):
        target_pk = error_pk or pk
        error_group = get_object_or_404(
            ErrorGroup,
            pk=target_pk,
            company=request.company,
        )
        require_error_group_access(request, error_group)
        ticket = service.convert_to_ticket(error_group, request.company, request.user)
        messages.success(request, f"Ticket {ticket.key} created from error #{error_group.pk}.")
        url_name, kwargs = _error_redirect(error_group)
        return redirect(url_name, **kwargs)


class ErrorDeleteView(CompanyAdminRequiredMixin, View):
    def post(self, request, pk, error_pk=None):
        target_pk = error_pk or pk
        error_group = get_object_or_404(
            ErrorGroup,
            pk=target_pk,
            company=request.company,
        )
        require_error_group_access(request, error_group)
        error_id = error_group.pk
        product_id = error_group.product_id
        service.delete(error_group, request.company, request.user)
        messages.success(request, f"Error #{error_id} deleted.")

        if product_id:
            return redirect("products:product_errors", pk=product_id)
        return redirect("errors:error_list")
