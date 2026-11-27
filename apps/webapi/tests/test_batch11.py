"""API help page, product filters, the Home quote, and the permissions the app is told about."""
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import Membership
from apps.attendance.models import AttendanceCorrection
from apps.automation.models import AutoTicketRule
from apps.dashboards import quotes
from apps.dsr.models import DSREntry
from apps.feedback.models import Survey
from apps.notifications.models import ReadMark
from apps.webapi.tests.test_batch5 import Batch5Case
from apps.webapi.tests.test_session import BASE

DENIED = (403, 404)


class DocsTest(Batch5Case):
    def test_same_people_as_the_website_and_no_keys(self):
        url = f"{BASE}products/{self.aum.pk}/api-docs/"
        self.assertError(self.c.get(url), 401, "not_authenticated")
        for user, ok in ((self.ann, True), (self.dev, True), (self.viewer, False), (self.support, False),
                         (self.stranger, False)):
            self.as_user(user)
            r = self.c.get(url)
            self.assertEqual(r.status_code == 200, ok, (user.username, r.status_code))
        self.as_user(self.dev)
        self.aum.api_keys.create(name="Prod server", key_hash="x" * 64, prefix="pq_secretpre")
        r = self.c.get(url)
        body = r.json()
        self.assertGreaterEqual(len(body["endpoints"]), 3)
        self.assertTrue(body["endpoints"][0]["fields"] is not None and body["endpoints"][0]["snippets"])
        self.assertTrue(body["error_codes"] and body["sdk_guide"] and body["sdk_check"])
        self.assertTrue(body["base_url"].endswith("/"))
        self.assertTrue(body["can_manage_keys"])
        self.assertNotIn(b"pq_secretpre", r.content)


class ProductFilterTest(Batch5Case):
    def setUp(self):
        super().setUp()
        for product in (self.aum, self.zep):
            Survey.objects.create(company=self.acme, product=product, name=f"Survey {product.key}", survey_type="nps",
                                  created_by=self.ann)
        for product in (self.aum, self.zep, None):
            AutoTicketRule.objects.create(company=self.acme, product=product,
                                          name=f"Rule {product.key if product else 'all'}", trigger_type="error_count",
                                          threshold_count=5, window_minutes=60)

    def names(self, url):
        return sorted(row["name"] for row in self.get(url)["results"])

    def test_filter_by_product_never_widens_access(self):
        for base, word in ((BASE + "feedback/", "Survey"), (BASE + "automation/rules/", "Rule")):
            self.as_user(self.ann)
            self.assertEqual(self.names(f"{base}?product={self.aum.pk}"), [f"{word} AUM"])
            self.as_user(self.dev)
            self.assertEqual(self.names(f"{base}?product={self.aum.pk}"), [f"{word} AUM"])
            for junk in (self.zep.pk, self.foreign.product_id, "abc", "9" * 40, "-1"):
                self.assertEqual(self.names(f"{base}?product={junk}"), [], (base, junk))


class QuoteTest(Batch5Case):
    def test_daily_quote_greetings_and_another(self):
        self.as_user(self.dev)
        first = self.get(BASE + "home/")
        self.assertIn(first["quote"], quotes.QUOTES)
        self.assertEqual(self.get(BASE + "home/")["quote"], first["quote"])
        self.assertTrue(first["greetings"]["morning"] and first["greetings"]["afternoon"])
        another = self.get(BASE + "home/quote/?" + "current=" + first["quote"].replace("&", "%26"))["quote"]
        self.assertNotEqual(another, first["quote"])
        self.assertIn(another, quotes.QUOTES)
        self.c.logout()
        self.assertError(self.c.get(BASE + "home/quote/"), 401, "not_authenticated")


