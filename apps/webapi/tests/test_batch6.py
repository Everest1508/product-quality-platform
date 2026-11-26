from django.conf import settings
from django.core.management import call_command
from django.test import Client
from django.urls import reverse

from apps.automation.models import AutoTicketLog, AutoTicketRule
from apps.costing.models import Estimate
from apps.feedback.models import Survey, SurveyResponse
from apps.ingestion.models import ErrorGroup
from apps.leads.models import Lead, LeadWebhook
from apps.products.models import Product
from apps.webapi.tests.test_session import BASE
from apps.webapi.tests.test_batch5 import Batch5Case

LEADS, SURVEYS, RULES, COSTING = BASE + "leads/", BASE + "feedback/", BASE + "automation/rules/", BASE + "costing/"


class Batch6Case(Batch5Case):
    def get(self, url):  # unlike batch 5, the tests here read the status themselves
        return self.c.get(url)

    def write(self, url, data=None):
        return self.post(url, data)

    def html_as(self, user):
        super().html_as(user)
        return self.client

    def survey(self, product, name="Pulse", **kw):
        return Survey.objects.create(company=self.acme, product=product, name=name, **kw)

    def rule(self, product, name="Spike", **kw):
        return AutoTicketRule.objects.create(company=self.acme, product=product, name=name, **kw)

    def lead(self, **kw):
        return Lead.objects.create(company=self.acme, **{"full_name": "Cara Client", "details": "An app", **kw})

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content[:300])
        return response.json() if response.content else None


class GateTest6(Batch6Case):
    def test_signed_out_and_csrf(self):
        self.c.logout()
        for url in (LEADS, LEADS + "website/", SURVEYS, SURVEYS + "cs-hub/", RULES, COSTING):
            self.assertEqual(self.c.get(url).status_code, 401, url)
        self.as_user(self.ann)
        for url in (LEADS, SURVEYS, RULES, COSTING, COSTING + "calc/", LEADS + "rotate/"):
            self.assertEqual(self.c.post(url, {}, content_type="application/json").status_code, 403, url)

    def test_leads_and_costing_are_for_owners_and_admins(self):
        for user in (self.dev, self.viewer, self.support):
            self.as_user(user)
            for url in (LEADS, LEADS + "website/", LEADS + "999/", COSTING, COSTING + "999/"):
                self.assertEqual(self.get(url).status_code, 403, url)
            for url in (LEADS, LEADS + "rotate/", COSTING, COSTING + "calc/"):
                self.assertEqual(self.write(url, {}).status_code, 403, url)


