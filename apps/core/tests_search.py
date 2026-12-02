from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Company, Membership
from apps.ingestion.models import ErrorGroup
from apps.products.models import Product, ProductAccess
from apps.tickets.models import Ticket

User = get_user_model()


def make(username, company, role, first="", last=""):
    user = User.objects.create_user(username, f"{username}@t.local", "pass1234", first_name=first, last_name=last)
    Membership.objects.create(user=user, company=company, role=role)
    return user


@patch("apps.core.search.SEARCH_TICKETS", True)
class SearchTest(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Acme", slug="acme")
        self.other = Company.objects.create(name="Other", slug="other")
        self.owner = make("owner", self.company, "owner", "Olive", "Owen")
        self.dev = make("dev", self.company, "developer", "Dana", "Dev")
        self.outsider = make("outsider", self.other, "owner")
        self.open_product = Product.objects.create(name="Billing Portal", slug="billing", company=self.company)
        self.secret_product = Product.objects.create(name="Secret Vault", slug="vault", company=self.company)
        ProductAccess.objects.create(company=self.company, product=self.open_product, user=self.dev)
        self.open_ticket = Ticket.objects.create(company=self.company, product=self.open_product, title="Invoice emails go to spam", created_by=self.owner)
        self.secret_ticket = Ticket.objects.create(company=self.company, product=self.secret_product, title="Invoice vault leak", created_by=self.owner)
        self.foreign_ticket = Ticket.objects.create(
            company=self.other, product=Product.objects.create(name="Billing X", slug="bx", company=self.other),
            title="Invoice elsewhere", created_by=self.outsider,
        )
        self.open_error = ErrorGroup.objects.create(company=self.company, product=self.open_product, fingerprint="a", title="TimeoutError invoice sync")
        self.secret_error = ErrorGroup.objects.create(company=self.company, product=self.secret_product, fingerprint="b", title="TimeoutError vault sync")

    def search(self, user, q):
        self.client.login(username=user, password="pass1234")
        response = self.client.get(reverse("search"), {"q": q})
        self.assertEqual(response.status_code, 200)
        return {g["label"]: g["items"] for g in response.json()["groups"]}

    def titles(self, groups, label):
        return [i["title"] for i in groups.get(label, [])]






















class SearchMoreAreasTest(SearchTest):
    """Expenses, corrections, project updates and notifications are searchable too."""

    def setUp(self):
        super().setUp()
        from datetime import date

        from apps.attendance.models import AttendanceCorrection
        from apps.expenses.models import Expense
        from apps.notifications.models import Notification
        from apps.products.models import ProjectLogEntry

        Expense.objects.create(company=self.company, amount_paise=125000, date=date(2026, 10, 1), category="trip",
                               paid_by=self.owner, created_by=self.owner, note="Goa hotel")
        AttendanceCorrection.objects.create(company=self.company, user=self.dev, date=date(2026, 10, 2),
                                            reason="forgot to punch out")
        ProjectLogEntry.objects.create(company=self.company, product=self.open_product, body="Switched to the new gateway")
        ProjectLogEntry.objects.create(company=self.company, product=self.secret_product, body="Switched the vault gateway")
        Notification.objects.create(company=self.company, user=self.dev, title="Gateway review requested")






class CssBracesBalancedTest(TestCase):
    """One stray brace in a stylesheet silently drops every rule after it."""

    def test_each_css_file_has_balanced_braces(self):
        from pathlib import Path

        from django.conf import settings

        for f in sorted((Path(settings.BASE_DIR) / "templates/core/css").glob("*.css")):
            text = f.read_text()
            self.assertEqual(text.count("{"), text.count("}"), f.name)
