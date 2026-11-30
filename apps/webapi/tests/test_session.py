import json
from io import StringIO
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.webapi.session import PermissionsSerializer
from apps.accounts import throttle
from apps.accounts.access import NO_WORKSPACE_MESSAGE
from apps.accounts.models import Company, Membership

BASE = "/api/web/v1/"
SESSION, LOGIN, LOGOUT, SWITCH = BASE + "session/", BASE + "session/login/", BASE + "session/logout/", BASE + "session/company/"
PW = "correct-horse-9"


class WebCase(TestCase):
    def setUp(self):
        cache.clear()
        U = get_user_model()
        self.acme = Company.objects.create(name="Acme", slug="acme")
        self.beta = Company.objects.create(name="Beta", slug="beta")
        self.other = Company.objects.create(name="Other", slug="other")
        self.ann = U.objects.create_user("ann", "ann@example.com", PW, first_name="Ann", last_name="Lee")
        # With nothing chosen yet, the app opens the most recently joined company: Acme here.
        Membership.objects.create(user=self.ann, company=self.beta, role="viewer")
        Membership.objects.create(user=self.ann, company=self.acme, role="owner")
        self.c = APIClient(enforce_csrf_checks=True)

    def token(self, client=None):
        client = client or self.c
        client.get(SESSION)
        return client.cookies[settings.CSRF_COOKIE_NAME].value

    def post(self, url, data=None, token="fresh", client=None, **extra):
        client = client or self.c
        if token == "fresh":
            token = client.cookies[settings.CSRF_COOKIE_NAME].value if settings.CSRF_COOKIE_NAME in client.cookies else self.token(client)
        if token:
            extra["HTTP_X_CSRFTOKEN"] = token
        return client.post(url, data if data is not None else {}, format="json", **extra)

    def login(self, username="ann", password=PW, **kw):
        return self.post(LOGIN, {"username": username, "password": password}, **kw)

    def assertError(self, r, status, code):
        self.assertEqual((r.status_code, r["Content-Type"].split(";")[0]), (status, "application/json"), r.content[:200])
        self.assertEqual(r.json()["code"], code, r.json())
        self.assertIn("message", r.json())


class SessionTest(WebCase):
    def test_signed_out_is_401_json_and_still_sets_the_csrf_cookie(self):
        r = self.c.get(SESSION)
        self.assertError(r, 401, "not_authenticated")
        self.assertIn(settings.CSRF_COOKIE_NAME, r.cookies)

    def test_signed_in_body(self):
        self.login()
        r = self.c.get(SESSION)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {
            "user": {"id": self.ann.pk, "name": "Ann Lee", "email": "ann@example.com"},
            "company": {"id": self.acme.pk, "name": "Acme", "role": "owner"},
            "companies": [{"id": self.acme.pk, "name": "Acme", "role": "owner"}, {"id": self.beta.pk, "name": "Beta", "role": "viewer"}],
            "platform_admin": False,  # two companies and no PLATFORM_COMPANY_ID
            "permissions": dict.fromkeys(PermissionsSerializer().fields, True),
        })

    def test_name_falls_back_to_username_and_staff_without_company_gets_null(self):
        get_user_model().objects.create_user("root", "", PW, is_staff=True)
        r = self.login("root")
        self.assertEqual((r.status_code, r.json()["user"]["name"], r.json()["company"], r.json()["companies"]), (200, "root", None, []))


