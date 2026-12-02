from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Company, Membership, User

from apps.dashboards.models import Todo


class TodoTest(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Acme")
        self.me = User.objects.create_user("me", password="x")
        self.other = User.objects.create_user("other", password="x")
        for u in (self.me, self.other):
            Membership.objects.create(user=u, company=self.company, role="viewer")
        self.client.force_login(self.me)
        s = self.client.session
        s["active_company_id"] = self.company.pk
        s.save()









    def test_overdue_reminder_goes_out_once_a_day(self):
        from datetime import timedelta

        from django.core.management import call_command
        from django.utils import timezone

        from apps.notifications.models import Notification

        Todo.objects.create(user=self.me, company=self.company, text="late", due=timezone.localdate() - timedelta(days=1))
        Todo.objects.create(user=self.other, company=self.company, text="fine", due=timezone.localdate())
        call_command("notify_todos")
        call_command("notify_todos")
        self.assertEqual(Notification.objects.filter(user=self.me, title="You have overdue to-dos").count(), 1)
        self.assertFalse(Notification.objects.filter(user=self.other).exists())