class ScopeTest(Batch6Case):
    """dev opens only Aurora, support nothing. Neither may see or touch Zephyr's surveys and rules."""

    def setUp(self):
        super().setUp()
        self.hidden = self.survey(self.zep, "Zephyr hidden survey")
        self.mine = self.survey(self.aum, "Aurora survey")
        self.hidden_rule = self.rule(self.zep, "Zephyr hidden rule")
        self.my_rule = self.rule(self.aum, "Aurora rule")
        self.wide = self.rule(None, "Company wide hidden")
        AutoTicketLog.objects.create(company=self.acme, rule=self.hidden_rule, action_taken="create_ticket")

    def test_api_lists_and_objects(self):
        self.as_user(self.dev)
        self.assertEqual([s["id"] for s in self.ok(self.get(SURVEYS))["results"]], [self.mine.pk])
        rules = self.ok(self.get(RULES))
        self.assertEqual([r["id"] for r in rules["results"]], [self.my_rule.pk])
        self.assertEqual(rules["recent_logs"], [])
        for url in (f"{SURVEYS}{self.hidden.pk}/", f"{RULES}{self.hidden_rule.pk}/", f"{RULES}{self.wide.pk}/"):
            self.assertEqual(self.get(url).status_code, 404, url)
            self.assertEqual(self.delete(url).status_code, 404, url)
        self.assertEqual(self.write(f"{SURVEYS}{self.hidden.pk}/status/", {"status": "active"}).status_code, 404)
        self.assertEqual(self.write(f"{RULES}{self.wide.pk}/toggle/", {"is_active": False}).status_code, 404)
        self.assertEqual(self.patch(f"{RULES}{self.hidden_rule.pk}/", {"name": "x"}).status_code, 404)
        self.assertEqual((Survey.objects.count(), AutoTicketRule.objects.count()), (2, 3))

    def test_api_create_cannot_target_a_hidden_or_foreign_product(self):
        self.as_user(self.dev)
        foreign = Product.objects.get(name="Foreign")
        for product in (self.zep.pk, foreign.pk, 10**22):
            body = self.ok(self.write(SURVEYS, {"name": "N", "survey_type": "nps", "product": product}), 400)
            self.assertIn("product", body["fields"])
            self.assertEqual(self.write(RULES, {"name": "N", "product": product}).status_code, 400)
        self.assertIn("product", self.ok(self.write(RULES, {"name": "All products"}), 400)["fields"])
        self.assertEqual(self.patch(f"{RULES}{self.my_rule.pk}/", {"product": None}).status_code, 400)
        self.as_user(self.admin)
        self.assertIsNone(self.ok(self.write(RULES, {"name": "All products"}), 201)["product"])
        self.assertEqual(len(self.ok(self.get(RULES))["results"]), 4)

    def test_website_pages(self):
        page = self.html_as(self.support)
        for name in ("feedback:survey_list", "automation:rule_list", "feedback:survey_create", "automation:rule_create"):
            response = page.get(reverse(name))
            self.assertEqual(response.status_code, 200, name)
            for secret in ("Zephyr", "Company wide hidden"):
                self.assertNotContains(response, secret)
        for name, obj in (("feedback:survey_detail", self.hidden), ("automation:rule_edit", self.hidden_rule),
                          ("automation:rule_edit", self.wide)):
            self.assertEqual(page.get(reverse(name, args=[obj.pk])).status_code, 404, name)
        for name, obj in (("feedback:survey_delete", self.hidden), ("feedback:survey_toggle", self.hidden),
                          ("automation:rule_delete", self.hidden_rule), ("automation:rule_toggle", self.wide)):
            self.assertEqual(page.post(reverse(name, args=[obj.pk])).status_code, 404, name)
        page.post(reverse("automation:rule_create"), {"name": "sneaky", "trigger_type": "new_error", "action": "create_ticket",
                                                      "threshold_count": 1, "window_minutes": 5})
        self.assertFalse(AutoTicketRule.objects.filter(name="sneaky").exists())
        self.assertEqual(Survey.objects.get(pk=self.hidden.pk).status, "draft")

    def test_product_pages_still_create(self):
        page = self.html_as(self.dev)
        page.post(reverse("products:product_rule_create", args=[self.aum.pk]),
                  {"name": "From product", "product": self.aum.pk, "trigger_type": "new_error", "action": "create_ticket",
                   "threshold_count": 1, "window_minutes": 5})
        self.assertTrue(AutoTicketRule.objects.filter(name="From product", product=self.aum).exists())


class SurveyTest(Batch6Case):
    def test_create_status_detail_delete(self):
        self.as_user(self.dev)
        made = self.ok(self.write(SURVEYS, {"name": "CSAT", "survey_type": "csat", "product": self.aum.pk}), 201)
        self.assertEqual((made["status"], made["public_url"]), ("draft", None))
        url = f"{SURVEYS}{made['id']}/"
        live = self.ok(self.write(url + "status/", {"status": "active"}))
        self.assertTrue(live["public_url"].endswith(reverse("feedback:public_survey", args=[made["id"]])))
        self.assertEqual(self.write(url + "status/", {"status": "paused"}).status_code, 400)
        survey = Survey.objects.get(pk=made["id"])
        SurveyResponse.objects.create(company=self.acme, survey=survey, score=4, comment="Nice")
        data = self.ok(self.get(url))
        self.assertEqual((data["survey"]["response_count"], data["average"], data["nps"]), (1, 4.0, None))
        self.assertEqual([d for d in data["distribution"] if d["count"]], [{"score": 4, "count": 1}])
        self.assertEqual(data["responses"][0]["comment"], "Nice")
        hub = self.ok(self.get(SURVEYS + "cs-hub/"))
        self.assertEqual(([p["product"]["name"] for p in hub["products"]], hub["total_responses"]), (["Aurora"], 1))
        self.assertEqual(self.delete(url).status_code, 204)
        self.assertTrue(self.events("survey_created") and self.events("survey_toggled") and self.events("survey_deleted"))

    def test_sorting_by_responses_works_everywhere(self):
        quiet, busy = self.survey(self.aum, "Quiet"), self.survey(self.aum, "Busy")
        SurveyResponse.objects.create(company=self.acme, survey=busy, score=9)
        self.as_user(self.ann)
        self.assertEqual([s["id"] for s in self.ok(self.get(SURVEYS + "?sort=-responses"))["results"]], [busy.pk, quiet.pk])
        page = self.html_as(self.ann)
        for url in ("/feedback/?sort=responses", f"/products/{self.aum.pk}/surveys/?sort=-responses"):
            self.assertEqual(page.get(url).status_code, 200, url)

    def test_public_page_only_takes_scores_on_the_surveys_scale(self):
        survey = self.survey(self.aum, survey_type="csat", status="active")
        url = reverse("feedback:public_survey", args=[survey.pk])
        for bad in (0, 6, 10):
            self.assertEqual(Client().post(url, {"score": bad}).status_code, 200)
        self.assertFalse(survey.responses.exists())
        Client().post(url, {"score": 5})
        self.assertEqual(list(survey.responses.values_list("score", flat=True)), [5])


