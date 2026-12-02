from unittest.mock import patch
from datetime import timedelta

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Company, Membership, User
from apps.notifications.models import Notification
from apps.products.models import Product
from apps.tickets.models import Ticket, TicketComment









class FeatureRoundTwoTest(TestCase):
    def setUp(self):
        from datetime import datetime

        self.datetime = datetime
        self.user = User.objects.create_user("alice", "a@t.com", "pass1234")
        self.dev = User.objects.create_user("bob", "b@t.com", "pass1234")
        self.company = Company.objects.create(name="Acme", slug="acme")
        Membership.objects.create(user=self.user, company=self.company, role="owner")
        Membership.objects.create(user=self.dev, company=self.company, role="owner")
        self.product = Product.objects.create(name="App", slug="app", company=self.company)
        self.client.login(username="alice", password="pass1234")

    def _record(self, user, day, at_in, at_out=None):
        from apps.attendance.models import AttendanceRecord

        tz = timezone.get_current_timezone()
        aware = lambda t: timezone.make_aware(self.datetime.combine(day, t), tz)
        return AttendanceRecord.objects.create(
            company=self.company, user=user, date=day, check_in=aware(at_in),
            check_out=aware(at_out) if at_out else None,
        )



    def test_dsr_nudge_after_the_day_ends_and_only_one_bell_line(self):
        from datetime import time

        from apps.dashboards import service as dash

        today = timezone.localdate()
        if today.weekday() >= 5:
            self.skipTest("weekend: no DSR is owed")
        self._record(self.user, today, time(10, 0), time(18, 30))
        attendance = dash._personal_attendance(self.company, self.user, today)
        self.assertTrue(dash._dsr_nudge(self.company, self.user, today, attendance))
        self.assertTrue(dash._dsr_nudge(self.company, self.user, today, attendance))
        self.assertEqual(Notification.objects.filter(user=self.user, title=dash.DSR_NUDGE_TITLE).count(), 1)



