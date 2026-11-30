"""Team, profile, to-dos and reports. Reuses the ticket tests' company, people and products."""
import io
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from openpyxl import load_workbook

from apps.accounts.models import ExternalAccessToken, Membership
from apps.dashboards.models import ActivityLog, Todo
from apps.dsr.models import DSREntry
from apps.webapi.tests.test_session import BASE, PW
from apps.webapi.tests.test_tickets import TicketCase

TEAM, PROFILE, TODOS, REPORTS = (BASE + p for p in ("team/", "profile/", "todos/", "reports/"))


class Batch5Case(TicketCase):
    def mid(self, user, company=None):
        return Membership.objects.get(user=user, company=company or self.acme).pk

    def get(self, url, status=200):
        r = self.c.get(url)
        self.assertEqual(r.status_code, status, (url, r.content[:300]))
        return r.json()

    def write(self, url, data=None, status=200):
        r = self.post(url, data)
        self.assertEqual(r.status_code, status, (url, r.content[:300]))
        return r.json() if r.content else None

    def patch(self, url, data):
        return self.c.patch(url, data, format="json", HTTP_X_CSRFTOKEN=self.token())

    def delete(self, url):
        return self.c.delete(url, HTTP_X_CSRFTOKEN=self.token())

    def html_as(self, user):
        self.client.force_login(user)
        session = self.client.session
        session["active_company_id"] = self.acme.pk
        session.save()

    def events(self, name):
        return ActivityLog.objects.filter(company=self.acme, event_type=name).count()


class GateTest(Batch5Case):
    def reads(self):
        return [TEAM, f"{TEAM}{self.mid(self.dev)}/", PROFILE, PROFILE + "notifications/", PROFILE + "apps/",
                TODOS, REPORTS, REPORTS + "ticket-register/"]

    def test_signed_out_and_no_company(self):
        urls = self.reads()
        for url in urls:
            self.assertError(self.c.get(url), 401, "not_authenticated")
        self.c.force_login(get_user_model().objects.create_user("root", "", PW, is_staff=True))
        for url in urls:
            self.assertError(self.c.get(url), 403, "no_company")

    def test_writes_need_the_csrf_token(self):
        self.as_user(self.ann)
        for url in (TEAM, TODOS, TODOS + "clear-done/"):
            self.assertError(self.post(url, {}, token=None), 403, "csrf_failed")


