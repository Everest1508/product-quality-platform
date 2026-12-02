"""Pages for a project's life: the board and journey of every project, one project's lifecycle and details.

The rules (who may move, the reason, skipped phases, the log, who is told) live in `lifecycle.py`; these views
only read the request, call it, and show the result.
"""

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from apps.core.ids import row_id
from apps.core.mixins import CompanyAdminRequiredMixin, CompanyMemberRequiredMixin
from apps.products import lifecycle as lc
from apps.products.access import accessible_products, product_users, require_product_access
from apps.products.models import CrunchItem, Product

KIND_FILTERS = [("", "Everything"), ("update", "Updates"), ("stage", "Stage changes"), ("blocker", "Blockers"),
                ("decision", "Decisions"), ("crunch", "Crunch"), ("schedule", "Schedule")]


def _wants_json(request):
    return request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", "")


def _respond(request, ok, text, back):
    """JSON for the drag and drop and dialog scripts, a redirect with a toast for plain forms."""
    (messages.success if ok else messages.error)(request, text)
    if _wants_json(request):
        return JsonResponse({"ok": ok, "message": text}, status=200 if ok else 400)
    return redirect(back)


def _card(product, today):
    """What one project card or journey row needs, worked out once."""
    enabled = lc.enabled_phases(product)
    here = lc.current_stage(product)
    plans = {p.phase: p for p in product.phase_plans.all()}
    plan_now = plans.get(here)
    late_days = 0
    if plan_now and plan_now.end_date and plan_now.end_date < today and here not in ("live", "close"):
        late_days = (today - plan_now.end_date).days
    crunch = [c for c in product.crunch_items.all() if not c.done]
    next_crunch = min(crunch, key=lambda c: c.due_date) if crunch else None
    return {
        "product": product, "stage": here, "stage_label": lc.LABELS[here], "enabled": enabled, "days": lc.days_in_stage(product),
        "pod": lc.pod_users(product), "late_days": late_days, "plans": plans,
        "crunch_open": len(crunch), "next_crunch": next_crunch,
        "next_crunch_state": lc.crunch_state(next_crunch, today) if next_crunch else "",
        "off_json": ",".join(k for k in lc.KEYS if k not in enabled),
    }


def _journey(card, product):
    """Nine nodes for one project: done, current, upcoming or not used, with the date each was entered."""
    reached = {}
    for seg in lc.history(product):
        reached.setdefault(seg["stage"], seg)
    nodes = []
    for key, label in lc.STAGES:
        plan = card["plans"].get(key)
        state = "off" if key not in card["enabled"] else "now" if key == card["stage"] else "done" if key in reached and key != card["stage"] else "next"
        nodes.append({"key": key, "label": label, "state": state, "since": reached.get(key, {}).get("start"),
                      "days": reached.get(key, {}).get("days"), "plan": plan})
    return nodes


def board_cards(request):
    """The cards of the projects the person can open, with the board's filters: q, lead (an id or none), late, crunch."""
    products = (accessible_products(request.user, request.company)
                .select_related("lead").prefetch_related("phase_plans", "crunch_items", "pod_members__user")
                .order_by("name"))
    today = timezone.localdate()
    q = request.GET.get("q", "").strip()
    lead = request.GET.get("lead", "")
    if q:
        products = products.filter(name__icontains=q)
    if lead == "none":
        products = products.filter(lead__isnull=True)
    elif row_id(lead):
        products = products.filter(lead_id=row_id(lead))
    cards = [_card(p, today) for p in products]
    if request.GET.get("late"):
        cards = [c for c in cards if c["late_days"]]
    if request.GET.get("crunch"):
        cards = [c for c in cards if c["crunch_open"]]
    return cards








def _people(request):
    """Everyone in the company, each with their role, for the Pod picker."""
    from apps.accounts.models import Membership

    roles = dict(Membership.objects.filter(company=request.company).values_list("user_id", "role"))
    people = list(_members(request))
    for u in people:
        u.pj_role = roles.get(u.pk, "")
    return people


def _members(request, product=None):
    User = get_user_model()
    if product is not None:
        return product_users(product, request.company)
    return User.objects.filter(memberships__company=request.company).order_by("username").distinct()






def redirect_url(product):
    from django.urls import reverse

    return reverse("products:project_lifecycle", kwargs={"pk": product.pk})


def _schedule_from(post):
    rows = {}
    for key in lc.KEYS:
        row = {"start": post.get(f"s_{key}"), "end": post.get(f"e_{key}"), "hours": post.get(f"h_{key}")}
        if any(row.values()):
            rows[key] = row
    return rows


def _team_from(request, post):
    ids = {row_id(i) for i in post.getlist("pod")} - {None}
    lead_id = row_id(post.get("lead", ""))
    users = {u.pk: u for u in _members(request).filter(pk__in=ids | ({lead_id} if lead_id else set()))}
    return users.get(lead_id), [users[i] for i in ids if i in users]








