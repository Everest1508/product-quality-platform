from datetime import date, datetime, time

from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import Company, Membership, User
from apps.notifications.models import Notification
from apps.reminders import service
from apps.reminders.models import Reminder


def at(day, hour, minute=0):
    return timezone.make_aware(datetime.combine(day, time(hour, minute)), timezone.get_current_timezone())


class ReminderTest(TestCase):
    def setUp(self):
        self.co = Company.objects.create(name="Acme", slug="acme-rem")
        self.a = User.objects.create_user("a", password="x")
        self.b = User.objects.create_user("b", password="x")
        self.outsider = User.objects.create_user("o", password="x")
        for u in (self.a, self.b):
            Membership.objects.create(user=u, company=self.co, role="developer")

    def make(self, **kw):
        r = Reminder.objects.create(company=self.co, created_by=self.a, title="Stand-up", time=time(10, 0), **kw)
        r.recipients.set([self.a, self.b])
        return r

    def test_days(self):
        monday, saturday = date(2026, 12, 7), date(2026, 12, 5)
        self.assertTrue(service.is_day(self.make(frequency="weekdays"), monday))
        self.assertFalse(service.is_day(self.make(frequency="weekdays"), saturday))
        self.assertTrue(service.is_day(self.make(frequency="weekly", weekday=0), monday))
        self.assertTrue(service.is_day(self.make(frequency="monthly", day_of_month=31), date(2026, 2, 28)))
        self.assertFalse(service.is_day(self.make(frequency="monthly", day_of_month=15), date(2026, 2, 28)))

    def test_sends_once_a_day_to_everyone_after_its_time(self):
        self.make(frequency="daily")
        day = date(2026, 12, 7)
        self.assertEqual(service.send_due(at(day, 9, 59)), 0)
        self.assertEqual(service.send_due(at(day, 10, 1)), 1)
        self.assertEqual(Notification.objects.filter(title="Stand-up").count(), 2)
        self.assertEqual(service.send_due(at(day, 10, 5)), 0)

    def test_api_creates_for_teammates_only(self):
        self.client.force_login(self.a)
        s = self.client.session
        from django.conf import settings
        s[settings.ACTIVE_COMPANY_SESSION_KEY] = self.co.pk
        s.save()
        body = {"title": "Pay rent", "frequency": "monthly", "day_of_month": 1, "time": "09:00", "recipient_ids": [self.b.pk]}
        ok = self.client.post("/api/web/v1/reminders/", body, content_type="application/json")
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(Reminder.objects.get().recipients.get().pk, self.b.pk)
        bad = self.client.post("/api/web/v1/reminders/", {**body, "recipient_ids": [self.outsider.pk]}, content_type="application/json")
        self.assertEqual(bad.status_code, 400)
        weekly = self.client.post("/api/web/v1/reminders/", {"title": "x", "frequency": "weekly", "time": "09:00"}, content_type="application/json")
        self.assertEqual(weekly.status_code, 400)
