from decimal import Decimal

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Company, Membership, User
from apps.leads.models import Lead, LeadWebhook

GOOD = {"full_name": "Test", "email": "t@example.com", "company": "Acme", "need": "CRM", "details": "hello"}


class LeadWebhookTest(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Acme")
        self.hook = LeadWebhook.objects.create(company=self.company)
        self.url = reverse("lead_webhook", args=[self.hook.token])

    def test_json_post_creates_lead(self):
        r = self.client.post(self.url, GOOD, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Lead.objects.get().company, self.company)
        self.assertTrue(Lead.objects.get().is_submission)

    def test_phone_is_stored_as_typed(self):
        r = self.client.post(self.url, {**GOOD, "phone": "+91 98765 43210"}, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Lead.objects.get().phone, "+91 98765 43210")

    def test_phone_is_optional_and_may_be_empty(self):
        self.assertEqual(self.client.post(self.url, {**GOOD, "phone": ""}, content_type="application/json").status_code, 201)
        self.assertEqual(self.client.post(self.url, GOOD, content_type="application/json").status_code, 201)
        self.assertEqual(set(Lead.objects.values_list("phone", flat=True)), {""})

    def test_form_post_creates_lead(self):
        self.assertEqual(self.client.post(self.url, GOOD).status_code, 201)

    def test_missing_required_fields_rejected(self):
        r = self.client.post(self.url, {"full_name": "x"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Lead.objects.count(), 0)

    def test_bad_token_404(self):
        self.assertEqual(self.client.post(reverse("lead_webhook", args=["nope"]), GOOD).status_code, 404)


































