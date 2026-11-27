from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import Company, Membership
from apps.appauth import mailflare_backend
from apps.appauth.models import (AppCard, AppCardAccessLog, AppUser, MailflareConfig, ScanFeedback)
from apps.products.models import Product
from apps.serop.models import SeropSharedServer
from apps.webapi.tests.test_batch6 import Batch6Case
from apps.webapi.tests.test_session import BASE

USERS, CARDS, QUALITY = BASE + "app-users/", BASE + "app-users/cards/", BASE + "app-users/scan-quality/"
EMAIL, SERVERS = BASE + "settings/email/", BASE + "servers/"
MAIL = {"api_url": "https://mail.example/send", "mailbox_id": "box", "from_address": "a@b.com", "api_key": "SECRET-KEY"}


class Batch9Case(Batch6Case):
    def setUp(self):
        super().setUp()
        main = override_settings(PLATFORM_COMPANY_ID=str(self.acme.pk))
        main.enable()
        self.addCleanup(main.disable)
        self.customer = AppUser.objects.create(email="cus@x.com", name="=Cus", cloud_backup_enabled=True)
        now = timezone.now()
        self.card = AppCard.objects.create(user=self.customer, client_id="11111111-1111-1111-1111-111111111111",
                                           name="Pat", company="Globex", phones=["123"], emails=["p@g.com"],
                                           notes="private", created_at_client=now, updated_at_client=now)

    def rogue(self, user):
        """`user` becomes the owner of a company of their own, as anyone can through the Server Operator API."""
        mine = Company.objects.create(name="Mine", slug="mine")
        Membership.objects.create(user=user, company=mine, role="owner")
        return mine

    def web_in(self, user, company):
        self.client.force_login(user)
        session = self.client.session
        session[settings.ACTIVE_COMPANY_SESSION_KEY] = company.pk
        session.save()
        return self.client

    def api_in(self, user, company):
        self.as_user(user)
        session = self.c.session
        session[settings.ACTIVE_COMPANY_SESSION_KEY] = company.pk
        session.save()


class PlatformGateTest(Batch9Case):
    PAGES = ("/app-users/", "/app-users/export.csv", "/app-users/cards/", "/app-users/cards/export.csv",
             "/app-users/scan-quality/", "/app-users/scan-quality/export.csv", "/settings/email/")

    def urls(self):
        return (USERS, USERS + "export/", USERS + f"{self.customer.pk}/", CARDS, CARDS + "export/",
                CARDS + f"{self.card.pk}/", QUALITY, QUALITY + "export/", EMAIL)

    def test_the_owner_of_another_company_gets_nothing(self):
        mine = self.rogue(self.viewer)
        page = self.web_in(self.viewer, mine)
        for url in (*self.PAGES, f"/app-users/{self.customer.pk}/", f"/app-users/cards/{self.card.pk}/"):
            self.assertEqual(page.get(url).status_code, 403, url)
        for action in ("revoke", "delete", "purge"):
            self.assertEqual(page.post(f"/app-users/{self.customer.pk}/{action}/").status_code, 403)
        self.assertEqual(page.post("/settings/email/", MAIL).status_code, 403)
        self.api_in(self.viewer, mine)
        for url in self.urls():
            self.assertEqual(self.get(url).status_code, 403, url)
        self.assertEqual(self.write(USERS + f"{self.customer.pk}/purge/").status_code, 403)
        self.assertEqual(self.c.put(EMAIL, MAIL, format="json", HTTP_X_CSRFTOKEN=self.token()).status_code, 403)
        self.assertEqual((AppUser.objects.get().status, MailflareConfig.objects.count(),
                          AppCardAccessLog.objects.count()), ("active", 0, 0))
        self.assertNotContains(page.get("/tickets/"), 'href="/app-users/"')
        self.assertContains(self.web_in(self.ann, self.acme).get("/tickets/"), 'href="/app-users/"')
        page = self.web_in(self.viewer, mine)
        self.assertFalse(self.get(BASE + "session/").json()["platform_admin"])

    def test_main_company_owners_and_admins_get_in_others_do_not(self):
        for user, expected in ((self.ann, 200), (self.admin, 200), (self.dev, 403), (self.viewer, 403)):
            page = self.web_in(user, self.acme)
            self.api_in(user, self.acme)
            for url in self.PAGES:
                self.assertEqual(page.get(url).status_code, expected, (user, url))
            for url in self.urls():
                self.assertEqual(self.get(url).status_code, expected, (user, url))
            self.assertEqual(self.get(BASE + "session/").json()["platform_admin"], expected == 200)

    def test_without_the_setting(self):
        with override_settings(PLATFORM_COMPANY_ID=""):
            # Two or more companies: nobody but a superuser.
            self.assertEqual(self.web_in(self.ann, self.acme).get("/app-users/").status_code, 403)
            root = get_user_model().objects.create_superuser("root", "r@x.com", "pass12345!")
            Membership.objects.create(user=root, company=self.acme, role="viewer")
            self.assertEqual(self.web_in(root, self.acme).get("/app-users/").status_code, 200)
            Company.objects.exclude(pk=self.acme.pk).delete()
            self.assertEqual(self.web_in(self.ann, self.acme).get("/app-users/").status_code, 200)
            self.assertEqual(self.web_in(self.dev, self.acme).get("/app-users/").status_code, 403)

    def test_a_setting_that_matches_no_company_lets_nobody_in(self):
        with override_settings(PLATFORM_COMPANY_ID="acme"):
            self.assertEqual(self.web_in(self.ann, self.acme).get("/app-users/").status_code, 403)

    def test_signed_out_and_csrf(self):
        self.c.logout()
        for url in (*self.urls(), SERVERS):
            self.assertEqual(self.c.get(url).status_code, 401, url)
        self.as_user(self.ann)
        for url in (USERS + f"{self.customer.pk}/revoke/", EMAIL + "test/", SERVERS):
            self.assertEqual(self.c.post(url, {}, format="json").status_code, 403, url)


