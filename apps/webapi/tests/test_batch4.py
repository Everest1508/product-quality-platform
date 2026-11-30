"""Home, products, errors, search and notifications. Reuses the ticket tests' company, people and products."""
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.attendance.models import AttendanceCorrection, AttendanceRecord
from apps.dashboards.models import ActivityLog
from apps.dashboards.service import log_activity
from apps.ingestion.models import ErrorGroup, ErrorOccurrence
from apps.leave.models import LeavePolicy, LeaveRequest
from apps.notifications.models import Notification, ReadMark
from apps.products.models import APIKey, ProductVersion
from apps.tickets.models import Ticket
from apps.webapi.tests.test_session import BASE, PW
from apps.webapi.tests.test_tickets import TicketCase, detail

HOME, PRODUCTS, ERRORS, SEARCH, NOTES = (BASE + p for p in ("home/", "products/", "errors/", "search/", "notifications/"))


class Batch4Case(TicketCase):
    def setUp(self):
        super().setUp()
        self.boom = self.error(self.aum, "Boom in checkout", severity="critical", fingerprint="a")
        self.meh = self.error(self.aum, "Meh warning", severity="low", fingerprint="b", status="resolved")
        self.zerr = self.error(self.zep, "Zephyr secret crash", severity="high", fingerprint="c")
        foreign_product = self.foreign.product
        self.ferr = ErrorGroup.objects.create(company=self.other, product=foreign_product, fingerprint="f", title="Foreign boom")

    def error(self, product, title, **kw):
        g = ErrorGroup.objects.create(company=self.acme, product=product, title=title, **kw)
        ErrorOccurrence.objects.create(company=self.acme, error_group=g, stacktrace=f"trace of {title}",
                                       raw_data={"token": "do-not-show"}, request_payload={"password": "x"})
        return g

    def get(self, url, status=200):
        r = self.c.get(url)
        self.assertEqual(r.status_code, status, (url, r.content[:300]))
        return r.json()

    def write(self, url, data=None, status=200, client_method=None):
        r = self.post(url, data)
        self.assertEqual(r.status_code, status, (url, r.content[:300]))
        return r.json() if r.content else None


class GateTest(Batch4Case):
    def reads(self):
        return [HOME, PRODUCTS, f"{PRODUCTS}{self.aum.pk}/", ERRORS, f"{ERRORS}{self.boom.pk}/",
                f"{ERRORS}{self.boom.pk}/occurrences/", SEARCH + "?q=boom", NOTES]

    def test_signed_out_is_401(self):
        for url in self.reads():
            self.assertError(self.c.get(url), 401, "not_authenticated")

    def test_no_company_is_403(self):
        self.c.force_login(get_user_model().objects.create_user("root", "", PW, is_staff=True))
        for url in self.reads():
            self.assertError(self.c.get(url), 403, "no_company")

    def test_writes_need_the_csrf_token(self):
        self.as_user(self.ann)
        for url in (f"{ERRORS}{self.boom.pk}/status/", f"{ERRORS}{self.boom.pk}/resolve/",
                    f"{ERRORS}{self.boom.pk}/ignore/", f"{ERRORS}{self.boom.pk}/convert-to-ticket/", NOTES + "read-all/"):
            self.assertError(self.post(url, token=None), 403, "csrf_failed")

    def test_inaccessible_and_foreign_ids_are_404_for_reads_and_writes(self):
        self.as_user(self.dev)  # Aurora only
        for pk in (self.zerr.pk, self.ferr.pk, 999999, 10**22):
            for url in (f"{ERRORS}{pk}/", f"{ERRORS}{pk}/occurrences/"):
                self.assertError(self.c.get(url), 404, "not_found")
            for action in ("status", "resolve", "ignore", "convert-to-ticket"):
                self.assertError(self.post(f"{ERRORS}{pk}/{action}/", {"status": "resolved"}), 404, "not_found")
            self.assertError(self.c.delete(f"{ERRORS}{pk}/", HTTP_X_CSRFTOKEN=self.token()), 404, "not_found")
        for product in (self.zep, self.foreign.product):
            self.assertError(self.c.get(f"{PRODUCTS}{product.pk}/"), 404, "not_found")
        self.assertEqual(ErrorGroup.objects.get(pk=self.zerr.pk).status, "open")
        self.assertFalse(ReadMark.objects.exists())
        self.assertFalse(Ticket.objects.filter(linked_error_group__isnull=False).exists())


