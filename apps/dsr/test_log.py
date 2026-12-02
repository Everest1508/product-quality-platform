from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Company, Membership
from apps.dsr.models import DSREntry
from apps.products.models import Product, ProductAccess
from apps.tickets.models import Ticket

User = get_user_model()


class LogBase(TestCase):
    def setUp(self):
        self.co = Company.objects.create(name="Acme", slug="acme")
        self.owner = User.objects.create_user("owner", password="pw")
        self.dev = User.objects.create_user("dev", password="pw")
        Membership.objects.create(user=self.owner, company=self.co, role="owner")
        Membership.objects.create(user=self.dev, company=self.co, role="developer")
        self.product = Product.objects.create(company=self.co, name="Aum", slug="aum", key="AUM")
        ProductAccess.objects.create(company=self.co, user=self.dev, product=self.product)
        self.today = timezone.localdate()

    def login(self, name):
        self.client.login(username=name, password="pw")
        s = self.client.session
        s["active_company_id"] = self.co.pk
        s.save()

    def entry(self, user=None, **kw):
        kw.setdefault("date", self.today)
        return DSREntry.objects.create(company=self.co, user=user or self.dev, task_name=kw.pop("task_name", "Task"), hours_spent=kw.pop("hours_spent", Decimal("1.00")), is_auto_logged=False, **kw)


class LogViewTest(LogBase):
    pass







class NeedsTimeTest(LogBase):
    def long_ticket(self):
        t = Ticket.objects.create(company=self.co, product=self.product, title="Slow one", status="in_progress")
        t.set_assignees([self.dev])
        Ticket.objects.filter(pk=t.pk).update(created_at=timezone.now() - timedelta(days=11, hours=1))
        t.refresh_from_db()
        return t





class DateSpanAndTodayWorkTest(LogBase):
    pass





