"""The numbers in the sidebar, the page headers and the product cards must agree."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Company, Membership
from apps.ingestion.models import ErrorGroup
from apps.products.models import Product, ProductAccess
from apps.tickets.models import Ticket

User = get_user_model()


class OpenCountsTest(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Acme", slug="acme")
        self.owner = User.objects.create_user("own", "o@t.local", "pass1234")
        Membership.objects.create(user=self.owner, company=self.company, role="owner")
        self.dev = User.objects.create_user("dev", "d@t.local", "pass1234")
        Membership.objects.create(user=self.dev, company=self.company, role="developer")
        self.p1 = Product.objects.create(name="One", slug="one", company=self.company)
        self.p2 = Product.objects.create(name="Two", slug="two", company=self.company)
        ProductAccess.objects.create(company=self.company, product=self.p1, user=self.dev)
        for product, status in [(self.p1, "open"), (self.p1, "in_progress"), (self.p1, "resolved"),
                                (self.p2, "open"), (self.p2, "closed")]:
            Ticket.objects.create(company=self.company, product=product, title=f"t {status}", status=status, created_by=self.owner)
        for product, status in [(self.p1, "open"), (self.p1, "ignored"), (self.p2, "open"), (self.p2, "resolved")]:
            ErrorGroup.objects.create(company=self.company, product=product, fingerprint=f"{product.pk}{status}", title=f"e {status}", status=status)

    def login(self, user):
        self.client.login(username=user.username, password="pass1234")




















class UnreadBadgeTest(OpenCountsTest):
    """The sidebar badge counts open items this person has not read."""