class HomeTest(Batch4Case):
    def test_owner_gets_team_parts_and_a_developer_does_not(self):
        self.as_user(self.ann)
        data = self.get(HOME)
        self.assertEqual(data["admin"]["open_errors"], 2)
        for key in ("approvals", "team_today", "activity"):
            self.assertIn(key, data["admin"])
        self.assertEqual([t["id"] for t in data["my_tickets"]], [self.login_page.pk])
        self.assertEqual(data["my_ticket_count"], 1)
        self.as_user(self.dev)
        self.assertIsNone(self.get(HOME)["admin"])

    def test_scope_follows_product_access_and_no_pay_is_sent(self):
        self.secret.assignees.add(self.dev)  # assigned, but dev cannot open Zephyr
        self.as_user(self.dev)
        data = self.get(HOME)
        self.assertEqual(sorted(t["id"] for t in data["my_tickets"]), self.same(self.login_page, self.export))
        self.assertEqual([t["id"] for t in data["due_soon"]], [self.export.pk])
        self.assertEqual([g["id"] for g in data["error_pulse"]["noisiest"]], [self.boom.pk])
        self.assertEqual(data["error_pulse"]["week"], 2)
        self.assertEqual(len(data["week"]["days"]), 7)
        self.assertNotIn("payroll", data)
        self.assertNotIn("salary", str(data))

    def test_every_optional_part_with_real_rows(self):
        today = timezone.localdate()
        policy = LeavePolicy.objects.create(company=self.acme, name="Casual", max_days_per_year=12)
        LeaveRequest.objects.create(company=self.acme, user=self.dev, policy=policy, start_date=today,
                                    end_date=today, days=1, reason="Family", status="pending")
        AttendanceCorrection.objects.create(company=self.acme, user=self.ann, date=today, reason="Forgot to punch")
        AttendanceRecord.objects.create(company=self.acme, user=self.dev, date=today, check_in=timezone.now())
        log_activity(self.acme, "ticket_created", "New ticket", actor=self.dev, target_content_type="ticket",
                     target_object_id=self.export.pk)
        self.as_user(self.ann)
        admin = self.get(HOME)["admin"]
        leave = next(a for a in admin["approvals"]["items"] if a["kind"] == "leave")
        self.assertEqual((admin["approvals"]["count"], leave["who"]["id"], leave["can_decide"]), (2, self.dev.pk, True))
        self.assertIn("Casual", leave["detail"])
        dev = next(p for p in admin["team_today"]["people"] if p["id"] == self.dev.pk)
        self.assertEqual((dev["state"], dev["leave"]["policy"]), ("in", "Casual"))
        self.assertEqual(admin["team_today"]["counts"]["working"], 1)
        self.assertEqual(admin["activity"][0]["target"], {"type": "ticket", "id": self.export.pk})
        self.as_user(self.dev)
        mine = self.get(HOME)
        self.assertEqual((mine["leave_balances"][0]["policy"], mine["pending_leave"]), ("Casual", 1))
        self.assertIsNotNone(mine["attendance"]["check_in"])


class ProductsTest(Batch4Case):
    def test_list_is_scoped_and_counted(self):
        self.as_user(self.dev)
        data = self.get(PRODUCTS)
        self.assertEqual([p["id"] for p in data["results"]], [self.aum.pk])
        self.assertEqual(data["summary"], {"products": 1, "open_errors": 1, "open_tickets": 2, "attention": 1})
        row = data["results"][0]
        self.assertEqual((row["key"], row["open_errors"], row["open_tickets"], row["health"], row["errors_this_week"]),
                         ("AUM", 1, 2, "critical", 2))
        self.assertEqual(len(row["daily_errors"]), 7)

    def test_search_and_sort(self):
        self.as_user(self.ann)
        self.assertEqual([p["name"] for p in self.get(PRODUCTS + "?sort=-name")["results"]], ["Zephyr", "Aurora"])
        self.assertEqual([p["name"] for p in self.get(PRODUCTS + "?q=zeph&sort=nonsense")["results"]], ["Zephyr"])
        ProductVersion.objects.create(company=self.acme, product=self.zep, version_string="2.0")
        self.assertEqual(self.get(PRODUCTS + "?sort=-versions")["results"][0]["name"], "Zephyr")

    def test_detail_never_sends_secrets(self):
        self.aum.discord_webhook_url = "https://discord.com/api/webhooks/1/hushhush"
        self.aum.save()
        APIKey.create_key(self.aum, name="live-key")
        ProductVersion.objects.create(company=self.acme, product=self.aum, version_string="1.2", is_current=True)
        self.as_user(self.ann)
        r = self.c.get(f"{PRODUCTS}{self.aum.pk}/")
        self.assertEqual(r.status_code, 200, r.content[:300])
        data = r.json()
        self.assertEqual((data["open_errors"], data["open_tickets"], data["versions"][0]["version"]), (1, 2, "1.2"))
        self.assertEqual(self.get(PRODUCTS)["results"][0]["version_count"], 1)
        for secret in (b"hushhush", b"live-key", b"key_hash", b"server_path"):
            self.assertNotIn(secret, r.content)