class PermissionTest(Batch5Case):
    def people(self):
        return (self.ann, self.admin, self.dev, self.viewer, self.support)

    def allowed(self, method, url):
        """Whether the server lets this person in. Nothing is kept."""
        website = url.startswith("/") and not url.startswith(BASE)
        extra = {} if website or method == "get" else {"format": "json", "HTTP_X_CSRFTOKEN": self.token()}
        with transaction.atomic():
            call = getattr(self.client if website else self.c, method)
            r = call(url) if method == "get" else call(url, {}, **extra)
            transaction.set_rollback(True)
        self.assertLess(r.status_code, 500, url)
        self.assertNotEqual(r.status_code, 401, url)
        return r.status_code not in DENIED

    def test_website_and_api_let_in_the_same_people(self):
        p, a = f"/products/{self.aum.pk}/", f"{BASE}products/{self.aum.pk}/"
        pairs = [
            ("get", "/products/create/", "post", BASE + "products/"),
            ("get", "/products/key-suggestion/", "get", BASE + "products/key-suggestion/"),
            ("get", p, "get", a),
            ("get", p + "edit/", "get", a + "settings/"),
            ("post", p + "delete/", "delete", a),
            ("post", p + "hosting/", "get", a + "hosting/"),
            ("post", p + "access/add/", "get", a + "access/"),
            ("post", p + "versions/add/", "post", a + "versions/"),
            ("post", p + "milestones/add/", "post", a + "milestones/"),
            ("post", p + "api-keys/create/", "post", a + "api-keys/"),
            ("get", p + "api/", "get", a + "api-docs/"),
            ("get", p + "lifecycle/", "get", a + "lifecycle/"),
            ("post", "/products/projects/add/", "post", BASE + "projects/"),
            ("get", f"/dashboards/product/{self.aum.pk}/", "get", f"{BASE}dashboards/product/{self.aum.pk}/"),
            ("get", "/team/", "get", BASE + "team/"),
            ("post", "/team/invite/", "post", BASE + "team/"),
            ("get", "/dashboards/audit/", "get", BASE + "audit/"),
            ("get", "/reports/", "get", BASE + "reports/"),
            ("get", "/leads/", "get", BASE + "leads/"),
            ("post", "/leads/rotate/", "post", BASE + "leads/rotate/"),
            ("get", "/expenses/", "get", BASE + "expenses/"),
            ("get", "/costing/", "get", BASE + "costing/"),
            ("get", "/payroll/", "get", BASE + "payroll/runs/"),
            ("get", "/payroll/holidays/", "get", BASE + "payroll/holidays/"),
            ("get", "/payroll/profiles/", "get", BASE + "payroll/profiles/"),
            ("get", "/attendance/team/", "get", BASE + "attendance/team/"),
            ("get", "/attendance/timesheet/", "get", BASE + "attendance/timesheet/"),
            ("post", "/attendance/weekly-off/", "put", BASE + "attendance/weekly-off/"),
            ("get", "/leave/policies/", "get", BASE + "leave/policies/"),
            ("get", "/leave/approvals/", "get", BASE + "leave/approvals/"),
            ("get", "/servers/", "get", BASE + "servers/"),
            ("get", "/app-users/", "get", BASE + "app-users/"),
            ("get", "/settings/email/", "get", BASE + "settings/email/"),
            ("get", "/automation/create/", "post", BASE + "automation/rules/"),
            ("get", "/feedback/create/", "post", BASE + "feedback/"),
        ]
        different = []
        for user in self.people():
            self.as_user(user)
            self.html_as(user)
            for web_method, web, api_method, api in pairs:
                website, new = self.allowed(web_method, web), self.allowed(api_method, api)
                if website != new:
                    different.append((user.username, web, f"website {website}", f"api {new}"))
        self.assertEqual(different, [])

    def test_neither_saves_project_changes_from_outside_the_pod(self):
        """The website answers these with a message, not a 403, so compare what is saved."""
        self.as_user(self.dev)
        self.html_as(self.dev)
        before = (self.aum.log_entries.count(), self.aum.crunch_items.count(), self.aum.stage)
        web = f"/products/{self.aum.pk}/"
        for path, data in (("stage/", {"to": "design", "reason": "x"}), ("log/add/", {"kind": "update", "body": "x"}),
                           ("crunch/add/", {"feature": "x", "due": "2027-01-01"})):
            self.client.post(web + path, data)
            self.assertEqual(self.post(f"{BASE}products/{self.aum.pk}/{path.replace('/add', '')}", data).status_code, 403)
        self.aum.refresh_from_db()
        self.assertEqual((self.aum.log_entries.count(), self.aum.crunch_items.count(), self.aum.stage), before)

    def test_session_permissions_match_what_the_server_allows(self):
        checks = {
            "manage_products": ("post", BASE + "products/"),
            "manage_team": ("post", BASE + "team/"),
            "delete_errors": None,
            "view_audit_log": ("get", BASE + "audit/"),
            "view_reports": ("get", BASE + "reports/"),
            "manage_leads": ("get", BASE + "leads/"),
            "manage_expenses": ("get", BASE + "expenses/"),
            "manage_costing": ("get", BASE + "costing/"),
            "manage_payroll": ("get", BASE + "payroll/runs/"),
            "manage_attendance": ("get", BASE + "attendance/team/"),
            "manage_leave_policies": ("get", BASE + "leave/policies/"),
            "approve_leave": ("get", BASE + "leave/approvals/"),
            "manage_servers": ("get", BASE + "servers/"),
            "manage_api_keys": ("post", f"{BASE}products/{self.aum.pk}/api-keys/"),
            "see_all_dsr": ("get", f"{BASE}dsr/?user_id={self.ann.pk}"),
        }
        Membership.objects.filter(user=self.support, company=self.acme).update(is_leave_approver=True)
        self.aum.access_records.create(company=self.acme, user=self.viewer)  # so only the role decides for keys
        self.aum.access_records.create(company=self.acme, user=self.support)
        for user in self.people():
            self.as_user(user)
            told = self.get(BASE + "session/")["permissions"]
            self.assertEqual(set(told), set(checks), user.username)
            for name, call in checks.items():
                if call:
                    self.assertEqual(told[name], self.allowed(*call), (user.username, name))
            self.assertEqual(told["delete_errors"], user in (self.ann, self.admin))
        self.as_user(self.support)
        self.assertTrue(self.get(BASE + "session/")["permissions"]["approve_leave"])

    def test_product_detail_says_what_you_may_do(self):
        url = f"{BASE}products/{self.aum.pk}/"
        for user, expected in ((self.ann, (True, True, True)), (self.dev, (False, True, False))):
            self.as_user(user)
            got = self.get(url)["permissions"]
            self.assertEqual((got["can_manage"], got["can_manage_keys"], got["can_work"]), expected, user.username)
        self.aum.lead = self.dev
        self.aum.save(update_fields=["lead"])
        self.as_user(self.dev)
        self.assertTrue(self.get(url)["permissions"]["can_work"])


