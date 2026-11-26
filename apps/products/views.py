import re
from datetime import timedelta

from django.contrib import messages
from apps.core.pagination import paginate
from django.db.models import Count, Q
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from apps.core.context_processors import _attach_product_counts
from apps.core.mixins import CompanyAdminRequiredMixin, CompanyMemberRequiredMixin
from apps.dashboards.service import log_activity
from apps.products.access import accessible_products, require_product_access
from apps.products.forms import ProductCreateForm, ProductEditForm, VersionCreateForm
from apps.products.models import APIKey, Product, ProductAccess, ProductVersion
from apps.products.webhook import notify_ticket_created
from apps.serop.models import SeropSharedServer
from apps.core.timefmt import t12


PRODUCT_SORT_MAP = {
    "name": "name",
    "-name": "-name",
    "created": "created_at",
    "-created": "-created_at",
    "versions": "version_count",
    "-versions": "-version_count",
}


class ProductListView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        qs = accessible_products(request.user, request.company)

        search = request.GET.get("q", "").strip()
        if search:
            qs = qs.filter(name__icontains=search)

        sort = request.GET.get("sort", "name")
        if sort in ("versions", "-versions"):
            qs = qs.annotate(version_count=Count("versions"))
        order = PRODUCT_SORT_MAP.get(sort, "name")
        qs = qs.order_by(order)

        page = paginate(request, qs)

        from apps.dashboards.service import _build_product_cards
        from apps.ingestion.models import ErrorOccurrence

        # Cards for everything the person can open, so the tiles above the list
        # are the whole workspace and not just the page being shown.
        all_ids = list(accessible_products(request.user, request.company).values_list("pk", flat=True))
        cards_by_id = {c["product"].pk: c for c in _build_product_cards(request.company, all_ids)}
        summary = {
            "products": len(all_ids),
            "open_errors": sum(c["open_errors"] for c in cards_by_id.values()),
            "open_tickets": sum(c["open_tickets"] for c in cards_by_id.values()),
            "attention": sum(1 for c in cards_by_id.values() if c["health"] != "healthy"),
        }

        today = timezone.localdate()
        since = today - timedelta(days=6)
        daily = {}
        page_ids = [p.pk for p in page.object_list]
        for pid, day, n in (
            ErrorOccurrence.objects.filter(
                company=request.company, error_group__product_id__in=page_ids, created_at__date__gte=since
            )
            .values_list("error_group__product_id", "created_at__date")
            .annotate(n=Count("pk"))
            .order_by()
        ):
            daily[(pid, day)] = n

        for p in page.object_list:
            p.card_data = cards_by_id.get(p.pk, {
                "product": p, "open_errors": 0, "open_tickets": 0,
                "avg_score": None, "stale_count": 0, "health": "healthy"
            })
            p.version_cnt = getattr(p, "version_count", p.versions.count())
            p.api_key_cnt = p.api_keys.count()
            series = [daily.get((p.pk, since + timedelta(days=i)), 0) for i in range(7)]
            peak = max(series) or 1
            p.spark = [max(8, round(n * 100 / peak)) if n else 4 for n in series]
            p.week_errors = sum(series)

        view_mode = request.GET.get("view", "grid")

        if request.headers.get("HX-Request") == "true":
            return render(request, "products/partials/_product_list_body.html", {
                "page": page,
                "products": page.object_list,
                "view_mode": view_mode,
            })

        return render(request, "products/product_list.html", {
            "page": page,
            "products": page.object_list,
            "search": search,
            "current_sort": sort,
            "view_mode": view_mode,
            "summary": summary,
        })


def _process_form_milestones(product, request_post):
    titles = request_post.getlist("milestone_title")
    dates = request_post.getlist("milestone_date")
    if not titles or not dates:
        return
    from datetime import datetime
    from apps.products.models import ProductMilestone
    for idx, (title, target_date_str) in enumerate(zip(titles, dates), 1):
        t = title.strip()
        if t and target_date_str:
            try:
                dt = datetime.strptime(target_date_str, "%Y-%m-%d").date()
            except ValueError:
                dt = timezone.localdate()
            ProductMilestone.objects.create(
                company=product.company,
                product=product,
                title=t,
                target_date=dt,
                order=idx,
                status=ProductMilestone.Status.UPCOMING,
            )


