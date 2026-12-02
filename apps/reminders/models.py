from django.conf import settings
from django.db import models


class Reminder(models.Model):
    """A repeating nudge (daily, weekly or monthly) sent to its recipients through their notifications."""

    class Frequency(models.TextChoices):
        DAILY = "daily", "Every day"
        WEEKDAYS = "weekdays", "Every weekday"
        WEEKLY = "weekly", "Every week"
        MONTHLY = "monthly", "Every month"

    company = models.ForeignKey("accounts.Company", on_delete=models.CASCADE, related_name="reminders")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="reminders_created")
    recipients = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name="reminders")
    title = models.CharField(max_length=120)
    note = models.CharField(max_length=255, blank=True, default="")
    frequency = models.CharField(max_length=10, choices=Frequency.choices, default=Frequency.DAILY)
    weekday = models.PositiveSmallIntegerField(null=True, blank=True, help_text="0 Monday to 6 Sunday, for weekly.")
    day_of_month = models.PositiveSmallIntegerField(null=True, blank=True, help_text="1 to 31, for monthly. A short month uses its last day.")
    time = models.TimeField(help_text="Office time (Asia/Kolkata).")
    active = models.BooleanField(default=True)
    last_sent_on = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["time", "title"]

    def __str__(self):
        return self.title