class ErrorReadTest(Batch4Case):
    def ids(self, query=""):
        return [g["id"] for g in self.get(ERRORS + query)["results"]]

    def html_ids(self, query=""):
        r = self.client.get("/errors/" + query, HTTP_HX_REQUEST="true")
        self.assertEqual(r.status_code, 200, (query, r.content[:200]))
        return [g.pk for g in r.context["page"]]

    def test_list_scope_counts_and_filters(self):
        self.as_user(self.dev)
        data = self.get(ERRORS)
        self.assertEqual(sorted(g["id"] for g in data["results"]), self.same(self.boom, self.meh))
        self.assertEqual((data["count"], data["open_count"], data["regressed_count"]), (2, 1, 0))
        self.assertEqual(self.ids("?status=resolved"), [self.meh.pk])
        self.assertEqual(self.ids("?severity=critical"), [self.boom.pk])
        self.assertEqual(self.ids("?q=checkout"), [self.boom.pk])
        for wrong in ("?product=abc", "?product=99999999999999999999", "?status=nope", f"?product={self.zep.pk}"):
            self.assertEqual(self.ids(wrong), [], wrong)

    def test_severity_sorts_by_rank_and_matches_the_html_page(self):
        self.as_user(self.ann)
        self.client.force_login(self.ann)
        session = self.client.session
        session["active_company_id"] = self.acme.pk
        session.save()
        self.assertEqual(self.ids("?sort=severity"), [self.boom.pk, self.zerr.pk, self.meh.pk])
        for query in ("?sort=severity", "?sort=-severity", "?sort=title", "?status=open", "?product=abc"):
            self.assertEqual(self.ids(query), self.html_ids(query), query)
        r = self.client.get(f"/products/{self.aum.pk}/errors/?sort=severity&product=abc")
        self.assertEqual([g.pk for g in r.context["page"]], [self.boom.pk, self.meh.pk])

    def test_regressed_filter(self):
        ErrorGroup.objects.filter(pk=self.boom.pk).update(regression_count=2)
        self.as_user(self.ann)
        data = self.get(ERRORS + "?regressed=1")
        self.assertEqual(([g["id"] for g in data["results"]], data["regressed_count"]), ([self.boom.pk], 1))
        self.assertTrue(data["results"][0]["is_regression"])

    def test_detail_marks_read_and_hides_raw_payloads(self):
        self.secret.linked_error_group = self.boom  # a ticket dev cannot open must not show
        self.secret.save()
        self.export.linked_error_group = self.boom
        self.export.save()
        self.as_user(self.dev)
        self.assertTrue(self.get(ERRORS)["results"][0]["is_unread"])
        self.assertFalse(ReadMark.objects.exists())
        data = self.get(f"{ERRORS}{self.boom.pk}/")
        self.assertEqual([t["id"] for t in data["linked_tickets"]], [self.export.pk])
        self.assertEqual(len(data["daily"]), 30)
        self.assertTrue(ReadMark.objects.filter(user=self.dev, kind="error", object_id=self.boom.pk).exists())
        r = self.c.get(f"{ERRORS}{self.boom.pk}/occurrences/")
        self.assertEqual(r.json()["results"][0]["stacktrace"], "trace of Boom in checkout")
        self.assertNotIn(b"do-not-show", r.content)
        self.assertNotIn(b"password", r.content)

    def test_meta_lists_the_error_and_notification_choices(self):
        self.as_user(self.dev)
        data = self.get(BASE + "meta/")
        self.assertEqual([o["value"] for o in data["error_statuses"]], ["open", "investigating", "resolved", "ignored"])
        self.assertEqual(data["error_severities"][0]["value"], "critical")
        self.assertIn("assigned", [o["value"] for o in data["notification_kinds"]])