class ProductKeySuggestView(CompanyAdminRequiredMixin, View):
    """The ticket prefix the form should offer for a name, as the name is typed.

    Looked up on the server so it can avoid keys the company already uses, which the
    browser cannot know. `product` is the product being edited, whose own key is not
    a clash.
    """

    def get(self, request):
        from apps.products.keys import unique_key

        taken = Product.objects.filter(company=request.company)
        exclude = request.GET.get("product", "")
        if exclude.isdigit():
            taken = taken.exclude(pk=int(exclude))
        key = unique_key(request.GET.get("name", "")[:255], set(taken.values_list("key", flat=True)))
        return JsonResponse({"key": key})


class ProductCreateView(CompanyAdminRequiredMixin, View):
    def get(self, request):
        form = ProductCreateForm()
        return render(request, "products/product_form.html", {"form": form, "editing": False})

    def post(self, request):
        form = ProductCreateForm(request.POST, company=request.company)
        if form.is_valid():
            product = form.save()
            _process_form_milestones(product, request.POST)
            log_activity(
                request.company, "product_created",
                f"Product '{product.name}' created",
                description=product.description[:200],
                actor=request.user,
                target_content_type="product",
                target_object_id=product.pk,
            )
            messages.success(request, f"Product '{product.name}' created.")
            return redirect("products:product_detail", pk=product.pk)
        return render(request, "products/product_form.html", {"form": form, "editing": False})


class ProductDetailView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        from apps.core.context_processors import _attach_product_counts
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _attach_product_counts(product)
        from django.contrib.auth import get_user_model
        User = get_user_model()
        all_members = User.objects.filter(memberships__company=request.company).order_by("username")
        allocated_ids = set(product.access_records.values_list("user_id", flat=True))
        from apps.accounts.models import Membership
        is_privileged = Membership.objects.filter(
            user=request.user, company=request.company
        ).values_list("role", flat=True).first() in (Membership.Role.OWNER, Membership.Role.ADMIN)
        versions = product.versions.all()
        api_keys = product.api_keys.all()
        milestones = product.milestones.all()
        from apps.products.project_views import ProjectDetailsView

        plan = ProjectDetailsView()._context(request, product)
        return render(request, "products/product_detail.html", {
            **plan,
            "product": product,
            "versions": versions,
            "api_keys": api_keys,
            "milestones": milestones,
            "can_manage_keys": request.company_role in KEY_MANAGER_ROLES,
            "all_members": all_members,
            "allocated_ids": allocated_ids,
            "is_privileged": is_privileged,
            "server_choices": [
                (server.pk, f"{server.name} ({server.host})")
                for server in SeropSharedServer.objects.filter(company=request.company)
            ] if is_privileged else [],
        })


class ProductHostingView(CompanyAdminRequiredMixin, View):
    """Where the project is hosted: one server and one directory on it.

    Serop limits whoever is allocated to the project to this directory, so the
    path is held to plain absolute path characters with no `..`.
    """

    PATH_RE = re.compile(r"^/[A-Za-z0-9._/@+-]*$")

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)

        server = None
        server_id = request.POST.get("server")
        if server_id:
            server = SeropSharedServer.objects.filter(pk=server_id, company=request.company).first()
            if not server:
                messages.error(request, "That server does not exist.")
                return redirect(f"{reverse('products:product_detail', kwargs={'pk': product.pk})}#hosting")

        path = (request.POST.get("server_path") or "").strip()
        if len(path) > 1:
            path = path.rstrip("/")
        if server and (not self.PATH_RE.match(path) or ".." in path.split("/") or path == "/"):
            messages.error(request, "Give the project's directory as an absolute path, like /var/www/my-app.")
            return redirect(f"{reverse('products:product_detail', kwargs={'pk': product.pk})}#hosting")

        product.server = server
        product.server_path = path if server else ""
        product.save(update_fields=["server", "server_path"])
        log_activity(
            request.company, "product_hosting_updated",
            f"Hosting for '{product.name}' " + (f"set to {server.name}:{product.server_path}" if server else "cleared"),
            actor=request.user,
            target_content_type="product",
            target_object_id=product.pk,
        )
        messages.success(request, "Hosting saved." if server else "Hosting cleared.")
        return redirect(f"{reverse('products:product_detail', kwargs={'pk': product.pk})}#hosting")