class TeamTest(Batch5Case):
    def row(self, data, user):
        return next(r for r in data["results"] if r["user_id"] == user.pk)

    def test_list_filters_sort_and_private_fields(self):
        self.dev.discord_id = "123456"
        self.dev.save()
        self.as_user(self.ann)
        data = self.get(TEAM)
        self.assertEqual((data["count"], data["role_counts"]["owner"], data["role_counts"]["viewer"]), (5, 1, 1))
        self.assertEqual([r["role"] for r in data["results"]], ["owner", "admin", "developer", "support", "viewer"])
        self.assertEqual(self.row(data, self.dev)["email"], "dev@example.com")
        self.assertEqual([r["user_id"] for r in self.get(TEAM + "?q=dev@example")["results"]], [self.dev.pk])
        self.assertEqual([r["role"] for r in self.get(TEAM + "?role=support")["results"]], ["support"])
        self.assertEqual(self.get(TEAM + "?role=nope")["count"], 0)

        self.as_user(self.viewer)
        data = self.get(TEAM)
        other = self.row(data, self.dev)
        self.assertEqual((other["email"], other["discord_id"], other["can_edit"], other["can_remove"]),
                         (None, None, False, False))
        self.assertEqual(self.get(TEAM + "?q=dev@example")["count"], 0)  # no guessing addresses by search

    def test_member_page_shows_only_tickets_the_viewer_can_open(self):
        self.secret.assignees.add(self.dev)
        self.as_user(self.viewer)  # Zephyr only
        data = self.get(f"{TEAM}{self.mid(self.dev)}/")
        self.assertEqual(([t["id"] for t in data["tickets"]], data["open_count"], data["member"]["email"]),
                         ([self.secret.pk], 1, None))
        for pk in (self.mid(self.stranger, self.other), 999999, 10**22):
            self.assertError(self.c.get(f"{TEAM}{pk}/"), 404, "not_found")

    def test_only_owners_and_admins_change_the_team(self):
        for user in (self.dev, self.viewer, self.support):
            self.as_user(user)
            self.assertError(self.post(TEAM, {"username": "new1"}), 403, "forbidden")
            self.assertError(self.patch(f"{TEAM}{self.mid(self.viewer)}/", {"role": "admin"}), 403, "forbidden")
            self.assertError(self.delete(f"{TEAM}{self.mid(self.admin)}/"), 403, "forbidden")
        self.assertEqual(Membership.objects.filter(company=self.acme).count(), 5)

    def test_add_member(self):
        self.as_user(self.admin)
        body = {"username": "newbie", "email": "New@Example.com", "password": "a-long-pass-1", "role": "developer"}
        data = self.write(TEAM, body, status=201)
        self.assertEqual((data["username"], data["role"], data["email"]), ("newbie", "developer", "new@example.com"))
        self.assertTrue(get_user_model().objects.get(username="newbie").check_password("a-long-pass-1"))
        self.assertNotIn("a-long-pass-1", str(data))
        self.assertEqual(self.events("member_joined"), 1)
        r = self.post(TEAM, {**body, "role": "owner"})
        self.assertError(r, 400, "invalid")
        self.assertEqual(sorted(r.json()["fields"]), ["email", "role", "username"])

    def test_edit_member_changes_only_what_is_sent(self):
        self.dev.discord_id = "99"
        self.dev.save()
        Membership.objects.filter(pk=self.mid(self.dev)).update(is_leave_approver=True)
        self.as_user(self.admin)
        r = self.patch(f"{TEAM}{self.mid(self.dev)}/", {"role": "support"})
        self.assertEqual(r.status_code, 200, r.content)
        m = Membership.objects.get(pk=self.mid(self.dev))
        self.dev.refresh_from_db()
        self.assertEqual((m.role, m.is_leave_approver, self.dev.first_name, self.dev.discord_id, self.dev.email),
                         ("support", True, "Dev", "99", "dev@example.com"))
        self.assertEqual(self.events("member_role_changed"), 1)
        self.assertEqual(self.patch(f"{TEAM}{m.pk}/", {"late_exempt": True}).json()["late_exempt"], True)
        self.assertEqual(self.events("member_role_changed"), 1)
        self.assertError(self.patch(f"{TEAM}{m.pk}/", {"email": "ann@example.com"}), 400, "invalid")
        self.assertError(self.patch(f"{TEAM}{m.pk}/", {"role": "owner"}), 400, "invalid")
        self.assertError(self.patch(f"{TEAM}{self.mid(self.stranger, self.other)}/", {"role": "admin"}), 404, "not_found")

    def test_the_owner_cannot_be_edited_by_anyone_here(self):
        for user in (self.admin, self.ann):
            self.as_user(user)
            r = self.patch(f"{TEAM}{self.mid(self.ann)}/", {"role": "viewer", "email": "taken@over.com"})
            self.assertError(r, 403, "forbidden")
        self.html_as(self.admin)
        self.client.post(f"/team/{self.mid(self.ann)}/edit/", {"email": "taken@over.com", "role": "viewer"})
        self.ann.refresh_from_db()
        self.assertEqual((Membership.objects.get(pk=self.mid(self.ann)).role, self.ann.email), ("owner", "ann@example.com"))

    def test_remove_member_winds_them_down(self):
        self.as_user(self.admin)
        self.assertError(self.delete(f"{TEAM}{self.mid(self.ann)}/"), 403, "forbidden")
        self.assertError(self.delete(f"{TEAM}{self.mid(self.admin)}/"), 403, "forbidden")
        self.assertError(self.delete(f"{TEAM}{self.mid(self.stranger, self.other)}/"), 404, "not_found")
        pk = self.mid(self.dev)
        self.assertEqual(self.delete(f"{TEAM}{pk}/").status_code, 204)
        self.assertFalse(Membership.objects.filter(pk=pk).exists())
        self.export.refresh_from_db()
        self.assertEqual((list(self.export.assignees.all()), self.export.former_assignees), ([], "Dev One"))
        self.assertEqual(self.events("member_removed"), 1)


