"""Which reminders are due and who hears about them. Run `manage.py send_reminders` from cron every few minutes."""
import calendar

from django.utils import timezone

from apps.accounts.models import Membership
from apps.notifications import service as notes
from apps.notifications.models import Notification
from apps.reminders.models import Reminder

F = Reminder.Frequency


def is_day(reminder, day):
    """Does this reminder fire on `day`? A monthly one set for the 31st fires on the last day of a short month."""
    if reminder.frequency == F.DAILY:
        return True
    if reminder.frequency == F.WEEKDAYS:
        return day.weekday() < 5
    if reminder.frequency == F.WEEKLY:
        return day.weekday() == reminder.weekday
    last = calendar.monthrange(day.year, day.month)[1]
    return day.day == min(reminder.day_of_month or 1, last)


def check(frequency, weekday, day_of_month):
    """The reason these settings cannot be saved, or None."""
    if frequency == F.WEEKLY and weekday is None:
        return "Pick the day of the week."
    if frequency == F.MONTHLY and not day_of_month:
        return "Pick the day of the month."
    return None


def teammates(company, user_ids):
    """Only people in the same company can be reminded."""
    return list(Membership.objects.filter(company=company, user_id__in=user_ids).select_related("user"))


def send_due(now=None, dry_run=False):
    """Notify everyone for each reminder that is due now and not yet sent today. Returns how many reminders fired."""
    now = timezone.localtime(now or timezone.now())
    today = now.date()
    fired = 0
    for reminder in Reminder.objects.filter(active=True).exclude(last_sent_on=today).select_related("company"):
        if reminder.time > now.time() or not is_day(reminder, today):
            continue
        fired += 1
        if dry_run:
            continue
        reminder.last_sent_on = today
        reminder.save(update_fields=["last_sent_on"])
        for user in reminder.recipients.all():
            notes.notify(user=user, company=reminder.company, kind=Notification.Kind.SYSTEM,
                         title=reminder.title, body=reminder.note, url="/home")
    return fired
