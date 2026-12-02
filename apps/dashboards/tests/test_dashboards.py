from datetime import timedelta

from django.contrib.auth import get_user_model
from django.conf import settings
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Company, Membership
from apps.dashboards.models import ActivityLog
from apps.dashboards.service import (
    get_admin_dashboard_data,
    get_personal_dashboard_data,
    get_product_dashboard_data,
    get_user_dashboard_data,
    log_activity,
)
from apps.feedback.models import Survey, SurveyResponse
from apps.ingestion.models import ErrorGroup, ErrorOccurrence
from apps.products.models import Product, ProductAccess
from apps.tickets.models import Ticket

User = get_user_model()


class DashboardServiceTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@test.com", "pass1234")
        self.company = Company.objects.create(name="Acme", slug="acme")
        Membership.objects.create(user=self.user, company=self.company, role="owner")
        self.product = Product.objects.create(name="App", slug="app", company=self.company)

    def test_admin_dashboard_data(self):
        Ticket.objects.create(
            company=self.company, product=self.product,
            title="Bug", status="open",
        )
        ErrorGroup.objects.create(
            company=self.company, product=self.product,
            fingerprint="abc", title="Error", occurrence_count=5,
        )

        data = get_admin_dashboard_data(self.company)
        self.assertEqual(data["member_count"], 1)
        self.assertEqual(data["open_errors"], 1)
        self.assertEqual(data["open_tickets"], 1)
        self.assertIn("activity", data)

    def test_admin_dashboard_empty(self):
        data = get_admin_dashboard_data(self.company)
        self.assertEqual(data["member_count"], 1)
        self.assertEqual(data["open_errors"], 0)
        self.assertEqual(data["open_tickets"], 0)

    def test_product_dashboard_data(self):
        for i in range(5):
            ErrorGroup.objects.create(
                company=self.company, product=self.product,
                fingerprint=f"fp{i}", title=f"Error {i}",
                severity="critical" if i < 2 else "low",
            )
        Ticket.objects.create(
            company=self.company, product=self.product,
            title="Bug", status="open",
        )
        survey = Survey.objects.create(
            company=self.company, product=self.product,
            name="NPS", survey_type="nps", status="active",
        )
        for score in [8, 9, 10]:
            SurveyResponse.objects.create(
                survey=survey, company=self.company, score=score,
            )

        data = get_product_dashboard_data(self.company, self.product)
        self.assertEqual(data["total_errors"], 5)
        self.assertEqual(data["open_errors"], 5)
        self.assertEqual(data["total_tickets"], 1)
        self.assertEqual(data["total_responses"], 3)
        self.assertEqual(data["avg_score"], 9.0)
        self.assertEqual(len(data["errors_by_day"]), 30)
        self.assertEqual(len(data["ticket_burndown"]), 30)
        self.assertIsNotNone(data["uptime_percentage"])

    def test_log_activity(self):
        entry = log_activity(
            company=self.company,
            event_type="error_captured",
            title="New error captured",
            actor=self.user,
        )
        self.assertEqual(ActivityLog.objects.count(), 1)
        self.assertEqual(entry.company, self.company)
        self.assertEqual(entry.event_type, "error_captured")