class RuleTest(Batch6Case):
    def test_create_edit_toggle_delete(self):
        self.as_user(self.dev)
        made = self.ok(self.write(RULES, {"name": "Spikes", "product": self.aum.pk}), 201)
        self.assertEqual((made["threshold_count"], made["window_minutes"], made["action"], made["is_active"]),
                         (10, 60, "create_ticket", True))
        url = f"{RULES}{made['id']}/"
        edited = self.ok(self.patch(url, {"threshold_count": 3, "assign_to": self.dev.pk}))
        self.assertEqual((edited["threshold_count"], edited["name"], edited["assign_to"]["id"]), (3, "Spikes", self.dev.pk))
        self.assertFalse(self.ok(self.write(url + "toggle/", {"is_active": False}))["is_active"])
        self.ok(self.write(url + "toggle/", {"is_active": False}))
        self.assertEqual(self.events("rule_toggled"), 1)
        self.assertIn("assign_to", self.ok(self.patch(url, {"assign_to": self.stranger.pk}), 400)["fields"])
        self.assertEqual(self.delete(url).status_code, 204)

    def test_a_huge_time_window_is_refused_and_an_old_one_does_not_stop_the_engine(self):
        self.as_user(self.admin)
        for bad in (0, 525601, 10**15):
            self.assertIn("window_minutes", self.ok(self.write(RULES, {"name": "B", "window_minutes": bad}), 400)["fields"])
        self.rule(None, "old bad row", window_minutes=10**15, threshold_count=1)
        ErrorGroup.objects.create(company=self.acme, product=self.aum, title="Boom", fingerprint="f1", occurrence_count=5)
        call_command("evaluate_rules", verbosity=0, stdout=open("/dev/null", "w"))
        self.assertTrue(AutoTicketLog.objects.exists())


class LeadTest(Batch6Case):
    def test_board_create_move_convert(self):
        self.as_user(self.admin)
        made = self.ok(self.write(LEADS, {"full_name": "Cara", "company_name": "CaraCo", "details": "A portal"}), 201)
        url = f"{LEADS}{made['id']}/"
        self.assertIn("details", self.ok(self.write(LEADS, {"full_name": "No info"}), 400)["fields"])
        self.assertIn("reason", self.ok(self.write(url + "status/", {"status": "won"}), 400)["fields"])
        self.assertIn("amount", self.ok(self.write(url + "status/", {"status": "won", "reason": "Signed"}), 400)["fields"])
        self.assertEqual(self.write(url + "convert/", {}).status_code, 409)
        won = self.ok(self.write(url + "status/", {"status": "won", "reason": "Signed", "amount": "₹1,25,000"}))
        self.assertEqual((won["status"], won["won_amount"]), ("won", "125000.00"))
        board = self.ok(self.get(LEADS))
        column = {c["value"]: c for c in board["columns"]}["won"]
        self.assertEqual((column["count"], column["total"], len(board["leads"])), (1, "125000.00", 1))
        self.assertTrue(self.ok(self.write(url + "convert/", {}))["product"])
        self.assertEqual(self.write(url + "convert/", {}).status_code, 409)
        self.assertEqual(self.write(url + "status/", {"status": "lost", "reason": "x"}).status_code, 409)
        self.assertEqual(self.write(url + "log/", {"kind": "status", "title": "Call"}).status_code, 200)
        detail = self.ok(self.get(url))
        self.assertEqual(detail["logs"][0]["kind"], "note")  # a made-up kind never counts as a move
        self.assertEqual(self.write(url + "log/", {"title": " ", "text": ""}).status_code, 400)

    def test_website_submissions(self):
        sub = self.lead(is_submission=True, email="c@x.com")
        self.as_user(self.ann)
        data = self.ok(self.get(LEADS + "website/"))
        token = LeadWebhook.objects.get(company=self.acme).token
        self.assertIn(token, data["webhook_url"])
        self.assertEqual([r["id"] for r in data["results"]], [sub.pk])
        self.assertEqual(self.ok(self.get(LEADS))["leads"], [])
        url = f"{LEADS}{sub.pk}/"
        for action, body in (("log/", {"title": "x"}), ("status/", {"status": "lost", "reason": "x"}), ("convert/", {})):
            self.assertEqual(self.write(url + action, body).status_code, 409, action)
        self.assertFalse(self.ok(self.write(url + "promote/", {}))["is_submission"])
        self.assertEqual(self.write(url + "promote/", {}).status_code, 409)
        self.assertNotIn(token, self.ok(self.write(LEADS + "rotate/", {}))["webhook_url"])
        self.assertEqual(self.delete(url).status_code, 204)
        self.assertTrue(self.events("lead_created") and self.events("lead_deleted"))

    def test_other_company_leads_do_not_exist(self):
        foreign = Lead.objects.create(company=self.other, full_name="F", details="d")
        self.as_user(self.ann)
        for pk in (foreign.pk, 10**22):
            self.assertEqual(self.get(f"{LEADS}{pk}/").status_code, 404)
            self.assertEqual(self.write(f"{LEADS}{pk}/status/", {"status": "lost", "reason": "r"}).status_code, 404)
            self.assertEqual(self.delete(f"{LEADS}{pk}/").status_code, 404)