class ShellDataTest(Batch5Case):
    """What the website draws around every page."""

    def test_badges_match_the_sidebar_for_every_role(self):
        AttendanceCorrection.objects.create(company=self.acme, user=self.support, date=timezone.localdate(), reason="x")
        for user in (self.ann, self.dev, self.viewer, self.support):
            self.as_user(user)
            self.html_as(user)
            page = self.client.get("/tickets/list/").context
            got = self.get(BASE + "badges/")
            for ours, theirs in (("open_tickets", "nav_open_tickets"), ("open_errors", "nav_open_errors"),
                                 ("unread_notifications", "nav_unread_notifications"),
                                 ("pending_corrections", "nav_pending_corrections"), ("new_leads", "nav_new_leads")):
                self.assertEqual(got[ours], page.get(theirs, 0), (user.username, ours))
        self.as_user(self.support)
        self.assertEqual(self.get(BASE + "badges/")["pending_corrections"], 0)

    def test_unread_flag_and_mark_selected_only_what_you_can_open(self):
        self.as_user(self.dev)
        rows = {r["id"]: r["is_unread"] for r in self.get(BASE + "tickets/")["results"]}
        self.assertTrue(rows[self.login_page.pk])
        before = self.get(BASE + "badges/")["open_tickets"]
        ids = [self.login_page.pk, self.secret.pk, self.foreign.pk, -1, 10 ** 30]
        r = self.write(BASE + "notifications/mark-read/", {"kind": "ticket", "ids": ids})
        self.assertEqual((r["marked"], r["badges"]["open_tickets"]), (1, before - 1))
        rows = {r["id"]: r["is_unread"] for r in self.get(BASE + "tickets/")["results"]}
        self.assertFalse(rows[self.login_page.pk])
        self.assertEqual(ReadMark.objects.count(), 1)
        for bad in ({"kind": "lead", "ids": [1]}, {"kind": "ticket", "ids": "1"}, {"kind": "ticket", "ids": list(range(501))}):
            self.assertEqual(self.post(BASE + "notifications/mark-read/", bad).status_code, 400, bad)

    def test_website_mark_read_survives_a_huge_id(self):
        self.html_as(self.dev)
        r = self.client.post("/notifications/mark-read/", {"kind": "ticket", "ids[]": ["9" * 40, "abc"]})
        self.assertEqual((r.status_code, r.json()["marked"]), (200, 0))

    def test_sdk_guide_and_dsr_copy_text_match_the_website(self):
        self.as_user(self.support)  # no products at all
        guide = self.get(BASE + "profile/sdk-guide/")
        self.assertTrue(guide["sdk_guide"] and guide["sdk_check"] and guide["base_url"].endswith("/"))
        self.as_user(self.dev)
        self.html_as(self.dev)
        DSREntry.objects.create(company=self.acme, user=self.dev, date=timezone.localdate(), task_name="Wrote tests",
                                hours_spent=2, product=self.aum, notes="two files")
        sheet = self.get(BASE + "dsr/")["summary_text"]
        self.assertIn("Wrote tests", sheet)
        self.assertEqual(sheet, self.client.get("/dsr/day/").context["copy_summary_text"])
        for query in ("?range=7d", "?range=today"):
            self.assertEqual(self.get(BASE + "dsr/log/" + query)["summary_text"],
                             self.client.get("/dsr/" + query).context["summary_text"], query)
        self.assertEqual(self.get(BASE + "dsr/log/?q=nothing-like-this")["summary_text"], "No tasks recorded for this period.")