class LoginTest(WebCase):
    def test_login_by_username_or_email_returns_the_session(self):
        for who in ("ann", "ann@example.com"):
            client = APIClient(enforce_csrf_checks=True)
            r = self.login(who, client=client)
            self.assertEqual((r.status_code, r.json()["user"]["id"]), (200, self.ann.pk), who)
            self.assertIn(settings.SESSION_COOKIE_NAME, r.cookies)
            self.assertEqual(client.get(SESSION).status_code, 200)
            self.assertNotIn("messages", r.cookies)  # no toast left behind for a later HTML page

    def test_missing_or_bad_csrf_token_is_refused_in_json(self):
        self.token()
        for token in (None, "x" * 32):
            r = self.login(token=token)
            self.assertError(r, 403, "csrf_failed")
        self.assertNotIn(settings.SESSION_COOKIE_NAME, self.c.cookies)

    def test_wrong_password_and_unknown_user_look_the_same(self):
        a, b = self.login(password="nope"), self.login("ghost", "nope")
        self.assertError(a, 400, "invalid_credentials")
        self.assertEqual(a.json(), b.json())

    def test_inactive_account_gets_the_same_answer(self):
        self.ann.is_active = False
        self.ann.save()
        self.assertError(self.login(), 400, "invalid_credentials")

    def test_throttled_like_the_html_page(self):
        for _ in range(throttle.MAX_PER_ACCOUNT):
            self.login(password="nope")
        r = self.login()  # even the right password
        self.assertError(r, 429, "too_many_attempts")
        self.assertEqual(r.json()["message"], throttle.BLOCKED_MESSAGE)

    def test_person_with_no_workspace_is_refused(self):
        Membership.objects.filter(user=self.ann).delete()
        r = self.login()
        self.assertError(r, 400, "no_workspace")
        self.assertEqual(r.json()["message"], NO_WORKSPACE_MESSAGE)
        self.assertError(self.c.get(SESSION), 401, "not_authenticated")

    def test_bad_input(self):
        for body in ({}, {"username": "ann"}, {"username": 5, "password": PW}, {"username": "  ", "password": PW}, ["x"]):
            r = self.post(LOGIN, body)
            self.assertError(r, 400, "invalid")
            self.assertTrue(r.json()["fields"], body)
        self.token()
        r = self.c.post(LOGIN, "{broken", content_type="application/json", HTTP_X_CSRFTOKEN=self.c.cookies["csrftoken"].value)
        self.assertError(r, 400, "invalid_json")

    def test_csrf_token_changes_at_login(self):
        before = self.token()
        self.login(token=before)
        after = self.c.cookies[settings.CSRF_COOKIE_NAME].value
        self.assertNotEqual(before, after)
        self.assertError(self.post(LOGOUT, token=before), 403, "csrf_failed")
        self.assertEqual(self.post(LOGOUT, token=after).status_code, 204)


class LogoutTest(WebCase):
    def test_logout(self):
        self.login()
        r = self.post(LOGOUT)
        self.assertEqual((r.status_code, r.content), (204, b""))
        self.assertNotIn("messages", r.cookies)
        self.assertError(self.c.get(SESSION), 401, "not_authenticated")

    def test_signed_out_is_401(self):
        self.assertError(self.post(LOGOUT), 401, "not_authenticated")

    def test_needs_csrf(self):
        self.login()
        self.assertError(self.post(LOGOUT, token=None), 403, "csrf_failed")
        self.assertEqual(self.c.get(SESSION).status_code, 200)


class CompanySwitchTest(WebCase):
    def test_switch_is_remembered(self):
        self.login()
        r = self.post(SWITCH, {"company_id": self.beta.pk})
        self.assertEqual((r.status_code, r.json()["company"]), (200, {"id": self.beta.pk, "name": "Beta", "role": "viewer"}))
        self.assertEqual(self.c.get(SESSION).json()["company"]["id"], self.beta.pk)

    def test_signed_out_is_401(self):
        self.assertError(self.post(SWITCH, {"company_id": self.acme.pk}), 401, "not_authenticated")

    def test_another_company_and_unknown_id_are_404_and_nothing_changes(self):
        self.login()
        for cid in (self.other.pk, 999999):
            self.assertError(self.post(SWITCH, {"company_id": cid}), 404, "not_found")
        self.assertEqual(self.c.get(SESSION).json()["company"]["id"], self.acme.pk)

    def test_bad_id(self):
        self.login()
        for bad in (None, "2", True, -1, 0, 10**30, [1]):
            r = self.post(SWITCH, {"company_id": bad})
            self.assertError(r, 400, "invalid")

    def test_needs_csrf(self):
        self.login()
        self.assertError(self.post(SWITCH, {"company_id": self.beta.pk}, token=None), 403, "csrf_failed")