class ProfileTest(Batch5Case):
    def test_read_and_change_own_profile(self):
        self.as_user(self.dev)
        data = self.get(PROFILE)
        stats = {s["label"]: s["value"] for s in data["stats"]}
        self.assertEqual((data["username"], data["email"], data["role"], stats["Open tickets"]),
                         ("dev", "dev@example.com", "developer", "2"))
        r = self.patch(PROFILE, {"first_name": "Devi", "discord_id": "42"})
        self.assertEqual(r.status_code, 200, r.content)
        self.dev.refresh_from_db()
        self.assertEqual((self.dev.first_name, self.dev.last_name, self.dev.email, self.dev.discord_id),
                         ("Devi", "One", "dev@example.com", "42"))
        self.assertEqual(self.events("profile_updated"), 1)
        self.patch(PROFILE, {"first_name": "Devi"})
        self.assertEqual(self.events("profile_updated"), 1)
        self.patch(PROFILE, {"username": "root", "is_staff": True})
        self.dev.refresh_from_db()
        self.assertEqual((self.dev.username, self.dev.is_staff), ("dev", False))

    def test_nobody_can_take_another_persons_email(self):
        self.as_user(self.dev)
        for taken in ("ann@example.com", "ANN@example.com"):
            r = self.patch(PROFILE, {"email": taken})
            self.assertError(r, 400, "invalid")
            self.assertIn("email", r.json()["fields"])
        self.html_as(self.dev)
        self.client.post("/profile/", {"email": "ann@example.com"})
        self.dev.refresh_from_db()
        self.assertEqual(self.dev.email, "dev@example.com")

    def test_an_old_shared_address_does_not_block_other_changes(self):
        get_user_model().objects.filter(pk=self.dev.pk).update(email="ann@example.com")
        self.as_user(self.dev)
        self.assertEqual(self.patch(PROFILE, {"first_name": "Still ok"}).status_code, 200)

    def test_notification_switches(self):
        self.as_user(self.dev)
        kinds = {k["kind"]: k for k in self.get(PROFILE + "notifications/")["kinds"]}
        self.assertTrue(kinds["comment"]["enabled"])
        self.assertTrue(kinds["system"]["locked"])
        data = self.write(PROFILE + "notifications/", {"kind": "comment", "enabled": False})
        self.assertFalse(next(k for k in data["kinds"] if k["kind"] == "comment")["enabled"])
        for bad in ("system", "nope"):
            self.assertError(self.post(PROFILE + "notifications/", {"kind": bad, "enabled": False}), 400, "invalid")

    def test_connected_apps_are_only_mine(self):
        mine, raw = ExternalAccessToken.create_token(self.dev, client_id="serop")
        theirs, _ = ExternalAccessToken.create_token(self.ann, client_id="serop")
        self.as_user(self.dev)
        r = self.c.get(PROFILE + "apps/")
        self.assertEqual([t["id"] for t in r.json()["apps"]], [mine.pk])
        self.assertNotIn(mine.token_hash.encode(), r.content)
        self.assertError(self.delete(f"{PROFILE}apps/{theirs.pk}/"), 404, "not_found")
        self.assertError(self.delete(f"{PROFILE}apps/{10**22}/"), 404, "not_found")
        self.assertEqual(self.delete(f"{PROFILE}apps/{mine.pk}/").status_code, 204)
        self.assertIsNone(ExternalAccessToken.validate(raw))
        theirs.refresh_from_db()
        self.assertIsNone(theirs.revoked_at)


class TodoTest(Batch5Case):
    def test_create_finish_reopen_and_the_dsr_row(self):
        self.as_user(self.dev)
        data = self.write(TODOS, {"text": "  Write docs  ", "priority": 3, "due": "2026-12-01"}, status=201)
        self.assertEqual((data["text"], data["priority"], data["due"], data["done"]),
                         ("Write docs", 3, "2026-12-01", False))
        url = f"{TODOS}{data['id']}/done/"
        done = self.write(url, {"done": True, "hours": "1h 30m"})
        self.assertEqual((done["done"], done["hours_spent"]), (True, "1.50"))
        self.write(url, {"done": True})  # a repeat keeps the time and adds no second row
        rows = DSREntry.objects.filter(user=self.dev, source="todo")
        self.assertEqual([str(r.hours_spent) for r in rows], ["1.50"])
        self.assertIsNone(self.write(url, {"done": False})["hours_spent"])
        self.assertFalse(rows.all().exists())  # .all(): the line above already loaded `rows`

    def test_bad_input(self):
        self.as_user(self.dev)
        for bad in ({"text": "   "}, {"text": "x" * 301}, {"text": "x", "priority": 9}, {"text": "x", "due": "soon"}):
            self.assertError(self.post(TODOS, bad), 400, "invalid")
        todo = Todo.objects.create(user=self.dev, company=self.acme, text="t")
        for hours in ("100000", "25", "-1", "lots"):
            self.assertError(self.post(f"{TODOS}{todo.pk}/done/", {"done": True, "hours": hours}), 400, "invalid")
        todo.refresh_from_db()
        self.assertFalse(todo.done)

    def test_the_html_page_ignores_impossible_hours(self):
        todo = Todo.objects.create(user=self.dev, company=self.acme, text="t")
        self.html_as(self.dev)
        self.assertEqual(self.client.post(f"/dashboards/todos/{todo.pk}/toggle/", {"hours": "100000"}).status_code, 200)
        self.assertEqual(self.client.get("/dashboards/todos/", HTTP_HX_REQUEST="true").status_code, 200)
        todo.refresh_from_db()
        self.assertEqual((todo.done, todo.hours_spent), (True, None))

    def test_todos_are_private_even_from_the_owner(self):
        theirs = Todo.objects.create(user=self.dev, company=self.acme, text="private")
        Todo.objects.create(user=self.dev, company=self.acme, text="done one", done=True)
        Todo.objects.create(user=self.ann, company=self.acme, text="mine done", done=True)
        self.as_user(self.ann)
        self.assertEqual([t["text"] for t in self.get(TODOS)["todos"]], ["mine done"])
        for pk in (theirs.pk, 10**22):
            self.assertError(self.post(f"{TODOS}{pk}/done/", {"done": True}), 404, "not_found")
            self.assertError(self.delete(f"{TODOS}{pk}/"), 404, "not_found")
        self.assertEqual(self.write(TODOS + "clear-done/"), {"deleted": 1})
        self.assertEqual(Todo.objects.filter(user=self.dev).count(), 2)

    def test_order_and_delete(self):
        self.as_user(self.dev)
        late = Todo.objects.create(user=self.dev, company=self.acme, text="late", priority=1,
                                   due=timezone.localdate() - timedelta(days=1))
        high = Todo.objects.create(user=self.dev, company=self.acme, text="high", priority=3)
        data = self.get(TODOS)["todos"]
        self.assertEqual([t["id"] for t in data], [late.pk, high.pk])
        self.assertEqual([t["is_overdue"] for t in data], [True, False])
        self.assertEqual(self.delete(f"{TODOS}{late.pk}/").status_code, 204)
        self.assertFalse(Todo.objects.filter(pk=late.pk).exists())


