import re
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from apps.dashboards.service import log_activity
from apps.leads.models import Lead, LeadLog, LeadWebhook, new_token
from apps.notifications.models import Notification
from apps.notifications.service import mark_read
from apps.products.models import Product

LOGGABLE = [k for k, _ in LeadLog.Kind.choices if k not in ("status", "converted")]
# A column's total comes from the amount asked for at that stage.
STAGE_AMOUNTS = {Lead.Status.QUOTE_SENT: "quoted_amount", Lead.Status.WON: "won_amount"}


def clear_bell(user, company):
    """Looking at the leads clears this person's "new lead" bell items and sidebar count."""
    ids = Notification.objects.filter(user=user, company=company, kind=Notification.Kind.LEAD).values_list("pk", flat=True)
    mark_read(user, company, ids=list(ids))


def pipeline(company):
    """The board: one column per stage, newest lead first. Website submissions are not on it."""
    leads = list(Lead.objects.filter(company=company, is_submission=False).order_by("-created_at"))
    columns = {v: {"key": v, "label": t, "leads": [], "total": None} for v, t in Lead.Status.choices}
    for lead in leads:
        columns[lead.status]["leads"].append(lead)
    for key, field in STAGE_AMOUNTS.items():
        columns[key]["total"] = sum((getattr(l, field) or 0 for l in columns[key]["leads"]), Decimal(0))
    return list(columns.values()), leads


def parse_amount(raw):
    """A positive money value that fits the column, or None."""
    try:
        d = Decimal(re.sub(r"[,\s₹]", "", raw or ""))
    except InvalidOperation:
        return None
    return d.quantize(Decimal("0.01")) if d.is_finite() and 0 < d < Decimal(10) ** 10 else None


def move_problem(lead, status, amount, reason):
    """Why this move is not allowed, as (field at fault or None, message); or None."""
    if status not in Lead.Status.values:
        return "status", "Unknown stage."
    if not reason and status != lead.status:
        return "reason", "Say why you are moving this lead."
    if lead.product_id:
        return None, "This lead is already a project."
    if status in STAGE_AMOUNTS and status != lead.status and amount is None:
        return "amount", "Enter the amount " + ("quoted." if status == Lead.Status.QUOTE_SENT else "it was won for.")
    return None


def convert_problem(lead):
    if lead.product_id:
        return "This lead is already a project."
    if lead.status != Lead.Status.WON:
        return "Only won leads can become a project."
    return None


def add_by_hand(company, actor, data):
    """`data` is a valid `NewLeadForm.cleaned_data`."""
    lead = Lead.objects.create(company=company, **data)
    add_log(lead, actor, "Lead added by hand")
    return lead


def log_entry(lead, actor, kind, title, text):
    """Something that happened: a call, an email, a meeting. False when there is nothing to write."""
    kind = kind if kind in LOGGABLE else LeadLog.Kind.NOTE
    title, text = (title or "").strip()[:200], (text or "").strip()[:2000]
    if not (title or text):
        return False
    add_log(lead, actor, text, kind, title=title)
    return True


def promote(submission, actor):
    """A website form submission becomes a lead in the pipeline, once an admin says so."""
    submission.is_submission = False
    submission.save(update_fields=["is_submission"])
    add_log(submission, actor, "Promoted from a website form submission")
    log_activity(submission.company, "lead_created", f"Lead created: {submission.full_name}",
                 actor=actor, target_content_type="lead", target_object_id=submission.pk)


def delete_lead(lead, actor):
    """Its activity goes with it; a project made from it stays."""
    pk, name, company = lead.pk, lead.full_name, lead.company
    lead.delete()
    log_activity(company, "lead_deleted", f"Lead deleted: {name}", actor=actor,
                 target_content_type="lead", target_object_id=pk)


def webhook(company):
    return LeadWebhook.objects.get_or_create(company=company)[0]


def rotate_webhook(company):
    """A new secret address; the old one stops working at once."""
    return LeadWebhook.objects.update_or_create(company=company, defaults={"token": new_token()})[0]


def add_log(lead, author, text, kind=LeadLog.Kind.NOTE, title="", **move):
    return LeadLog.objects.create(lead=lead, author=author, kind=kind, title=title, text=text, **move)


def set_status(lead, status, actor, amount=None, reason=""):
    """Move a lead. Quotation sent and Won each need an amount; the caller validates it."""
    if status == lead.status:
        return
    old = lead.status
    fields = ["status"]
    lead.status = status
    if status == Lead.Status.QUOTE_SENT:
        lead.quoted_amount = amount
        fields.append("quoted_amount")
    elif status == Lead.Status.WON:
        lead.won_amount = amount
        fields.append("won_amount")
    else:
        amount = None
    lead.save(update_fields=fields)
    add_log(lead, actor, reason, LeadLog.Kind.STATUS, from_status=old, to_status=status, amount=amount)


def _free_name(company, base):
    name, n = base, 2
    while Product.objects.filter(company=company, slug=slugify(name)).exists():
        name = f"{base} {n}"
        n += 1
    return name


@transaction.atomic
def convert(lead, actor):
    """Turn a lead into a project, once. Returns the project (the existing one if already converted)."""
    if lead.product_id:
        return lead.product
    base = lead.company_name or lead.full_name
    product = Product(
        company=lead.company,
        name=_free_name(lead.company, base),
        description=lead.details[:2000],
        lead=actor,
    )
    product.slug = slugify(product.name)
    product.save()
    lead.product = product
    lead.converted_at = timezone.now()
    lead.save(update_fields=["product", "converted_at"])
    add_log(lead, actor, f"Converted to project {product.name}", LeadLog.Kind.CONVERTED)
    log_activity(
        lead.company, "product_created", f"Project '{product.name}' created from a website lead",
        description=lead.full_name, actor=actor, target_content_type="product", target_object_id=product.pk,
    )
    return product
