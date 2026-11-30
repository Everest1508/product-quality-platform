"""Staff changes to CardSnap users and to the email settings, shared by the HTML pages and the web API.
Callers check `access.is_platform_admin` first. The API key is never returned or logged."""
from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from apps.appauth import mailflare_backend, service
from apps.appauth.models import AppCard, MailflareConfig
from apps.dashboards.service import log_activity

ACTIONS = ("revoke", "restore", "logout", "delete", "purge")
EMAIL_FIELDS = ("api_url", "mailbox_id", "from_address")


def action_problem(user, action):
    """A deleted account stays deleted: revoking it and then restoring it would bring it back."""
    if user.status == "deleted" and action in ("revoke", "restore", "delete"):
        return "A deleted user cannot be restored." if action == "restore" else "That user is already deleted."
    return None


def act(user, action, request, reason=""):
    """One of ACTIONS. Returns the message for the person. Check `action_problem` first."""
    now = timezone.now()
    if action == "purge":
        # Permanent: the row (and its sessions) is gone, so the email can sign up again. Events stay, unlinked.
        email = user.email
        user.delete()
        return f"{email} permanently deleted. That email can sign up again."
    if action == "revoke":
        user.status, user.revoked_at = "revoked", now
        user.revoked_reason = (reason or "").strip()[:255]
        user.save(update_fields=["status", "revoked_at", "revoked_reason"])
        service.force_logout(user)  # deletes sessions and kills live access tokens
        message = f"{user.email} revoked."
    elif action == "restore":
        user.status, user.revoked_at, user.revoked_reason = "active", None, ""
        user.save(update_fields=["status", "revoked_at", "revoked_reason"])
        message = f"{user.email} restored."
    elif action == "logout":
        service.force_logout(user)
        message = f"{user.email} signed out everywhere."
    else:
        user.status, user.deleted_at = "deleted", now
        user.save(update_fields=["status", "deleted_at"])
        AppCard.objects.live().filter(user=user).update(deletion_requested_at=now)  # hidden now, purged later
        service.force_logout(user)
        message = f"{user.email} deleted."
    service.log_event(user, {"logout": "force_logout"}.get(action, action), request)
    return message


def email_problems(values, key):
    """{field: why} for the Mailflare settings; empty when they can be saved."""
    row = MailflareConfig.objects.first()
    problems = {}
    if not values["api_url"].startswith("https://") or len(values["api_url"]) > 300:
        problems["api_url"] = "The API URL must start with https://"
    if not values["mailbox_id"] or len(values["mailbox_id"]) > 120:
        problems["mailbox_id"] = "Enter the mailbox ID"
    if "@" not in values["from_address"] or len(values["from_address"]) > 254:
        problems["from_address"] = "Enter the mailbox's email address"
    if not key and not row:
        problems["api_key"] = "Enter the API key"
    elif not key and values["api_url"] != row.api_url:
        # Otherwise pointing the URL somewhere else would send the saved key there, and it is write-only.
        problems["api_key"] = "Enter the API key again to change the API URL"
    return problems


def save_email(company, actor, values, key):
    """A blank key keeps the saved one. Check `email_problems` first."""
    row = MailflareConfig.objects.first() or MailflareConfig()
    row.api_url, row.mailbox_id, row.from_address = (values[k] for k in EMAIL_FIELDS)
    row.updated_by = actor
    if key:
        row.api_key_encrypted = mailflare_backend.encrypt_key(key)
    row.save()
    log_activity(company, "email_settings", "Mailflare settings saved", actor=actor)


def clear_email(company, actor):
    MailflareConfig.objects.all().delete()
    log_activity(company, "email_settings", "Mailflare key removed", actor=actor)


def send_test(actor):
    """(sent, message): a test email to the person's own address."""
    if not actor.email:
        return False, "Your account has no email address to send the test to."
    try:
        send_mail("CardSnap test email", "If you can read this, the CRM can send email through Mailflare.",
                  settings.DEFAULT_FROM_EMAIL, [actor.email], fail_silently=False)
    except Exception as exc:  # shown to the admin only; the key is never part of these messages
        return False, f"Test failed: {exc}"
    return True, f"Test email sent to {actor.email}."