class ProductEditView(CompanyAdminRequiredMixin, View):
    def get(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        form = ProductEditForm(instance=product)
        return render(request, "products/product_form.html", {"form": form, "editing": True, "product": product})

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        form = ProductEditForm(request.POST, instance=product)
        if form.is_valid():
            form.save()
            _process_form_milestones(product, request.POST)
            log_activity(
                request.company, "product_updated",
                f"Product '{product.name}' updated",
                actor=request.user,
                target_content_type="product",
                target_object_id=product.pk,
            )
            messages.success(request, f"Product '{product.name}' updated.")
            return redirect("products:product_detail", pk=product.pk)
        return render(request, "products/product_form.html", {"form": form, "editing": True, "product": product})


class ProductDeleteView(CompanyAdminRequiredMixin, View):
    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        name = product.name
        product.delete()
        log_activity(
            request.company, "product_deleted",
            f"Product '{name}' deleted",
            actor=request.user,
            target_content_type="product",
            target_object_id=product.pk,
        )
        messages.success(request, f"Product '{name}' deleted.")
        return redirect("products:product_list")


# Who may create, rotate and revoke keys. A key lets an application write into the
# product, so it is for the people who work on it, not for viewers or support.
KEY_MANAGER_ROLES = ("owner", "admin", "developer")
ROTATE_GRACE = {"now": None, "1d": timedelta(days=1), "7d": timedelta(days=7)}


def _require_key_manager(request, product):
    from django.core.exceptions import PermissionDenied

    require_product_access(request, product)
    if request.company_role not in KEY_MANAGER_ROLES:
        raise PermissionDenied("Only owners, admins and developers can manage API keys.")


class APIKeyCreateView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        _require_key_manager(request, product)
        name = (request.POST.get("name") or "").strip()[:100] or "default"
        api_key, raw_key = APIKey.create_key(product=product, name=name)
        log_activity(
            request.company, "api_key_created",
            f"API key '{name}' created for {product.name}",
            actor=request.user,
            target_content_type="api_key",
            target_object_id=api_key.pk,
            metadata={"product_id": product.pk},
        )
        messages.success(request, f"API key '{name}' created.")
        return render(request, "products/partials/_api_key_created.html", {
            "raw_key": raw_key,
            "api_key": api_key,
        })


class APIKeyRevokeView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        api_key = get_object_or_404(APIKey.objects.select_related("product"), pk=pk, product__company=request.company)
        _require_key_manager(request, api_key.product)
        api_key.is_active = False
        api_key.revoked_at = timezone.now()
        api_key.save(update_fields=["is_active", "revoked_at"])
        log_activity(
            request.company, "api_key_revoked",
            f"API key '{api_key.name}' revoked",
            actor=request.user,
            target_content_type="api_key",
            target_object_id=api_key.pk,
            metadata={"product_id": api_key.product_id},
        )
        messages.success(request, f"API key '{api_key.name}' revoked.")

        if request.headers.get("HX-Request") == "true":
            return render(request, "products/partials/_api_key_row.html", {"api_key": api_key, "can_manage_keys": True})
        return redirect("products:product_detail", pk=api_key.product.pk)


class APIKeyRotateView(CompanyMemberRequiredMixin, View):
    """Replace a key without an outage.

    A new key is created straight away. The old one is revoked now, or keeps
    working for a day or a week so the application can be switched over first.
    The new key is shown once, like any other.
    """

    def post(self, request, pk):
        old = get_object_or_404(APIKey.objects.select_related("product"), pk=pk, product__company=request.company)
        _require_key_manager(request, old.product)
        grace = request.POST.get("grace", "1d")
        if grace not in ROTATE_GRACE:
            return HttpResponseBadRequest("Unknown grace period.")
        if not old.is_usable:
            return HttpResponseBadRequest("Only a working key can be rotated.")

        new_key, raw_key = APIKey.create_key(product=old.product, name=old.name)
        now = timezone.now()
        delta = ROTATE_GRACE[grace]
        if delta is None:
            old.is_active, old.revoked_at, old.expires_at = False, now, None
        else:
            end = now + delta
            old.expires_at = min(old.expires_at, end) if old.expires_at else end
        old.save(update_fields=["is_active", "revoked_at", "expires_at"])
        messages.success(
            request,
            "Key rotated — the old key is revoked now."
            if delta is None
            else f"Key rotated — the old key works until {old.expires_at:%b %d}.",
        )
        log_activity(
            request.company, "api_key_rotated",
            f"API key '{old.name}' rotated for {old.product.name}",
            description="Old key revoked now" if delta is None else f"Old key works until {old.expires_at:%b %d}, {t12(old.expires_at)}",
            actor=request.user,
            target_content_type="api_key",
            target_object_id=new_key.pk,
            metadata={"product_id": old.product_id, "old_key_id": old.pk, "grace": grace},
        )
        return render(request, "products/partials/_api_key_created.html", {
            "raw_key": raw_key,
            "api_key": new_key,
            "rotated_from": old,
            "new_key": new_key,
        })


class ProductApiDocsView(CompanyMemberRequiredMixin, View):
    """How to send errors, feedback and tickets to this product, with the real
    field lists and copy-ready snippets in four languages."""

    def get(self, request, pk):
        from apps.ingestion import docs

        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _attach_product_counts(product)
        return render(request, "products/product_api.html", {
            "product": product,
            "base_url": request.build_absolute_uri("/"),
            "endpoints": docs.build(request.build_absolute_uri("/")),
            "error_codes": docs.ERRORS,
            "sdk_guide": docs.sdk_guide(request.build_absolute_uri("/")),
            "sdk_check": docs.SDK_CHECK,
            "keys": product.api_keys.all(),
            "can_manage_keys": request.company_role in KEY_MANAGER_ROLES,
        })


class VersionCreateView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        form = VersionCreateForm(request.POST)
        if form.is_valid():
            version = form.save(commit=False)
            version.product = product
            version.company = request.company
            if version.is_current:
                product.versions.filter(is_current=True).update(is_current=False)
            version.save()
            log_activity(
                request.company, "version_added",
                f"Version '{version.version_string}' added to {product.name}",
                actor=request.user,
                target_content_type="version",
                target_object_id=version.pk,
                metadata={"product_id": product.pk, "is_current": version.is_current},
            )
            messages.success(request, f"Version '{version.version_string}' added.")

        if request.headers.get("HX-Request") == "true":
            versions = product.versions.all()
            return render(request, "products/partials/_version_list.html", {"versions": versions})
        return redirect("products:product_detail", pk=product.pk)


class VersionDeleteView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk, version_pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        version = get_object_or_404(product.versions, pk=version_pk)
        version_string = version.version_string
        version.delete()
        log_activity(
            request.company, "version_removed",
            f"Version '{version_string}' removed from {product.name}",
            actor=request.user,
            target_content_type="version",
            target_object_id=version_pk,
            metadata={"product_id": product.pk},
        )
        messages.success(request, f"Version '{version_string}' deleted.")

        if request.headers.get("HX-Request") == "true":
            versions = product.versions.all()
            return render(request, "products/partials/_version_list.html", {"versions": versions})
        return redirect("products:product_detail", pk=product.pk)


# ── Product-scoped views ──────────────────────────────────────────

class ProductErrorListView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _attach_product_counts(product)
        qs = product.error_groups.all()

        status = request.GET.get("status")
        if status:
            qs = qs.filter(status=status)
        severity = request.GET.get("severity")
        if severity:
            qs = qs.filter(severity=severity)
        search = request.GET.get("q", "").strip()
        if search:
            qs = qs.filter(title__icontains=search)

        sort = request.GET.get("sort", "-last_seen")
        sort_map = {"last_seen": "last_seen", "-last_seen": "-last_seen", "severity": "severity", "-severity": "-severity", "count": "occurrence_count", "-count": "-occurrence_count", "title": "title", "-title": "-title"}
        qs = qs.order_by(sort_map.get(sort, "-last_seen"))

        page = paginate(request, qs)
        from apps.errors import trends
        page.object_list = trends.attach_trends(page.object_list)
        from apps.notifications import reads
        page.object_list = reads.flag(page.object_list, request.user, "error")
        open_count = qs.exclude(status__in=("resolved", "ignored")).count()

        if request.headers.get("HX-Request") == "true":
            return render(request, "products/partials/_product_error_list_body.html", {"page": page, "open_count": open_count})

        return render(request, "products/product_error_list.html", {
            "page": page, "product": product, "open_count": open_count,
            "current_status": status, "current_severity": severity,
            "search": search, "current_sort": sort,
        })


class ProductErrorDetailView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk, error_pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _attach_product_counts(product)
        error_group = get_object_or_404(product.error_groups.select_related("product"), pk=error_pk)
        occurrences = error_group.occurrences.all()[:50]
        from apps.notifications import reads
        reads.mark(request.user, "error", error_group)
        from apps.errors import trends
        from apps.errors.views import linked_tickets
        return render(request, "products/product_error_detail.html", {
            "product": product, "error_group": error_group, "occurrences": occurrences,
            "status_choices": error_group.STATUS_CHOICES,
            "trend": trends.detail_trend(error_group),
            "first_version": error_group.first_version,
            "linked_tickets": linked_tickets(request, error_group),
        })


class ProductErrorCreateView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _attach_product_counts(product)
        from apps.errors.forms import ErrorCreateForm
        form = ErrorCreateForm(company=request.company, user=request.user, initial={"product": product.pk})
        return render(request, "products/product_error_form.html", {"form": form, "product": product})

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _attach_product_counts(product)
        from apps.errors.forms import ErrorCreateForm
        form = ErrorCreateForm(request.POST, company=request.company, user=request.user)
        if form.is_valid():
            group = form.save(company=request.company, user=request.user)
            messages.success(request, f"Error #{group.pk} created.")
            return redirect("products:product_error_detail", pk=product.pk, error_pk=group.pk)
        return render(request, "products/product_error_form.html", {"form": form, "product": product})


class ProductTicketListView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        from apps.products.access import product_users
        from apps.tickets.models import Ticket
        from apps.tickets.queries import apply_ticket_filters, filter_status, sort_tickets

        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _attach_product_counts(product)

        qs = product.tickets.select_related("assigned_to", "created_by").prefetch_related("assignees")
        qs, ctx = apply_ticket_filters(request, qs)
        status = request.GET.get("status")
        qs = filter_status(request, qs)
        qs = sort_tickets(request, qs, default=("-created_at",))

        page = paginate(request, qs)
        from apps.notifications import reads
        page.object_list = reads.flag(page.object_list, request.user, "ticket")
        open_count = qs.exclude(status__in=("resolved", "closed")).count()

        if request.headers.get("HX-Request") == "true":
            return render(request, "products/partials/_product_ticket_list_results.html",
                          {"page": page, "product": product, "open_count": open_count})

        return render(request, "products/product_ticket_list.html", {
            **ctx,
            "page": page, "product": product, "open_count": open_count,
            "members": product_users(product, request.company),
            "current_status": status,
            "status_choices": Ticket.Status.choices,
        })


class ProductTicketKanbanView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        from apps.products.access import product_users
        from apps.tickets.models import Ticket
        from apps.tickets.queries import apply_ticket_filters, filter_status, sort_tickets

        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _attach_product_counts(product)

        qs = product.tickets.select_related("assigned_to", "created_by").prefetch_related("assignees")
        qs, ctx = apply_ticket_filters(request, qs)
        qs = sort_tickets(request, qs, default=("-priority", "-created_at"))

        columns = [
            {"key": v, "label": label, "tickets": list(qs.filter(status=v))}
            for v, label in Ticket.Status.choices
        ]
        total = sum(len(c["tickets"]) for c in columns)
        open_count = sum(len(c["tickets"]) for c in columns if c["key"] not in ("resolved", "closed"))

        if request.headers.get("HX-Request") == "true":
            return render(request, "products/partials/_product_kanban_columns.html",
                          {"columns": columns, "total": total, "product": product, "open_count": open_count})

        return render(request, "products/product_ticket_kanban.html", {
            **ctx,
            "product": product,
            "columns": columns,
            "members": product_users(product, request.company),
            "total": total,
            "open_count": open_count,
        })


class ProductTicketCreateView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _attach_product_counts(product)
        from apps.tickets.forms import TicketCreateForm
        form = TicketCreateForm(company=request.company, product=product, user=request.user, initial={"product": product.pk})
        return render(request, "products/product_ticket_form.html", {"form": form, "product": product})

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _attach_product_counts(product)
        from apps.tickets.forms import TicketCreateForm
        form = TicketCreateForm(request.POST, company=request.company, product=product, user=request.user)
        if form.is_valid():
            ticket = form.save(commit=False)
            ticket.company = request.company
            ticket.created_by = request.user
            ticket.product = product
            ticket.source = "manual"
            ticket.save()
            ticket.set_assignees(form.cleaned_data["assignees"], actor=request.user)
            notify_ticket_created(ticket)
            log_activity(
                request.company, "ticket_created",
                f"Ticket {ticket.key} created",
                description=ticket.title,
                actor=request.user,
                target_content_type="ticket",
                target_object_id=ticket.pk,
                metadata={"product_id": product.pk},
            )
            messages.success(request, f"Ticket {ticket.key} created.")
            return redirect("products:product_ticket_detail", pk=product.pk, ticket_pk=ticket.pk)
        from apps.tickets.forms import error_summary
        messages.error(request, error_summary(form))
        return render(request, "products/product_ticket_form.html", {"form": form, "product": product})


class ProductTicketBulkDeleteView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        from apps.tickets.models import Ticket
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        ticket_ids = request.POST.getlist("ticket_ids[]")
        if not ticket_ids:
            return JsonResponse({"error": "No tickets selected."}, status=400)
        deleted = 0
        for tid in ticket_ids:
            try:
                ticket = Ticket.objects.get(pk=tid, company=request.company, product=product)
            except (Ticket.DoesNotExist, ValueError):
                continue
            if request.company_role not in ("owner", "admin") and ticket.created_by != request.user:
                continue
            ticket_id = ticket.pk
            ticket_key = ticket.key
            title = ticket.title
            ticket.delete()
            log_activity(
                request.company, "ticket_deleted",
                f"Ticket {ticket_key} deleted",
                description=title,
                actor=request.user,
                target_content_type="ticket",
                target_object_id=ticket_id,
                metadata={"product_id": product.pk},
            )
            deleted += 1
        return JsonResponse({"deleted": deleted})


class ProductTicketDetailView(CompanyMemberRequiredMixin, View):
    """A product's ticket opens on the one ticket page. Access is still checked: the product, then the ticket inside it."""

    def get(self, request, pk, ticket_pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        get_object_or_404(product.tickets, pk=ticket_pk)
        return redirect("tickets:ticket_detail", pk=ticket_pk)


class ProductSurveyListView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        qs = product.surveys.select_related("created_by")

        status = request.GET.get("status")
        if status:
            qs = qs.filter(status=status)
        survey_type = request.GET.get("type")
        if survey_type:
            qs = qs.filter(survey_type=survey_type)
        search = request.GET.get("q", "").strip()
        if search:
            qs = qs.filter(name__icontains=search)

        sort = request.GET.get("sort", "-created")
        sort_map = {"created": "created_at", "-created": "-created_at", "name": "name", "-name": "-name", "responses": "response_count", "-responses": "-response_count"}
        qs = qs.order_by(sort_map.get(sort, "-created_at"))

        page = paginate(request, qs)

        if request.headers.get("HX-Request") == "true":
            return render(request, "products/partials/_product_survey_list_body.html", {"page": page})

        return render(request, "products/product_survey_list.html", {
            "page": page, "product": product,
            "current_status": status, "current_type": survey_type,
            "search": search, "current_sort": sort,
        })


class ProductSurveyCreateView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        from apps.feedback.forms import SurveyCreateForm
        form = SurveyCreateForm(company=request.company, initial={"product": product.pk})
        return render(request, "products/product_survey_form.html", {"form": form, "product": product})

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        from apps.feedback.forms import SurveyCreateForm
        form = SurveyCreateForm(request.POST, company=request.company)
        if form.is_valid():
            survey = form.save(commit=False)
            survey.company = request.company
            survey.created_by = request.user
            survey.product = product
            survey.save()
            log_activity(
                request.company, "survey_created",
                f"Survey '{survey.name}' created for {product.name}",
                actor=request.user,
                target_content_type="survey",
                target_object_id=survey.pk,
                metadata={"product_id": product.pk},
            )
            messages.success(request, f"Survey '{survey.name}' created.")
            return redirect("products:product_surveys", pk=product.pk)
        return render(request, "products/product_survey_form.html", {"form": form, "product": product})


class ProductRuleListView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        qs = product.auto_ticket_rules.select_related("assign_to")

        search = request.GET.get("q", "").strip()
        if search:
            qs = qs.filter(name__icontains=search)
        active = request.GET.get("active")
        if active == "1":
            qs = qs.filter(is_active=True)
        elif active == "0":
            qs = qs.filter(is_active=False)

        sort = request.GET.get("sort", "-created")
        sort_map = {"created": "created_at", "-created": "-created_at", "name": "name", "-name": "-name", "-fired": "-trigger_count"}
        qs = qs.order_by(sort_map.get(sort, "-created_at"))

        page = paginate(request, qs)

        if request.headers.get("HX-Request") == "true":
            return render(request, "products/partials/_product_rule_list_body.html", {"page": page})

        return render(request, "products/product_rule_list.html", {
            "page": page, "product": product,
            "search": search, "current_active": active, "current_sort": sort,
        })


class ProductRuleCreateView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        from apps.automation.forms import AutoTicketRuleForm
        form = AutoTicketRuleForm(company=request.company, initial={"product": product.pk})
        return render(request, "products/product_rule_form.html", {"form": form, "product": product})

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        from apps.automation.forms import AutoTicketRuleForm
        form = AutoTicketRuleForm(request.POST, company=request.company)
        if form.is_valid():
            rule = form.save(commit=False)
            rule.company = request.company
            rule.product = product
            rule.save()
            log_activity(
                request.company, "rule_created",
                f"Rule '{rule.name}' created",
                actor=request.user,
                target_content_type="rule",
                target_object_id=rule.pk,
                metadata={"product_id": product.pk},
            )
            messages.success(request, f"Rule '{rule.name}' created.")
            return redirect("products:product_rules", pk=product.pk)
        return render(request, "products/product_rule_form.html", {"form": form, "product": product})


# ── Product access management ─────────────────────────────────────

def _require_privileged(request):
    """Only owners and admins can manage product access."""
    from django.http import Http404
    from apps.accounts.models import Membership
    role = Membership.objects.filter(
        user=request.user, company=request.company
    ).values_list("role", flat=True).first()
    if role not in (Membership.Role.OWNER, Membership.Role.ADMIN):
        raise Http404


class ProductAccessAddView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _require_privileged(request)
        user_id = request.POST.get("user_id")
        if not user_id:
            messages.error(request, "No user selected.")
            return redirect("products:product_detail", pk=product.pk)

        from django.contrib.auth import get_user_model
        User = get_user_model()
        target_user = get_object_or_404(User, pk=user_id)

        from apps.accounts.models import Membership
        if not Membership.objects.filter(user=target_user, company=request.company).exists():
            messages.error(request, "User is not a team member.")
            return redirect("products:product_detail", pk=product.pk)

        obj, created = ProductAccess.objects.get_or_create(
            product=product,
            user=target_user,
            company=request.company,
        )
        if created:
            log_activity(
                request.company, "access_granted",
                f"{target_user.username} granted access to {product.name}",
                actor=request.user,
                target_content_type="product_access",
                target_object_id=obj.pk,
                metadata={"product_id": product.pk, "user_id": target_user.pk},
            )
            messages.success(request, f"{target_user.username} now has access to {product.name}.")
        else:
            messages.info(request, f"{target_user.username} already has access.")

        if request.headers.get("HX-Request") == "true":
            allocated_ids = set(product.access_records.values_list("user_id", flat=True))
            all_members = User.objects.filter(memberships__company=request.company).order_by("username")
            return render(request, "products/partials/_product_access_list.html", {
                "product": product,
                "all_members": all_members,
                "allocated_ids": allocated_ids,
                "is_privileged": True,
            })
        return redirect("products:product_detail", pk=product.pk)


class ProductAccessRemoveView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk, user_pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)
        _require_privileged(request)

        from django.contrib.auth import get_user_model
        user_pk = int(user_pk)
        target_user = get_object_or_404(get_user_model(), pk=user_pk)
        ProductAccess.objects.filter(
            product=product, user_id=user_pk, company=request.company
        ).delete()
        log_activity(
            request.company, "access_revoked",
            f"{target_user.username} access to {product.name} removed",
            actor=request.user,
            target_content_type="product_access",
            target_object_id=None,
            metadata={"product_id": product.pk, "user_id": user_pk},
        )
        messages.success(request, "Access removed.")

        if request.headers.get("HX-Request") == "true":
            from django.contrib.auth import get_user_model
            User = get_user_model()
            allocated_ids = set(product.access_records.values_list("user_id", flat=True))
            all_members = User.objects.filter(memberships__company=request.company).order_by("username")
            return render(request, "products/partials/_product_access_list.html", {
                "product": product,
                "all_members": all_members,
                "allocated_ids": allocated_ids,
                "is_privileged": True,
            })
        return redirect("products:product_detail", pk=product.pk)


class ProductMilestoneAddView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk, company=request.company)
        require_product_access(request, product)

        title = request.POST.get("title", "").strip()
        target_date_str = request.POST.get("target_date", "")
        order = request.POST.get("order", "1")

        if title and target_date_str:
            try:
                from datetime import datetime
                target_date = datetime.strptime(target_date_str, "%Y-%m-%d").date()
                order_num = int(order)
            except ValueError:
                target_date = timezone.localdate()
                order_num = 1

            from apps.products.models import ProductMilestone
            ProductMilestone.objects.create(
                company=request.company,
                product=product,
                title=title,
                target_date=target_date,
                order=order_num,
                status=ProductMilestone.Status.UPCOMING,
            )
            messages.success(request, f"Milestone '{title}' added to flowchart.")
            log_activity(
                request.company, "milestone_added",
                f"Milestone '{title}' added to {product.name}",
                description=f"Target date {target_date:%b %d, %Y}",
                actor=request.user,
                metadata={"product_id": product.pk, "title": title, "target_date": target_date.isoformat()},
            )

        if request.headers.get("HX-Request") == "true":
            return render(request, "products/partials/_milestone_tree.html", {
                "product": product,
                "milestones": product.milestones.all(),
            })
        return redirect("products:product_detail", pk=product.pk)