class AppUsersTest(Batch9Case):
    def test_list_detail_export(self):
        self.as_user(self.ann)
        data = self.ok(self.get(USERS + "?q=cus"))
        self.assertEqual((data["count"], data["results"][0]["email"], data["stats"]["total"]), (1, "cus@x.com", 1))
        self.assertNotIn("password_hash", str(data))
        one = self.ok(self.get(USERS + f"{self.customer.pk}/"))
        self.assertEqual((one["user"]["email"], one["card_count"]), ("cus@x.com", 1))
        response = self.get(USERS + "export/")
        self.assertIn("'=Cus", response.content.decode())

    def test_actions(self):
        self.as_user(self.ann)
        url = USERS + f"{self.customer.pk}/"
        revoked = self.ok(self.write(url + "revoke/", {"reason": "abuse"}))
        self.assertEqual((revoked["status"], revoked["revoked_reason"]), ("revoked", "abuse"))
        self.assertEqual(self.ok(self.write(url + "restore/"))["status"], "active")
        self.ok(self.write(url + "logout/"))
        self.assertEqual(self.ok(self.write(url + "delete/"))["status"], "deleted")
        self.assertFalse(AppCard.objects.live().exists())
        for action in ("revoke", "restore", "delete"):
            self.assertEqual(self.write(url + action + "/").status_code, 409, action)
        self.assertEqual(AppUser.objects.get().status, "deleted")
        self.assertEqual(self.write(url + "purge/").status_code, 204)
        self.assertFalse(AppUser.objects.exists())
        self.assertEqual(self.write(url + "nonsense/").status_code, 404)

    def test_website_cannot_bring_back_a_deleted_user(self):
        AppUser.objects.update(status="deleted")
        page = self.web_in(self.ann, self.acme)
        for action in ("revoke", "restore"):
            page.post(f"/app-users/{self.customer.pk}/{action}/")
        self.assertEqual(AppUser.objects.get().status, "deleted")


class CardsTest(Batch9Case):
    def test_every_look_is_logged_and_not_cached(self):
        self.as_user(self.ann)
        by_user = self.get(CARDS)
        data = self.ok(by_user)
        self.assertEqual((data["view"], data["users"][0]["card_count"], data["cards"], by_user["Cache-Control"]),
                         ("users", 1, [], "no-store"))
        cards = self.ok(self.get(CARDS + "?view=cards&q=globex"))
        self.assertEqual((cards["cards"][0]["name"], cards["users"], cards["stats"]["total"]), ("Pat", [], 1))
        self.assertNotIn("private", str(cards))  # notes are on the detail only
        self.assertEqual(self.ok(self.get(CARDS + f"{self.card.pk}/"))["notes"], "private")
        self.assertIn("Pat", self.get(CARDS + "export/").content.decode())
        self.assertEqual(list(AppCardAccessLog.objects.order_by("pk").values_list("action", flat=True)),
                         ["list", "search", "detail", "export"])
        self.assertEqual(self.ok(self.get(CARDS + "?user=junk"))["count"], 0)
        AppCard.objects.update(deletion_requested_at=timezone.now())
        self.assertEqual(self.ok(self.get(CARDS + "?view=cards"))["count"], 0)
        self.assertEqual(self.get(CARDS + f"{self.card.pk}/").status_code, 404)

    def test_scan_quality(self):
        ScanFeedback.objects.create(app_version="1.0", name_status="ok", name_conf=0.9, phones_status="edited")
        ScanFeedback.objects.create(app_version="1.1", name_status="edited")
        self.as_user(self.ann)
        data = self.ok(self.get(QUALITY))
        name = next(r for r in data["rows"] if r["field"] == "name")
        self.assertEqual((data["scans"], name["fix_rate"], name["confidence"]), (2, 50.0, 0.9))
        compare = self.ok(self.get(QUALITY + "?view=compare&a=1.0&b=1.1"))
        self.assertEqual((compare["a_scans"], compare["b_scans"], len(compare["compare_rows"])), (1, 1, 7))
        self.assertEqual(self.get(QUALITY + "export/")["Content-Type"], "text/csv")
        self.assertFalse(AppCardAccessLog.objects.exists())