class ReportTest(Batch5Case):
    def test_owners_and_admins_only(self):
        for user in (self.dev, self.viewer, self.support):
            self.as_user(user)
            for url in (REPORTS, REPORTS + "ticket-register/", REPORTS + "ticket-register/?export=csv",
                        REPORTS + "no-such-report/"):
                self.assertError(self.c.get(url), 403, "forbidden")

    def test_catalogue_and_a_report(self):
        self.as_user(self.admin)
        hub = self.get(REPORTS)
        keys = [r["key"] for r in hub["reports"]]
        self.assertIn("ticket-register", keys)
        self.assertEqual(hub["periods"][0], {"value": "7d", "label": "Last 7 days"})
        data = self.get(REPORTS + "ticket-register/?period=30d")
        self.assertEqual(data["columns"][0], "Ticket")
        self.assertTrue(data["rows"] and all(len(r) == len(data["columns"]) for r in data["rows"]))
        self.assertNotIn("Other company ticket", str(data))
        self.assertEqual([p["name"] for p in data["products"]], ["Aurora", "Zephyr"])
        self.assertError(self.c.get(REPORTS + "no-such-report/"), 404, "not_found")

    def test_every_report_runs(self):
        self.as_user(self.ann)
        for item in self.get(REPORTS)["reports"]:
            data = self.get(f"{REPORTS}{item['key']}/")
            self.assertTrue(all(len(r) == len(data["columns"]) for r in data["rows"]), item["key"])

    def test_downloads(self):
        self.as_user(self.ann)
        r = self.c.get(REPORTS + "ticket-register/?export=csv")
        self.assertEqual((r.status_code, r["Content-Type"].split(";")[0]), (200, "text/csv"))
        self.assertIn("attachment", r["Content-Disposition"])
        r = self.c.get(REPORTS + "ticket-register/?export=xlsx")
        self.assertIn(".xlsx", r["Content-Disposition"])

    def test_excel_never_turns_text_into_a_formula(self):
        self.ticket('=HYPERLINK("http://evil.example","click")', self.aum)
        self.as_user(self.ann)
        r = self.c.get(REPORTS + "ticket-register/?export=xlsx")
        book = load_workbook(io.BytesIO(r.content))
        cells = [c for ws in book for row in ws.iter_rows() for c in row if "HYPERLINK" in str(c.value)]
        self.assertTrue(cells)
        self.assertEqual({c.data_type for c in cells}, {"s"})

    def test_extreme_filters_never_crash(self):
        self.as_user(self.ann)
        for query in ("?start=0001-01-01&end=9999-12-31", "?start=9999-12-31&end=0001-01-01",
                      "?product=" + "9" * 30 + "&person=" + "9" * 30, "?period=nope"):
            for key in ("ticket-register", "audit-log"):
                self.get(f"{REPORTS}{key}/{query}")
        self.html_as(self.ann)
        self.assertEqual(self.client.get("/reports/audit-log/?start=0001-01-01&end=9999-12-31").status_code, 200)