class ProductMilestoneToggleView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        from apps.products.models import ProductMilestone
        milestone = get_object_or_404(ProductMilestone, pk=pk, company=request.company)
        require_product_access(request, milestone.product)
        from_status = milestone.status

        if milestone.status == ProductMilestone.Status.UPCOMING:
            milestone.status = ProductMilestone.Status.IN_PROGRESS
        elif milestone.status == ProductMilestone.Status.IN_PROGRESS:
            milestone.status = ProductMilestone.Status.COMPLETED
            milestone.completed_at = timezone.now()
        elif milestone.status == ProductMilestone.Status.OVERDUE:
            milestone.status = ProductMilestone.Status.COMPLETED
            milestone.completed_at = timezone.now()
        else:
            milestone.status = ProductMilestone.Status.UPCOMING
            milestone.completed_at = None

        milestone.save()
        messages.success(
            request,
            f"\"{milestone.title}\" is now {milestone.get_status_display().lower()}.",
        )
        log_activity(
            request.company, "milestone_toggled",
            f"Milestone '{milestone.title}' is now {milestone.get_status_display().lower()}",
            description=f"{ProductMilestone.Status(from_status).label} → {milestone.get_status_display()}",
            actor=request.user,
            metadata={
                "product_id": milestone.product_id,
                "from": from_status,
                "to": milestone.status,
            },
        )

        if request.headers.get("HX-Request") == "true":
            return render(request, "products/partials/_milestone_tree.html", {
                "product": milestone.product,
                "milestones": milestone.product.milestones.all(),
            })
        return redirect("products:product_detail", pk=milestone.product.pk)


class ProductMilestoneDeleteView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        from apps.products.models import ProductMilestone
        milestone = get_object_or_404(ProductMilestone, pk=pk, company=request.company)
        require_product_access(request, milestone.product)
        product = milestone.product
        title = milestone.title
        milestone.delete()
        messages.success(request, f"Milestone \"{title}\" deleted.")
        log_activity(
            request.company, "milestone_deleted",
            f"Milestone \"{title}\" removed from {product.name}",
            actor=request.user,
            metadata={"product_id": product.pk, "title": title},
        )

        if request.headers.get("HX-Request") == "true":
            return render(request, "products/partials/_milestone_tree.html", {
                "product": product,
                "milestones": product.milestones.all(),
            })
        return redirect("products:product_detail", pk=product.pk)
