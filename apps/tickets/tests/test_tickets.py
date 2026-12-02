import re
from django.contrib.auth import get_user_model
from django.test import TestCase, Client
from django.urls import reverse

from apps.accounts.models import Company, Membership
from apps.products.models import Product, ProductAccess
from apps.tickets.models import Ticket, TicketComment

User = get_user_model()


class TicketModelTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@test.com", "pass1234")
        self.company = Company.objects.create(name="Acme", slug="acme")
        Membership.objects.create(user=self.user, company=self.company, role="owner")

    def test_valid_transition(self):
        ticket = Ticket.objects.create(
            company=self.company, title="Test", created_by=self.user,
        )
        self.assertTrue(ticket.can_transition_to("assigned"))
        ticket.transition_to("assigned")
        self.assertEqual(ticket.status, "assigned")

    def test_invalid_transition(self):
        ticket = Ticket.objects.create(
            company=self.company, title="Test", created_by=self.user,
        )
        self.assertFalse(ticket.can_transition_to("bogus"))
        with self.assertRaises(ValueError):
            ticket.transition_to("bogus")

    def test_full_lifecycle(self):
        ticket = Ticket.objects.create(
            company=self.company, title="Test", created_by=self.user,
        )
        for status in ["assigned", "in_progress", "testing", "resolved", "closed"]:
            ticket.transition_to(status)
        self.assertEqual(ticket.status, "closed")

    def test_dsr_auto_log_failure_is_logged_not_swallowed(self):
        from unittest import mock
        ticket = Ticket.objects.create(company=self.company, title="Test", created_by=self.user)
        ticket.transition_to("assigned")
        ticket.transition_to("in_progress")
        ticket.transition_to("testing")
        with mock.patch("apps.dsr.service.auto_log_ticket_dsr", side_effect=RuntimeError("boom")), \
                self.assertLogs("apps.tickets.models", level="ERROR") as logs:
            ticket.transition_to("resolved")
        self.assertEqual(ticket.status, "resolved")  # the status change still goes through
        self.assertIn("DSR auto-log failed", logs.output[0])


class TicketViewTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user("alice", "alice@test.com", "pass1234")
        self.company = Company.objects.create(name="Acme", slug="acme")
        Membership.objects.create(user=self.user, company=self.company, role="owner")
        self.product = Product.objects.create(name="App", slug="app", company=self.company)
        self.client.login(username="alice", password="pass1234")










    def test_overdue_property(self):
        from django.utils import timezone
        from datetime import timedelta
        ticket = Ticket.objects.create(
            company=self.company, title="Late", created_by=self.user,
            deadline=timezone.now() - timedelta(hours=1), status="in_progress",
        )
        self.assertTrue(ticket.is_overdue)
        ticket.status = "resolved"
        ticket.save(update_fields=["status", "updated_at"])
        self.assertFalse(ticket.is_overdue)

















class TicketProductAccessTest(TestCase):
    """A member restricted to certain products must not see or touch tickets
    belonging to products they have no access to (global tickets board)."""

    def setUp(self):
        self.client = Client()
        self.company = Company.objects.create(name="Acme", slug="acme")
        self.owner = User.objects.create_user("owner", "owner@test.com", "pass1234")
        self.dev = User.objects.create_user("dev", "dev@test.com", "pass1234")
        Membership.objects.create(user=self.owner, company=self.company, role="owner")
        Membership.objects.create(user=self.dev, company=self.company, role="developer")

        self.allowed = Product.objects.create(name="Allowed", slug="allowed", company=self.company)
        self.secret = Product.objects.create(name="Secret", slug="secret", company=self.company)
        ProductAccess.objects.create(user=self.dev, product=self.allowed, company=self.company)

        self.allowed_ticket = Ticket.objects.create(
            company=self.company, title="Allowed ticket", product=self.allowed,
        )
        self.secret_ticket = Ticket.objects.create(
            company=self.company, title="Secret ticket", product=self.secret,
        )
        self.orphan_ticket = Ticket.objects.create(
            company=self.company, title="No product ticket",
        )
        self.client.login(username="dev", password="pass1234")









class AssigneeDropdownLabellingTest(TicketViewTest):
    """The assignees picker hides the native select and stands up a div.

    `.ms-native` is `display:none`, so the `role="button"` trigger is
    the control assistive tech actually meets. As a bare interactive div it had
    no accessible name, no `aria-haspopup` and no expansion state, and its
    "remove" chip said the same thing for every assignee.
    """

    def trigger(self):
        body = self.client.get(reverse("tickets:ticket_create")).content.decode()
        start = body.index('class="ms-trigger"')
        start = body.rindex("<div", 0, start)
        return body[start : body.index(">", start) + 1]
















class TicketFormErrorToastTest(TicketProductAccessTest):
    pass