class EmailSettingsTest(Batch9Case):
    def put(self, data):
        return self.c.put(EMAIL, data, format="json", HTTP_X_CSRFTOKEN=self.token())

    def test_save_never_returns_the_key_and_a_new_address_needs_it_again(self):
        self.as_user(self.ann)
        saved = self.ok(self.put(MAIL))
        self.assertEqual((saved["has_saved_key"], saved["api_url"]), (True, MAIL["api_url"]))
        self.assertNotIn("SECRET-KEY", str(saved) + str(self.get(EMAIL).json()))
        self.ok(self.put({**MAIL, "mailbox_id": "box2", "api_key": ""}))
        moved = {**MAIL, "api_url": "https://other.example/send", "api_key": ""}
        self.assertIn("api_key", self.ok(self.put(moved), 400)["fields"])
        self.assertEqual(mailflare_backend.load_config().url, MAIL["api_url"])
        self.web_in(self.ann, self.acme).post("/settings/email/", moved)
        self.assertEqual(mailflare_backend.load_config().url, MAIL["api_url"])
        for field, value in (("api_url", "http://x"), ("mailbox_id", " "), ("from_address", "nope"),
                             ("mailbox_id", "m" * 121), ("api_url", "https://" + "x" * 300)):
            self.assertIn(field, self.ok(self.put({**MAIL, field: value}), 400)["fields"], field)
        self.assertEqual(self.delete(EMAIL).status_code, 204)
        self.assertFalse(MailflareConfig.objects.exists())

    def test_test_email(self):
        get_user_model().objects.filter(pk=self.ann.pk).update(email="ann@x.com")
        self.as_user(self.ann)
        with mock.patch("apps.appauth.staff.send_mail") as send:
            self.assertIn("ann@x.com", self.ok(self.write(EMAIL + "test/"))["message"])
            send.side_effect = RuntimeError("mail is down")
            self.assertIn("mail is down", self.ok(self.write(EMAIL + "test/"), 400)["message"])


class ServersTest(Batch9Case):
    def test_add_list_delete_own_company_only(self):
        self.as_user(self.admin)
        body = {"name": "Prod", "host": "1.2.3.4", "username": "root", "password": "hunter2"}
        made = self.ok(self.write(SERVERS, body), 201)
        self.assertEqual((made["name"], made["has_password"], made["projects"]), ("Prod", True, []))
        listing = self.ok(self.get(SERVERS))
        self.assertNotIn("hunter2", str(made) + str(listing))
        self.assertNotIn("encrypted", str(listing))
        Product.objects.filter(pk=self.aum.pk).update(server_id=made["id"], server_path="/srv/a")
        self.assertEqual(self.ok(self.get(SERVERS))["results"][0]["projects"][0]["path"], "/srv/a")
        for field, value in (("name", " "), ("password", ""), ("name", "n" * 256), ("username", "u" * 151)):
            self.assertIn(field, self.ok(self.write(SERVERS, {**body, field: value}), 400)["fields"], field)
        self.web_in(self.ann, self.acme).post("/servers/", {**body, "name": "n" * 5000})
        self.assertEqual(SeropSharedServer.objects.count(), 1)
        foreign = SeropSharedServer.objects.create(company=self.other, owner=self.stranger, name="F", host="h",
                                                   username="u")
        for pk in (foreign.pk, 10**22):
            self.assertEqual(self.delete(SERVERS + f"{pk}/").status_code, 404)
        self.assertEqual(self.delete(SERVERS + f"{made['id']}/").status_code, 204)
        self.assertEqual((self.events("server_added"), self.events("server_removed")), (1, 1))

    def test_admins_only(self):
        self.as_user(self.dev)
        self.assertEqual(self.get(SERVERS).status_code, 403)
        self.assertEqual(self.write(SERVERS, {}).status_code, 403)
