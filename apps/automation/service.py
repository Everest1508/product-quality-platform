"""Automation rule list rules and changes, shared by the HTML pages and the web API.

Which rules a person may open comes from `apps.products.access.accessible_rules`.
"""
from apps.core.ids import row_id
from apps.dashboards.service import log_activity

SORT_MAP = {
    "created": "created_at",
    "-created": "-created_at",
    "name": "name",
    "-name": "-name",
    "fired": "-trigger_count",
    "-fired": "trigger_count",
}


def filter_rules(request, qs):
    product = request.GET.get("product")
    if product:  # junk must give nothing: filtering by None would list the rows that have no product
        qs = qs.filter(product_id=row_id(product)) if row_id(product) else qs.none()
    search = request.GET.get("q", "").strip()
    if search:
        qs = qs.filter(name__icontains=search)
    trigger = request.GET.get("trigger")
    if trigger:
        qs = qs.filter(trigger_type=trigger)
    active = request.GET.get("active")
    if active == "1":
        qs = qs.filter(is_active=True)
    elif active == "0":
        qs = qs.filter(is_active=False)
    return qs.order_by(SORT_MAP.get(request.GET.get("sort", "-created"), "-created_at"), "-pk")


def _log(company, event, title, actor, pk, **metadata):
    log_activity(company, event, title, actor=actor, target_content_type="rule", target_object_id=pk,
                 metadata=metadata)


def save_rule(form, company, actor):
    """Create or update, from a valid `AutoTicketRuleForm`."""
    created = form.instance.pk is None
    rule = form.save(commit=False)
    rule.company = company
    rule.save()
    word = "created" if created else "updated"
    _log(company, f"rule_{word}", f"Rule '{rule.name}' {word}", actor, rule.pk, product_id=rule.product_id)
    return rule


def set_active(rule, active, actor):
    rule.is_active = active
    rule.save(update_fields=["is_active"])
    word = "enabled" if active else "disabled"
    _log(rule.company, "rule_toggled", f"Rule '{rule.name}' {word}", actor, rule.pk,
         product_id=rule.product_id, is_active=active)
    return word


def delete_rule(rule, actor):
    pk, name, company, product_id = rule.pk, rule.name, rule.company, rule.product_id
    rule.delete()
    _log(company, "rule_deleted", f"Rule '{name}' deleted", actor, pk, product_id=product_id)