class UserDashboardServiceTest(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("owner", "owner@test.com", "pass1234")
        self.dev = User.objects.create_user("dev", "dev@test.com", "pass1234")
        self.company = Company.objects.create(name="Acme", slug="acme")
        Membership.objects.create(user=self.owner, company=self.company, role="owner")
        Membership.objects.create(user=self.dev, company=self.company, role="developer")
        self.product_a = Product.objects.create(name="App A", slug="app-a", company=self.company)
        self.product_b = Product.objects.create(name="App B", slug="app-b", company=self.company)
        ProductAccess.objects.create(product=self.product_a, user=self.dev, company=self.company)

        self.error_a = ErrorGroup.objects.create(
            company=self.company, product=self.product_a,
            fingerprint="fp-a", title="Err A", severity="high",
        )
        self.error_b = ErrorGroup.objects.create(
            company=self.company, product=self.product_b,
            fingerprint="fp-b", title="Err B", severity="critical",
        )
        Ticket.objects.create(company=self.company, product=self.product_a, title="T A", status="open")
        Ticket.objects.create(company=self.company, product=self.product_b, title="T B", status="open")

    def test_developer_only_sees_allocated_product(self):
        data = get_user_dashboard_data(self.dev, self.company)
        self.assertFalse(data["is_privileged"])
        card_ids = {c["product"].id for c in data["product_cards"]}
        self.assertEqual(card_ids, {self.product_a.pk})
        self.assertEqual(data["open_errors"], 1)
        self.assertEqual(data["open_tickets"], 1)

    def test_owner_sees_company_wide(self):
        data = get_user_dashboard_data(self.owner, self.company)
        self.assertTrue(data["is_privileged"])
        card_ids = {c["product"].id for c in data["product_cards"]}
        self.assertEqual(card_ids, {self.product_a.pk, self.product_b.pk})
        self.assertEqual(data["open_errors"], 2)
        self.assertEqual(data["open_tickets"], 2)
        self.assertIn("member_count", data)
        self.assertIn("role_breakdown", data)

    def test_my_work_scoped_to_user(self):
        assigned = Ticket.objects.create(
            company=self.company, product=self.product_a,
            title="Mine", status="in_progress", assigned_to=self.dev,
        )
        assigned.assignees.set([self.dev])
        Ticket.objects.create(
            company=self.company, product=self.product_b,
            title="Not mine", status="open", assigned_to=self.owner,
        )
        data = get_user_dashboard_data(self.dev, self.company)
        self.assertEqual([t.pk for t in data["my_work"]], [assigned.pk])
        self.assertEqual(data["my_work_count"], 1)

    def test_attention_scoped_to_allocated_product(self):
        Ticket.objects.create(
            company=self.company, product=self.product_b,
            title="Stale in B", status="open",
            updated_at=timezone.now() - timedelta(days=10),
        )
        data = get_user_dashboard_data(self.dev, self.company)
        self.assertEqual(len(data["attention"]["stale_tickets"]), 0)
        error_ids = [e.pk for e in data["attention"]["critical_errors"]]
        self.assertIn(self.error_a.pk, error_ids)
        self.assertNotIn(self.error_b.pk, error_ids)

    def test_no_products_for_user_without_access(self):
        other = User.objects.create_user("newbie", "newbie@test.com", "pass1234")
        Membership.objects.create(user=other, company=self.company, role="viewer")
        data = get_user_dashboard_data(other, self.company)
        self.assertEqual(data["product_cards"], [])
        self.assertEqual(data["open_errors"], 0)
        self.assertEqual(data["open_tickets"], 0)















class PersonalDashboardTest(TestCase):
    """The home page is personal-first: an employee's own month, not the
    company's error count. Role only decides whether the company-wide cards
    are added, never whether the personal ones are shown."""

    def setUp(self):
        self.client = Client()
        self.company = Company.objects.create(name="Acme", slug="acme")
        self.other = Company.objects.create(name="Other", slug="other")
        self.product = Product.objects.create(name="App", slug="app", company=self.company)
        self.dev = User.objects.create_user("dev", "dev@test.com", "pass1234")
        Membership.objects.create(user=self.dev, company=self.company, role="developer")
        self.admin = User.objects.create_user("boss", "boss@test.com", "pass1234")
        Membership.objects.create(user=self.admin, company=self.company, role="owner")
        self.client.login(username="dev", password="pass1234")

    def get(self, path="/dashboards/"):
        # The real page. `/dashboard/` is only a redirect to this (see
        # test_both_dashboard_paths_work).
        return self.client.get(path)


    def test_login_redirect_url_is_a_url_name(self):
        self.assertEqual(settings.LOGIN_REDIRECT_URL, "dashboards:index")







    def test_home_has_no_pay_widget_and_never_shows_a_salary(self):
        from datetime import date
        from decimal import Decimal
        from apps.payroll.models import PayrollProfile

        PayrollProfile.objects.create(company=self.company, user=self.dev, effective_from=date(2026, 1, 1), monthly_salary=Decimal("42000.00"), is_on_payroll=True)
        body = self.get().content.decode()
        self.assertNotIn("42,000.00", body)
        self.assertNotIn("Net pay", body)

    def test_my_tickets_respect_product_access(self):
        """A ticket in a product the developer cannot see must not surface,
        even when they are assigned to it."""
        ProductAccess.objects.create(
            product=self.product, user=self.dev, company=self.company
        )
        hidden = Product.objects.create(name="Hidden", slug="hidden", company=self.company)
        mine = Ticket.objects.create(
            company=self.company, product=self.product, title="Mine",
            status="open", created_by=self.dev,
        )
        mine.assignees.add(self.dev)
        secret = Ticket.objects.create(
            company=self.company, product=hidden, title="Secret",
            status="open", created_by=self.dev,
        )
        secret.assignees.add(self.dev)

        data = get_personal_dashboard_data(self.dev, self.company)
        titles = [t.title for t in data["my_tickets"]]
        self.assertIn("Mine", titles)
        self.assertNotIn("Secret", titles)
        self.assertEqual(data["my_ticket_count"], 1)

    def test_tickets_do_not_leak_across_companies(self):
        elsewhere = Ticket.objects.create(
            company=self.other, product=None, title="Theirs",
            status="open", created_by=self.admin,
        )
        elsewhere.assignees.add(self.dev)

        data = get_personal_dashboard_data(self.dev, self.company)
        self.assertEqual([t.title for t in data["my_tickets"]], [])
        self.assertEqual(data["my_ticket_count"], 0)

    def test_dsr_hours_cover_only_this_week_and_only_mine(self):
        from datetime import timedelta
        from decimal import Decimal
        from apps.dsr.models import DSREntry

        today = timezone.localdate()
        DSREntry.objects.create(
            company=self.company, user=self.dev, date=today,
            task_name="Mine today", hours_spent=Decimal("2.5"),
        )
        mate = User.objects.create_user("mate", "mate@test.com", "pass1234")
        Membership.objects.create(user=mate, company=self.company, role="developer")
        DSREntry.objects.create(
            company=self.company, user=mate, date=today,
            task_name="Theirs", hours_spent=Decimal("8.00"),
        )
        # Old entry, same person, outside this week.
        DSREntry.objects.create(
            company=self.company, user=self.dev, date=today - timedelta(days=14),
            task_name="Last sprint", hours_spent=Decimal("7.00"),
        )

        data = get_personal_dashboard_data(self.dev, self.company)
        self.assertEqual(data["dsr"]["dsr_hours"], Decimal("2.5"))
        self.assertEqual(data["dsr"]["dsr_entries"], 1)
        self.assertNotIn(
            "Theirs", [e.task_name for e in data["dsr"]["dsr_recent"]]
        )









class GreetingActsTest(TestCase):
    """The Home greeting lines."""

    def test_every_period_has_distinct_lines(self):
        from apps.dashboards import greetings

        data = greetings.as_json_data()["lines"]
        self.assertEqual(set(data), {"morning", "afternoon", "evening", "night"})
        texts = [t for lines in data.values() for t in lines]
        for period, lines in data.items():
            self.assertEqual(len(lines), 9, period)
            self.assertTrue(all(isinstance(t, str) and t for t in lines), period)
        self.assertEqual(len(set(texts)), len(texts))

