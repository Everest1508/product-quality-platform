
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.accounts.models import Company, Membership
from apps.dashboards.service import log_activity
from apps.ingestion.models import ErrorGroup
from apps.notifications.models import PushSubscription
from apps.presence.models import PresenceSession
from apps.products.models import (APIKey, CrunchItem, PhasePlan, Product, ProductAccess, ProductMilestone,
                                  ProductVersion)
from apps.serop.models import SeropSharedServer
from apps.webapi.tests.test_batch6 import Batch6Case
from apps.webapi.tests.test_session import BASE

PRODUCTS = BASE + "products/"


class Batch10Case(Batch6Case):
    def setUp(self):
        super().setUp()
        for user in (self.dev, self.viewer):
            ProductAccess.objects.get_or_create(company=self.acme, product=self.aum, user=user)
        ProductAccess.objects.filter(product=self.zep, user__in=[self.dev, self.viewer]).delete()
        self.aum_url, self.zep_url = PRODUCTS + f"{self.aum.pk}/", PRODUCTS + f"{self.zep.pk}/"
        self.theirs = Product.objects.create(company=self.other, name="Theirs", slug="theirs")


class ProductWriteTest(Batch10Case):
    def test_create_edit_delete(self):
        self.as_user(self.admin)
        suggestion = self.ok(self.get(PRODUCTS + "key-suggestion/?name=Blue Moon"))["key"]
        made = self.ok(self.write(PRODUCTS, {"name": "Blue Moon",
                                             "milestones": [{"name": "Beta", "target_date": "2027-03-01"}]}), 201)
        self.assertEqual((made["key"], made["default_environment"]), (suggestion, "production"))
        self.assertEqual(ProductMilestone.objects.get(product_id=made["id"]).title, "Beta")
        for body, field in (({"name": " "}, "name"), ({"name": "Blue  Moon"}, "name"), ({"name": "X", "key": self.aum.key}, "key"),
                            ({"name": "Y", "discord_webhook_url": "nope"}, "discord_webhook_url")):
            self.assertIn(field, self.ok(self.write(PRODUCTS, body), 400)["fields"], body)
        url = PRODUCTS + f"{made['id']}/"
        edited = self.ok(self.patch(url, {"description": "new"}))
        self.assertEqual((edited["name"], edited["description"]), ("Blue Moon", "new"))
        self.assertEqual(self.ok(self.get(url + "settings/"))["key"], suggestion)
        self.assertEqual(self.delete(url).status_code, 204)
        self.assertFalse(Product.objects.filter(pk=made["id"]).exists())
        self.assertEqual((self.events("product_created"), self.events("product_updated"), self.events("product_deleted")), (1, 1, 1))

    def test_only_admins_and_only_this_company(self):
        self.as_user(self.dev)
        for response in (self.write(PRODUCTS, {"name": "N"}), self.patch(self.aum_url, {"name": "N"}), self.delete(self.aum_url),
                         self.get(self.aum_url + "settings/"), self.get(self.aum_url + "hosting/"),
                         self.get(self.aum_url + "access/"), self.write(self.aum_url + "access/", {"user_id": self.dev.pk})):
            self.assertEqual(response.status_code, 403)
        self.as_user(self.ann)
        for pk in (self.theirs.pk, 10**22):
            self.assertEqual(self.patch(PRODUCTS + f"{pk}/", {"name": "N"}).status_code, 404)

    def test_versions(self):
        self.as_user(self.dev)
        url = self.aum_url + "versions/"
        first = self.ok(self.write(url, {"version": "1.0", "is_current": True}), 201)
        self.assertIn("version", self.ok(self.write(url, {"version": "1.0", "is_current": True}), 400)["fields"])
        self.assertTrue(ProductVersion.objects.get(pk=first["id"]).is_current)
        self.ok(self.write(url, {"version": "1.1", "is_current": True}), 201)
        self.assertEqual(ProductVersion.objects.filter(product=self.aum, is_current=True).count(), 1)
        self.assertEqual(len(self.ok(self.get(url))["results"]), 2)
        self.assertEqual(self.delete(url + f"{first['id']}/").status_code, 204)
        for response in (self.get(self.zep_url + "versions/"), self.write(self.zep_url + "versions/", {"version": "1"}),
                         self.delete(url + f"{10**22}/")):
            self.assertEqual(response.status_code, 404)

    def test_website_duplicate_version_keeps_the_current_one(self):
        ProductVersion.objects.create(company=self.acme, product=self.aum, version_string="1.0", is_current=True)
        page = self.html_as(self.ann)
        response = page.post(f"/products/{self.aum.pk}/versions/add/", {"version_string": "1.0", "is_current": "on"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ProductVersion.objects.filter(product=self.aum, is_current=True).count(), 1)

    def test_access(self):
        self.as_user(self.admin)
        url = self.zep_url + "access/"
        self.ok(self.write(url, {"user_id": self.dev.pk}))
        row = next(r for r in self.ok(self.get(url))["results"] if r["person"]["id"] == self.dev.pk)
        self.assertEqual((row["has_access"], row["always"]), (True, False))
        self.assertIn("user_id", self.ok(self.write(url, {"user_id": self.stranger.pk}), 400)["fields"])
        self.assertEqual(self.delete(url + f"{self.dev.pk}/").status_code, 204)
        self.assertEqual(self.delete(url + f"{self.dev.pk}/").status_code, 404)
        self.assertEqual((self.events("access_granted"), self.events("access_revoked")), (1, 1))
        page = self.html_as(self.ann)
        for junk in ("abc", "9" * 30):
            self.assertIn(page.post(f"/products/{self.zep.pk}/access/add/", {"user_id": junk}).status_code, (302, 404))

    def test_api_keys_raw_once(self):
        self.as_user(self.dev)
        url = self.aum_url + "api-keys/"
        made = self.write(url, {"name": "ci"})
        body = self.ok(made, 201)
        self.assertEqual((made["Cache-Control"], APIKey.validate_key(body["key"]).name), ("no-store", "ci"))
        listing = self.ok(self.get(url))
        self.assertNotIn(body["key"], str(listing))
        self.assertNotIn("hash", str(listing))
        key_url = BASE + f"api-keys/{body['api_key']['id']}/"
        self.assertIn("grace", self.ok(self.write(key_url + "rotate/", {"grace": "year"}), 400)["fields"])
        fresh = self.ok(self.write(key_url + "rotate/", {"grace": "now"}), 201)
        self.assertEqual(self.write(key_url + "rotate/").status_code, 409)
        self.assertEqual(self.ok(self.write(BASE + f"api-keys/{fresh['api_key']['id']}/revoke/"))["state"], "revoked")
        self.assertIsNone(APIKey.validate_key(fresh["key"]))
        hidden, _ = APIKey.create_key(self.zep, "z")
        for pk in (hidden.pk, 10**22):
            self.assertEqual(self.write(BASE + f"api-keys/{pk}/revoke/").status_code, 404)
        self.as_user(self.viewer)
        self.assertEqual(self.get(url).status_code, 403)
        self.assertEqual(self.write(url, {}).status_code, 403)

    def test_hosting(self):
        server = SeropSharedServer.objects.create(company=self.acme, owner=self.ann, name="S", host="h", username="u")
        foreign = SeropSharedServer.objects.create(company=self.other, owner=self.stranger, name="F", host="h", username="u")
        self.as_user(self.ann)
        url = self.aum_url + "hosting/"
        saved = self.ok(self.patch(url, {"server_id": server.pk, "server_path": "/srv/app/"}))
        self.assertEqual((saved["server_id"], saved["server_path"]), (server.pk, "/srv/app"))
        for body, field in (({"server_id": foreign.pk, "server_path": "/srv"}, "server_id"),
                            ({"server_id": server.pk, "server_path": "/a/../b"}, "server_path"),
                            ({"server_id": server.pk, "server_path": "/" + "a" * 600}, "server_path")):
            self.assertIn(field, self.ok(self.patch(url, body), 400)["fields"], body)
        self.assertIsNone(self.ok(self.patch(url, {"server_id": None}))["server_id"])
        self.assertEqual(self.html_as(self.ann).post(f"/products/{self.aum.pk}/hosting/", {"server": "abc"}).status_code, 302)

    def test_milestones(self):
        self.as_user(self.dev)
        url = self.aum_url + "milestones/"
        made = self.ok(self.write(url, {"name": "Beta", "target_date": "2027-02-01"}), 201)
        for body, field in (({"name": " ", "target_date": "2027-02-01"}, "name"), ({"name": "t", "target_date": "soon"}, "target_date"),
                            ({"name": "t", "target_date": "2027-02-01", "order": -5}, "order")):
            self.assertIn(field, self.ok(self.write(url, body), 400)["fields"], body)
        one = BASE + f"milestones/{made['id']}/"
        self.assertEqual(self.ok(self.write(one + "toggle/"))["status"], "in_progress")
        self.assertEqual(self.delete(one).status_code, 204)
        hidden = ProductMilestone.objects.create(company=self.acme, product=self.zep, title="h", target_date="2027-01-01")
        for pk in (hidden.pk, 10**22):
            self.assertEqual(self.write(BASE + f"milestones/{pk}/toggle/").status_code, 404)
        page = self.html_as(self.ann)
        for order in ("-5", "9" * 30):
            response = page.post(f"/products/{self.aum.pk}/milestones/add/", {"title": "w", "target_date": "2027-01-01", "order": order})
            self.assertEqual(response.status_code, 302, order)


class ProjectTest(Batch10Case):
    def test_bad_hours_cannot_break_the_pages(self):
        page = self.html_as(self.ann)
        self.as_user(self.ann)
        for hours in ("1e30", "nan", "inf", "99999999", "-1"):
            response = page.post(f"/products/{self.aum.pk}/project/", {"phase_creation": "1", "h_creation": hours})
            self.assertEqual(response.status_code, 400, hours)
            body = {"schedule": [{"phase": "creation", "hours": hours}]}
            self.assertEqual(self.patch(self.aum_url + "project/", body).status_code, 400, hours)
        self.assertFalse(PhasePlan.objects.exists())

    def test_plan_patch_keeps_what_is_not_sent(self):
        self.as_user(self.ann)
        url = self.aum_url + "project/"
        self.ok(self.patch(url, {"start_date": "2027-01-01", "schedule": [{"phase": "creation", "hours": "5"}]}))
        plan = self.ok(self.patch(url, {"srs": "text", "lead_id": self.dev.pk}))
        self.assertEqual((plan["start_date"], plan["schedule"][0]["hours"], plan["srs"], plan["lead"]["id"]),
                         ("2027-01-01", 5.0, "text", self.dev.pk))
        self.assertIn("lead_id", self.ok(self.patch(url, {"lead_id": self.stranger.pk}), 400)["fields"])
        self.as_user(self.viewer)
        self.assertEqual(self.patch(url, {"srs": "x"}).status_code, 403)

    def test_stage_log_crunch(self):
        self.as_user(self.viewer)
        self.assertEqual(self.write(self.aum_url + "stage/", {"to": "fe", "reason": "go"}).status_code, 403)
        self.assertEqual(self.write(self.aum_url + "log/", {"body": "x"}).status_code, 403)
        self.assertEqual(self.write(self.aum_url + "crunch/", {"feature": "x", "due": "2027-01-01"}).status_code, 403)
        self.as_user(self.ann)
        self.assertEqual(self.write(self.aum_url + "stage/", {"to": "fe", "reason": ""}).status_code, 400)
        self.assertEqual(self.ok(self.write(self.aum_url + "stage/", {"to": "fe", "reason": "go"}))["stage"], "fe")
        self.ok(self.write(self.aum_url + "log/", {"kind": "blocker", "body": "stuck"}), 201)
        item = self.ok(self.write(self.aum_url + "crunch/", {"feature": "Pay", "due": "2027-01-01"}), 201)
        self.assertTrue(self.ok(self.write(BASE + f"crunch/{item['id']}/done/"))["done"])
        self.assertEqual(self.ok(self.get(self.aum_url + "log/?kind=blocker"))["results"][0]["body"], "stuck")
        self.assertEqual([c["feature"] for c in self.ok(self.get(self.aum_url + "crunch/"))["results"]], ["Pay"])
        life = self.ok(self.get(self.aum_url + "lifecycle/?who=" + "9" * 30))
        self.assertEqual((life["stage"], life["can_work"], len(life["nodes"])), ("fe", True, 9))
        hidden = CrunchItem.objects.create(company=self.acme, product=self.zep, feature="h", due_date="2027-01-01")
        self.as_user(self.dev)
        for response in (self.get(self.zep_url + "lifecycle/"), self.get(self.zep_url + "log/"),
                         self.write(BASE + f"crunch/{hidden.pk}/done/")):
            self.assertEqual(response.status_code, 404)

    def test_board_and_new_project(self):
        self.as_user(self.dev)
        board = self.ok(self.get(BASE + "projects/"))
        self.assertEqual(([c["name"] for c in board["results"]], board["can_add"]), ([self.aum.name], False))
        self.assertEqual(self.write(BASE + "projects/", {"name": "N"}).status_code, 403)
        self.ok(self.get(BASE + "projects/?lead=" + "9" * 30))
        self.assertEqual(self.html_as(self.ann).get("/products/projects/?lead=" + "9" * 30).status_code, 200)
        self.as_user(self.ann)
        quick = self.ok(self.write(BASE + "projects/", {"name": "Quick", "stage": "be"}), 201)
        self.assertEqual((quick["stage"], quick["lead"]["id"]), ("be", self.ann.pk))
        self.assertEqual(self.write(BASE + "projects/", {"name": "Bad", "schedule": [{"phase": "creation", "hours": "nan"}]}).status_code, 400)
        self.assertFalse(Product.objects.filter(name="Bad").exists())
        self.assertEqual(self.events("product_created"), 1)


class DashboardTest(Batch10Case):
    def test_product_dashboard_shows_only_this_product(self):
        log_activity(self.acme, "product_updated", "SECRET zep change", actor=self.ann, target_content_type="product",
                     target_object_id=self.zep.pk, metadata={"product_id": self.zep.pk})
        log_activity(self.acme, "access_granted", "SECRET grant", actor=self.ann, target_content_type="product_access",
                     target_object_id=self.aum.pk, metadata={"product_id": self.zep.pk})
        self.assertNotContains(self.html_as(self.dev).get(f"/dashboards/product/{self.aum.pk}/"), "SECRET")
        self.as_user(self.dev)
        data = self.ok(self.get(BASE + f"dashboards/product/{self.aum.pk}/"))
        self.assertNotIn("SECRET", str(data))
        self.assertEqual(len(data["errors_by_day"]), 30)
        self.assertEqual(self.get(BASE + f"dashboards/product/{self.zep.pk}/").status_code, 404)

    def test_summary_report(self):
        self.as_user(self.ann)
        today = timezone.localdate().isoformat()
        log_activity(self.acme, "ticket_created", "t", actor=self.ann, metadata={"product_id": self.aum.pk})
        data = self.ok(self.get(BASE + f"dashboards/summary/?start_date={today}&end_date={today}"))
        self.assertEqual((data["scope"], data["tickets_created"], data["start_date"]), ("company", 1, today))
        page = self.html_as(self.ann)
        for query in ("start_date=0001-01-01&end_date=0001-01-02", "start_date=9999-12-31&end_date=9999-12-31",
                      "start_date=0001-01-01&end_date=9999-12-31", "start_date=x"):
            self.ok(self.get(BASE + "dashboards/summary/?" + query))
            self.assertEqual(page.get("/dashboards/reports/?" + query).status_code, 200, query)
        self.as_user(self.dev)
        self.assertEqual(self.ok(self.get(BASE + "dashboards/summary/"))["scope"], "mine")

    def test_audit(self):
        log_activity(self.acme, "api_key_created", "needle", actor=self.ann)
        log_activity(self.other, "api_key_created", "foreign needle", actor=self.stranger)
        self.as_user(self.admin)
        data = self.ok(self.get(BASE + "audit/?q=needle&category=security"))
        self.assertEqual([r["title"] for r in data["results"]], ["needle"])
        for query in ("actor=abc", "actor=" + "9" * 30, "from=0001-01-01&to=9999-12-31"):
            self.ok(self.get(BASE + "audit/?" + query))
        self.assertEqual(self.html_as(self.ann).get("/dashboards/audit/?actor=abc").status_code, 200)
        self.as_user(self.dev)
        self.assertEqual(self.get(BASE + "audit/").status_code, 403)


class ErrorCreateTest(Batch10Case):
    def test_create_and_repeat(self):
        self.as_user(self.dev)
        url = BASE + "errors/"
        body = {"product_id": self.aum.pk, "title": "Boom", "severity": "high"}
        first = self.ok(self.write(url, body), 201)
        again = self.ok(self.write(url, body))
        self.assertEqual((again["id"], again["occurrence_count"]), (first["id"], 2))
        self.assertEqual(self.events("error_created"), 1)
        for change, field in (({"title": ""}, "title"), ({"severity": "huge"}, "severity"),
                              ({"product_id": self.zep.pk}, "product_id"), ({"product_id": self.theirs.pk}, "product_id")):
            self.assertIn(field, self.ok(self.write(url, {**body, **change}), 400)["fields"], change)
        self.assertEqual(ErrorGroup.objects.count(), 1)


class SystemTest(Batch10Case):
    def test_company_setup(self):
        self.as_user(self.ann)
        self.assertEqual(self.write(BASE + "companies/", {"name": "Second"}).status_code, 409)
        staff = get_user_model().objects.create_user("fresh", "f@x.com", "pass12345!", is_staff=True)
        self.as_user(staff)
        self.assertIn("name", self.ok(self.write(BASE + "companies/", {"name": "!!!"}), 400)["fields"])
        session = self.ok(self.write(BASE + "companies/", {"name": "Fresh Co"}), 201)
        self.assertEqual((session["company"]["name"], session["company"]["role"]), ("Fresh Co", "owner"))
        self.assertEqual(Membership.objects.get(user=staff).company, Company.objects.get(name="Fresh Co"))

    def test_presence(self):
        self.as_user(self.viewer)
        data = self.ok(self.write(BASE + "presence/beat/", {"tab": "abc", "path": "/tickets/", "active": True}))
        self.assertEqual([u for u in data["users"]].__len__(), 1)
        self.assertEqual(PresenceSession.objects.count(), 1)
        self.ok(self.c.post(BASE + "presence/beat/", [1], format="json", HTTP_X_CSRFTOKEN=self.token()))
        page = Client(raise_request_exception=False)
        page.force_login(self.viewer)
        self.assertEqual(page.post("/presence/beat/", "[1]", content_type="application/json").status_code, 200)

    def test_push(self):
        self.as_user(self.dev)
        url = BASE + "notifications/push/"
        self.assertIn("public_key", self.ok(self.get(url)))
        body = {"endpoint": "https://push.example/x", "keys": {"p256dh": "p", "auth": "a"}}
        self.assertEqual(self.write(url + "subscribe/", body).status_code, 204)
        for bad, field in (({**body, "endpoint": "http://push.example"}, "endpoint"), ({**body, "keys": {}}, "keys")):
            self.assertIn(field, self.ok(self.write(url + "subscribe/", bad), 400)["fields"])
        self.as_user(self.viewer)
        self.assertEqual(self.write(url + "unsubscribe/", {"endpoint": body["endpoint"]}).status_code, 204)
        self.assertEqual(PushSubscription.objects.count(), 1)  # someone else's stays
        self.as_user(self.dev)
        self.write(url + "unsubscribe/", {"endpoint": body["endpoint"]})
        self.assertEqual(PushSubscription.objects.count(), 0)
        page = Client(raise_request_exception=False)
        page.force_login(self.dev)
        self.assertEqual(page.post("/notifications/push/unsubscribe/", "[1]", content_type="application/json").status_code, 400)

    def test_version_and_changelog(self):
        self.as_user(self.viewer)
        self.assertIn("version", self.ok(self.get(BASE + "version/")))
        self.assertTrue(self.ok(self.get(BASE + "changelog/"))["releases"])
        self.c.logout()
        for path in ("version/", "changelog/", "audit/", "projects/", "dashboards/summary/", "notifications/push/"):
            self.assertEqual(self.c.get(BASE + path).status_code, 401, path)
