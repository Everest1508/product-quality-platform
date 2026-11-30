"""Every change to a product, its hosting, versions, API keys, access list and milestones, with the activity log.
Used by the HTML pages and the web API. Callers check who may do it first."""
import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.core.timefmt import t12
from apps.dashboards.service import log_activity
from apps.products.models import APIKey, ProductAccess, ProductMilestone

# Who may create, rotate and revoke keys. A key lets an application write into the
# product, so it is for the people who work on it, not for viewers or support.
KEY_MANAGER_ROLES = ("owner", "admin", "developer")
ROTATE_GRACE = {"now": None, "1d": timedelta(days=1), "7d": timedelta(days=7)}
PATH_RE = re.compile(r"^/[A-Za-z0-9._/@+-]*$")
MAX_ORDER = 1000


def _log(company, event, title, actor, target=None, target_id=None, **extra):
    log_activity(company, event, title, actor=actor, target_content_type=target or "", target_object_id=target_id, **extra)


# --- the product ------------------------------------------------------------

def _add_milestones(product, milestones):
    for order, (title, target_date) in enumerate(milestones, 1):
        ProductMilestone.objects.create(company=product.company, product=product, title=title,
                                        target_date=target_date, order=order)


def create_product(form, actor, milestones=()):
    """`form` is a valid ProductCreateForm; `milestones` is [(title, date)]."""
    product = form.save()
    _add_milestones(product, milestones)
    _log(product.company, "product_created", f"Product '{product.name}' created", actor, "product", product.pk,
         description=product.description[:200])
    return product


def update_product(form, actor, milestones=()):
    product = form.save()
    _add_milestones(product, milestones)
    _log(product.company, "product_updated", f"Product '{product.name}' updated", actor, "product", product.pk)
    return product


def delete_product(product, actor):
    pk, name, company = product.pk, product.name, product.company
    product.delete()
    _log(company, "product_deleted", f"Product '{name}' deleted", actor, "product", pk)


# --- hosting ----------------------------------------------------------------

def clean_server_path(raw):
    path = (raw or "").strip()
    return path.rstrip("/") if len(path) > 1 else path


def path_problem(path):
    """Serop keeps people inside this directory, so it is held to plain absolute path characters with no `..`."""
    if len(path) > 500 or not PATH_RE.match(path) or ".." in path.split("/") or path == "/":
        return "Give the project's directory as an absolute path, like /var/www/my-app."
    return None


def set_hosting(product, server, path, actor):
    """`server` None clears it. Check `path_problem` first when there is a server."""
    product.server = server
    product.server_path = path if server else ""
    product.save(update_fields=["server", "server_path"])
    _log(product.company, "product_hosting_updated",
         f"Hosting for '{product.name}' " + (f"set to {server.name}:{product.server_path}" if server else "cleared"),
         actor, "product", product.pk)


# --- versions ---------------------------------------------------------------

@transaction.atomic
def add_version(form, product, actor):
    """`form` is a valid VersionCreateForm made with this product."""
    version = form.save(commit=False)
    version.product, version.company = product, product.company
    if version.is_current:
        product.versions.filter(is_current=True).update(is_current=False)
    version.save()
    _log(product.company, "version_added", f"Version '{version.version_string}' added to {product.name}", actor,
         "version", version.pk, metadata={"product_id": product.pk, "is_current": version.is_current})
    return version


def delete_version(version, product, actor):
    pk, name = version.pk, version.version_string
    version.delete()
    _log(product.company, "version_removed", f"Version '{name}' removed from {product.name}", actor, "version", pk,
         metadata={"product_id": product.pk})


# --- access -----------------------------------------------------------------

def grant_access(product, user, actor):
    """True when it was new. Check that `user` is in the company first."""
    row, created = ProductAccess.objects.get_or_create(product=product, user=user, company=product.company)
    if created:
        _log(product.company, "access_granted", f"{user.username} granted access to {product.name}", actor,
             "product_access", row.pk, metadata={"product_id": product.pk, "user_id": user.pk})
    return created


def revoke_access(product, user, actor):
    """True when there was access to remove."""
    removed = ProductAccess.objects.filter(product=product, user=user, company=product.company).delete()[0]
    if removed:
        _log(product.company, "access_revoked", f"{user.username} access to {product.name} removed", actor,
             "product_access", metadata={"product_id": product.pk, "user_id": user.pk})
    return bool(removed)


# --- API keys ---------------------------------------------------------------

def create_key(product, name, actor):
    """(row, raw key). The raw key exists only in this return value."""
    name = (name or "").strip()[:100] or "default"
    key, raw = APIKey.create_key(product=product, name=name)
    _log(product.company, "api_key_created", f"API key '{name}' created for {product.name}", actor, "api_key", key.pk,
         metadata={"product_id": product.pk})
    return key, raw


def revoke_key(key, actor):
    key.is_active, key.revoked_at = False, timezone.now()
    key.save(update_fields=["is_active", "revoked_at"])
    _log(key.product.company, "api_key_revoked", f"API key '{key.name}' revoked", actor, "api_key", key.pk,
         metadata={"product_id": key.product_id})


def rotate_key(old, grace, actor):
    """A new key at once; the old one stops now or after a grace period. Check `old.is_usable` and `grace` first."""
    new, raw = APIKey.create_key(product=old.product, name=old.name)
    now, delta = timezone.now(), ROTATE_GRACE[grace]
    if delta is None:
        old.is_active, old.revoked_at, old.expires_at = False, now, None
    else:
        end = now + delta
        old.expires_at = min(old.expires_at, end) if old.expires_at else end
    old.save(update_fields=["is_active", "revoked_at", "expires_at"])
    _log(old.product.company, "api_key_rotated", f"API key '{old.name}' rotated for {old.product.name}", actor,
         "api_key", new.pk,
         description="Old key revoked now" if delta is None else f"Old key works until {old.expires_at:%b %d}, {t12(old.expires_at)}",
         metadata={"product_id": old.product_id, "old_key_id": old.pk, "grace": grace})
    return new, raw


# --- milestones -------------------------------------------------------------

def add_milestone(product, actor, title, target_date, order=1):
    milestone = ProductMilestone.objects.create(
        company=product.company, product=product, title=title, target_date=target_date,
        order=min(max(order, 1), MAX_ORDER))  # a negative or huge number does not fit the column
    _log(product.company, "milestone_added", f"Milestone '{title}' added to {product.name}", actor,
         description=f"Target date {target_date:%b %d, %Y}",
         metadata={"product_id": product.pk, "title": title, "target_date": target_date.isoformat()})
    return milestone


def toggle_milestone(milestone, actor):
    """upcoming -> in progress -> completed -> upcoming."""
    status, before = ProductMilestone.Status, milestone.status
    milestone.status = {status.UPCOMING: status.IN_PROGRESS, status.IN_PROGRESS: status.COMPLETED,
                        status.OVERDUE: status.COMPLETED}.get(before, status.UPCOMING)
    milestone.completed_at = timezone.now() if milestone.status == status.COMPLETED else None
    milestone.save()
    _log(milestone.product.company, "milestone_toggled",
         f"Milestone '{milestone.title}' is now {milestone.get_status_display().lower()}", actor,
         description=f"{status(before).label} → {milestone.get_status_display()}",
         metadata={"product_id": milestone.product_id, "from": before, "to": milestone.status})
    return milestone


def delete_milestone(milestone, actor):
    product, title = milestone.product, milestone.title
    milestone.delete()
    _log(product.company, "milestone_deleted", f"Milestone \"{title}\" removed from {product.name}", actor,
         metadata={"product_id": product.pk, "title": title})