class ErrorWriteTest(Batch4Case):
    def events(self, g):
        return list(ActivityLog.objects.filter(target_content_type="error", target_object_id=g.pk)
                    .order_by("id").values_list("event_type", flat=True))

    def test_status_resolve_and_ignore_log_once(self):
        self.as_user(self.dev)
        url = f"{ERRORS}{self.boom.pk}/"
        self.assertEqual(self.write(url + "status/", {"status": "investigating"})["status"], "investigating")
        self.write(url + "status/", {"status": "investigating"})
        self.assertEqual(self.write(url + "resolve/")["status"], "resolved")
        self.write(url + "resolve/")
        self.assertEqual(self.write(url + "ignore/")["status"], "ignored")
        self.write(url + "ignore/")
        self.assertEqual(self.events(self.boom), ["error_status_changed", "error_resolved", "error_ignored"])

    def test_bad_status(self):
        self.as_user(self.dev)
        for bad in ({"status": "nope"}, {"status": ["open"]}, {}, []):
            self.assertError(self.post(f"{ERRORS}{self.boom.pk}/status/", bad), 400, "invalid_status")
        self.assertEqual(self.events(self.boom), [])

    def test_convert_to_ticket(self):
        self.as_user(self.dev)
        data = self.write(f"{ERRORS}{self.boom.pk}/convert-to-ticket/", status=201)
        t = Ticket.objects.get(pk=data["id"])
        self.assertEqual((t.title, t.priority, t.product, t.linked_error_group, t.created_by),
                         ("Error: Boom in checkout", "high", self.aum, self.boom, self.dev))
        self.assertTrue(ActivityLog.objects.filter(event_type="ticket_created", target_object_id=t.pk).exists())
        self.assertEqual(self.c.get(detail(t)).json()["linked_error_group"], {"id": self.boom.pk})

    def test_a_very_long_title_still_converts(self):
        ErrorGroup.objects.filter(pk=self.boom.pk).update(title="x" * 500)
        self.as_user(self.dev)
        data = self.write(f"{ERRORS}{self.boom.pk}/convert-to-ticket/", status=201)
        self.assertEqual(len(data["title"]), 500)

    def test_only_owners_and_admins_delete(self):
        self.as_user(self.dev)
        self.assertError(self.c.delete(f"{ERRORS}{self.boom.pk}/", HTTP_X_CSRFTOKEN=self.token()), 403, "forbidden")
        self.as_user(self.admin)
        pk = self.boom.pk
        self.assertEqual(self.c.delete(f"{ERRORS}{pk}/", HTTP_X_CSRFTOKEN=self.token()).status_code, 204)
        self.assertFalse(ErrorGroup.objects.filter(pk=pk).exists())
        self.assertTrue(ActivityLog.objects.filter(event_type="error_deleted", target_object_id=pk).exists())


class SearchTest(Batch4Case):
    def groups(self, q):
        return {g["kind"]: g["items"] for g in self.get(SEARCH + q)["groups"]}

    def test_results_carry_ids_and_follow_access(self):
        self.as_user(self.dev)
        found = self.groups("?q=boom")
        self.assertEqual([i["id"] for i in found["errors"]], [self.boom.pk])
        self.assertEqual(self.groups("?q=zephyr").get("errors"), None)
        self.assertEqual(self.groups("?q=zephyr").get("products"), None)
        self.assertEqual([i["id"] for i in self.groups("?q=aurora")["products"]], [self.aum.pk])
        self.assertNotIn("people", self.groups("?q=ann"))

    def test_people_for_admins_and_pages_have_no_id(self):
        self.as_user(self.ann)
        self.assertEqual([i["id"] for i in self.groups("?q=vic")["people"]], [self.viewer.pk])
        self.assertIsNone(self.groups("")["pages"][0]["id"])


class NotificationsTest(Batch4Case):
    def note(self, user, title="Hello", company=None, **kw):
        return Notification.objects.create(company=company or self.acme, user=user, title=title, **kw)

    def test_only_mine_in_this_company_with_filters(self):
        a = self.note(self.dev, "a", kind="assigned", url="/tickets/1/", actor=self.ann)
        b = self.note(self.dev, "b", kind="mention")
        self.note(self.ann, "not yours")
        self.note(self.dev, "other company", company=self.beta)
        self.as_user(self.dev)
        data = self.get(NOTES)
        self.assertEqual(([n["id"] for n in data["results"]], data["count"], data["unread"]), ([b.pk, a.pk], 2, 2))
        self.assertEqual(data["results"][1]["url"], "/tickets/1/")
        self.assertEqual(data["results"][1]["actor"], "Ann Lee")
        self.assertEqual([n["id"] for n in self.get(NOTES + "?kind=assigned")["results"]], [a.pk])
        self.assertEqual(self.get(NOTES + "?kind=nope")["count"], 0)
        self.assertEqual(self.write(f"{NOTES}{a.pk}/read/"), {"unread": 1})
        self.assertEqual([n["id"] for n in self.get(NOTES + "?filter=unread")["results"]], [b.pk])
        self.assertEqual(self.write(NOTES + "read-all/"), {"unread": 0})
        self.assertEqual(Notification.objects.filter(read_at__isnull=True).count(), 2)

    def test_someone_elses_is_404(self):
        theirs = self.note(self.ann)
        self.as_user(self.dev)
        for pk in (theirs.pk, 10**22):
            self.assertError(self.post(f"{NOTES}{pk}/read/"), 404, "not_found")
        self.assertIsNone(Notification.objects.get(pk=theirs.pk).read_at)