class NeverHtmlTest(WebCase):
    def test_removed_team_member_gets_json_401_not_a_redirect(self):
        self.login()
        Membership.objects.filter(user=self.ann).delete()
        r = self.c.get(SESSION)
        self.assertError(r, 401, "no_workspace")
        self.assertIn(settings.CSRF_COOKIE_NAME, r.cookies)
        self.assertNotIn("messages", r.cookies)
        self.assertError(self.c.get(SESSION), 401, "not_authenticated")  # the session is over

    def test_removed_team_member_can_still_reach_login_for_a_plain_answer(self):
        self.login()
        token = self.c.cookies["csrftoken"].value
        Membership.objects.filter(user=self.ann).delete()
        self.assertError(self.login(token=token), 400, "no_workspace")

    def test_html_pages_still_redirect_a_removed_member(self):
        self.client.force_login(self.ann)
        Membership.objects.filter(user=self.ann).delete()
        r = self.client.get("/tickets/")
        self.assertRedirects(r, "/login/", fetch_redirect_response=False)

    def test_unknown_paths_and_missing_slash_are_json_404(self):
        for path in ("/api/web", "/api/web/", "/api/web/v1/", "/api/web/v1/nope/", "/api/web/v1/session", "/api/web/v2/session/"):
            for method in (self.c.get, self.c.post):
                self.assertError(method(path), 404, "not_found")

    @override_settings(DEBUG=True)
    def test_404_and_500_are_json_even_with_debug_on(self):
        self.assertError(self.c.get("/api/web/v1/nope/"), 404, "not_found")
        self.login()
        with mock.patch("apps.webapi.session.session_payload", side_effect=RuntimeError("secret detail")), \
                self.assertLogs("django.request", "ERROR") as logs:
            r = self.c.get(SESSION)
        self.assertError(r, 500, "server_error")
        self.assertNotIn("secret", r.content.decode())
        self.assertIn("secret detail", "\n".join(logs.output))  # still logged for us

    def test_wrong_method_and_non_json_are_json_errors(self):
        self.login()
        self.assertError(self.c.get(LOGOUT), 405, "method_not_allowed")
        r = self.c.post(SWITCH, "company_id=1", content_type="application/x-www-form-urlencoded",
                        HTTP_X_CSRFTOKEN=self.c.cookies["csrftoken"].value)
        self.assertError(r, 415, "unsupported_media_type")
        self.assertError(self.c.get(SESSION, HTTP_ACCEPT="text/html"), 406, "not_acceptable")

    def test_other_apis_keep_their_own_csrf_and_error_behaviour(self):
        r = self.client_class(enforce_csrf_checks=True).post("/login/", {"username": "ann", "password": PW})
        self.assertEqual((r.status_code, r["Content-Type"].split(";")[0]), (403, "text/html"))


class ThrottleTest(WebCase):
    def test_signed_out_is_limited_to_20_a_minute(self):
        for _ in range(20):
            self.assertEqual(self.c.get(BASE + "schema/").status_code, 401)
        self.assertError(self.c.get(SESSION), 401, "not_authenticated")  # 401 wins on a protected page
        client = APIClient(enforce_csrf_checks=True)
        token = self.token(client)
        cache.clear()
        for i in range(20):
            self.post(LOGIN, {}, token=token, client=client)
        r = self.post(LOGIN, {}, token=token, client=client)
        self.assertError(r, 429, "rate_limited")
        self.assertIn("Retry-After", r)

    def test_a_made_up_forwarded_header_does_not_buy_more_attempts(self):
        token = self.token()
        cache.clear()
        for i in range(20):
            self.post(LOGIN, {}, token=token, HTTP_X_FORWARDED_FOR=f"10.0.0.{i}")
        self.assertError(self.post(LOGIN, {}, token=token, HTTP_X_FORWARDED_FOR="10.9.9.9"), 429, "rate_limited")

    def test_writes_are_limited_to_120_a_minute(self):
        self.login()
        cache.clear()
        for _ in range(120):
            self.assertEqual(self.post(SWITCH, {"company_id": self.acme.pk}).status_code, 200)
        self.assertError(self.post(SWITCH, {"company_id": self.acme.pk}), 429, "rate_limited")
        self.assertEqual(self.c.get(SESSION).status_code, 200)  # reads still work


class SchemaTest(WebCase):
    def test_schema_needs_sign_in(self):
        self.assertError(self.c.get(BASE + "schema/"), 401, "not_authenticated")
        self.login()
        r = self.c.get(BASE + "schema/", HTTP_ACCEPT="application/vnd.oai.openapi+json")
        self.assertEqual(r.status_code, 200)
        self.assertTrue({SESSION, SWITCH, LOGIN, LOGOUT} <= set(json.loads(r.content)["paths"]))
        self.assertTrue(all(p.startswith(BASE) for p in json.loads(r.content)["paths"]))

    def test_schema_command_builds_without_warnings(self):
        out = StringIO()
        call_command("spectacular", "--fail-on-warn", "--validate", stdout=out, stderr=StringIO())
        self.assertIn("/api/web/v1/session/login/", out.getvalue())
        self.assertNotIn("/api/app-auth", out.getvalue())
