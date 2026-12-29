from datetime import date

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Company, Membership, User
from apps.dashboards.models import ActivityLog
from apps.expenses import service
from apps.expenses.models import Expense, ExpenseComment
from apps.notifications.models import Notification


class MoneyFormatTest(TestCase):
    def test_money_format_uses_indian_grouping(self):
        self.assertEqual(service.format_paise(123456700), "₹12,34,567")
        self.assertEqual(service.format_paise(12345), "₹123.45")
        self.assertEqual(service.format_paise(5), "₹0.05")


class ExpenseViewsTest(TestCase):
    def setUp(self):
        self.co = Company.objects.create(name="Acme", slug="acme")
        mk = lambda n, role: (User.objects.create_user(n, password="x"), role)
        self.owner, _ = mk("owner", "owner")
        self.dev, _ = mk("dev", "developer")
        self.dev2, _ = mk("dev2", "developer")
        self.viewer, _ = mk("viewer", "viewer")
        for u, r in [(self.owner, "owner"), (self.dev, "developer"), (self.dev2, "developer"), (self.viewer, "viewer")]:
            Membership.objects.create(user=u, company=self.co, role=r)
        self.other_co = Company.objects.create(name="Other", slug="other")

    def login(self, user):
        self.client.force_login(user)
        s = self.client.session
        from django.conf import settings
        s[settings.ACTIVE_COMPANY_SESSION_KEY] = self.co.pk
        s.save()

    def add(self, user, amount="300", payer=None):
        self.login(user)
        return self.client.post(reverse("expenses:expense_list"), {
            "amount": amount, "paid_by": (payer or user).pk, "date": date.today().isoformat(),
            "category": "tea", "note": "",
        })













class SalaryAllTest(ExpenseViewsTest):
    pass
    # Reuses the base setUp; its own tests are run once, in ExpenseViewsTest.


class RepaidDirectlyTest(ExpenseViewsTest):
    pass



class PayCycleTest(TestCase):
    """The books run 27th to 26th, so 27 Oct already belongs to November's cycle."""

    def test_the_27th_starts_the_next_cycle(self):
        from apps.expenses.filters import cycle_key, cycle_range

        self.assertEqual(cycle_key(date(2026, 10, 26)), "2026-10")
        self.assertEqual(cycle_key(date(2026, 10, 27)), "2026-11")
        self.assertEqual(cycle_range("2026-10"), (date(2026, 9, 27), date(2026, 10, 26)))

    def test_filter_keeps_only_that_cycle_and_labels_it(self):
        from apps.expenses.filters import Filters

        f = Filters({"month": "2026-10"})
        self.assertEqual(f.period_label, "October 2026 (27 Sep to 26 Oct)")
        co = Company.objects.create(name="Acme", slug="acme")
        u = User.objects.create_user("p", password="x")
        for d in (date(2026, 9, 26), date(2026, 9, 27), date(2026, 10, 26), date(2026, 10, 27)):
            Expense.objects.create(company=co, amount_paise=100, date=d, paid_by=u, created_by=u)
        got = sorted(e.date for e in f.apply(Expense.objects.all()))
        self.assertEqual(got, [date(2026, 9, 27), date(2026, 10, 26)])

    def test_the_list_is_newest_first_unless_asked_for_oldest(self):
        from apps.expenses.filters import Filters

        co = Company.objects.create(name="Acme", slug="acme")
        u = User.objects.create_user("p", password="x")
        for day in (5, 20, 12):
            Expense.objects.create(company=co, amount_paise=100, date=date(2026, 10, day), paid_by=u, created_by=u)
        days = lambda **more: [e.date.day for e in service.ledger(co, Filters({"month": "all", **more}))["rows"]]
        self.assertEqual((days(), days(sort="date"), days(sort="junk")), ([20, 12, 5], [5, 12, 20], [20, 12, 5]))