SHEET = {"name": "Portal", "dedicated_days": 45, "rent_monthly": "8000", "ai_per_person_month": "2000",
         "people": [{"name": "M1", "role": "Dev", "salary": "20000", "time": "80", "unit": "hours"}],
         "others": [{"name": "Misc", "amount": "3000"}]}


class CostingTest(Batch6Case):
    def test_calc_create_edit_duplicate_quote_delete(self):
        self.as_user(self.admin)
        calc = self.ok(self.write(COSTING + "calc/", SHEET))
        self.assertFalse(Estimate.objects.exists())
        made = self.ok(self.write(COSTING, SHEET), 201)
        self.assertEqual(made["result"]["total"], calc["total"])
        url = f"{COSTING}{made['id']}/"
        edited = self.ok(self.patch(url, {"actual_price": "90000"}))
        self.assertEqual((edited["inputs"]["name"], edited["inputs"]["rent_monthly"], edited["result"]["actual"]),
                         ("Portal", "8000", "90000.00"))
        self.assertEqual(len(edited["inputs"]["people"]), 1)
        quote = self.ok(self.get(url + "quote/"))
        self.assertEqual(set(quote), {"name", "client_name", "quote_date", "lines", "price"})
        self.assertEqual(set(quote["lines"][0]), {"label", "qty", "amount"})
        self.assertNotIn("20000", str(quote["lines"]))
        copy = self.ok(self.write(url + "duplicate/", {}), 201)
        self.assertEqual(copy["inputs"]["name"], "Portal (copy)")
        self.assertEqual(len(self.ok(self.get(COSTING))["results"]), 2)
        self.assertEqual(self.delete(url).status_code, 204)

    def test_bad_input_is_a_field_error(self):
        self.as_user(self.ann)
        self.assertIn("name", self.ok(self.write(COSTING, {"name": "  "}), 400)["fields"])
        for field in ("dedicated_days", "client_days"):
            for bad in (-1, "abc", 10**30):
                body = self.ok(self.write(COSTING, {**SHEET, field: bad}), 400)
                self.assertIn(field, body["fields"])
        self.assertEqual(self.write(COSTING, {**SHEET, "people": "lots"}).status_code, 400)

    def test_huge_numbers_cannot_break_anything(self):
        self.as_user(self.ann)
        for extra in ({"rent_monthly": "1e999999"}, {"actual_price": "9" * 20}, {"pitch_price": "0.0000000001"},
                      {"margin_percent": "99999999999", "margin_mode": "markup"},
                      {"people": [{"name": "a", "salary": "1e999999", "time": "1e999999", "unit": "days"}]}):
            self.ok(self.write(COSTING + "calc/", {**SHEET, **extra}))
            made = self.ok(self.write(COSTING, {**SHEET, **extra}), 201)
            self.ok(self.get(f"{COSTING}{made['id']}/quote/"))
        self.ok(self.get(COSTING))

    def test_website_form(self):
        page = self.html_as(self.ann)
        base = {"name": "E", "dedicated_days": "45", "client_days": "60", "margin_percent": "50"}
        for extra in ({"dedicated_days": "abc"}, {"client_days": ""}, {"dedicated_days": "-1"}, {"dedicated_days": "9" * 30}):
            self.assertEqual(page.post("/costing/new/", {**base, **extra}).status_code, 200, extra)
        self.assertFalse(Estimate.objects.exists())
        # a row saved before this fix must not stop the list from opening
        Estimate.objects.create(company=self.acme, name="old", rent_monthly="1e999999", pitch_price="0.0000000001")
        for url in ("/costing/", f"/costing/{Estimate.objects.get().pk}/", f"/costing/{Estimate.objects.get().pk}/quote/"):
            self.assertEqual(page.get(url).status_code, 200, url)
        self.assertEqual(page.post("/costing/calc/", {**base, "rent_monthly": "9" * 40}).status_code, 200)
