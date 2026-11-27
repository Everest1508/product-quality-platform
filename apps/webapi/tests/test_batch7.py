from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from apps.attendance.models import weekly_off_for
from apps.dsr.models import DSREntry
from apps.expenses.models import Expense, ExpenseComment
from apps.leave.models import LeavePolicy, LeaveRequest
from apps.notifications.models import Notification
from apps.payroll.models import PayrollRun
from apps.webapi.tests.test_batch6 import Batch6Case
from apps.webapi.tests.test_session import BASE

DSR, LEAVE, EXPENSES = BASE + "dsr/", BASE + "leave/", BASE + "expenses/"


class Batch7Case(Batch6Case):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.casual = LeavePolicy.objects.create(company=self.acme, name="Casual", max_days_per_year=12)

    def workday(self, after=1):
        """The `after`th working day from today on."""
        off, day, found = weekly_off_for(self.acme), self.today, 0
        while True:
            if day.weekday() not in off:
                found += 1
                if found == after:
                    return day
            day += timedelta(days=1)

    def entry(self, user, day=None, **kw):
        return DSREntry.objects.create(company=self.acme, user=user, date=day or self.today,
                                       **{"task_name": "Work", "hours_spent": Decimal("1.00"), "is_auto_logged": False, **kw})

    def leave(self, user, start, **kw):
        return LeaveRequest.objects.create(company=self.acme, user=user, policy=self.casual, start_date=start,
                                           **{"end_date": start, "days": Decimal(1), "paid_days": Decimal(1),
                                              "unpaid_days": Decimal(0), **kw})

    def expense(self, **kw):
        return Expense.objects.create(company=self.acme, **{"amount_paise": 12345, "date": self.today,
                                                           "category": "tea", "paid_by": self.dev,
                                                           "created_by": self.ann, **kw})


class GateTest7(Batch7Case):
    def test_signed_out_and_csrf(self):
        self.c.logout()
        for url in (DSR, DSR + "log/", LEAVE, LEAVE + "calendar/", EXPENSES, EXPENSES + "export/"):
            self.assertEqual(self.c.get(url).status_code, 401, url)
        self.as_user(self.ann)
        for url in (DSR, LEAVE, LEAVE + "preview/", EXPENSES, EXPENSES + "salary-all/"):
            self.assertEqual(self.c.post(url, {}, content_type="application/json").status_code, 403, url)

    def test_who_may_open_what(self):
        row = self.expense()
        for user in (self.dev, self.viewer, self.support):
            self.as_user(user)
            for url in (EXPENSES, EXPENSES + f"{row.pk}/", EXPENSES + "export/", LEAVE + "approvals/", LEAVE + "policies/"):
                self.assertEqual(self.get(url).status_code, 403, url)
            self.assertEqual(self.write(f"{EXPENSES}{row.pk}/repaid/", {"repaid": True}).status_code, 403)
            self.assertEqual(self.write(f"{LEAVE}999/approve/", {}).status_code, 403)
            self.assertEqual(self.write(LEAVE + "policies/", {"name": "x"}).status_code, 403)
        self.assertIsNone(Expense.objects.get().repaid_on)


class DsrTest(Batch7Case):
    def test_own_sheet_add_edit_delete(self):
        self.as_user(self.dev)
        made = self.ok(self.write(DSR, {"task_name": "Build", "hours": "1h 30m", "product": self.aum.pk}), 201)
        self.assertEqual((made["hours_spent"], made["product"]["name"], made["category"]), ("1.50", "Aurora", "ticket"))
        url = f"{DSR}{made['id']}/"
        self.assertEqual(self.ok(self.patch(url, {"notes": "n"}))["hours_spent"], "1.50")
        sheet = self.ok(self.get(DSR))
        self.assertEqual((sheet["total_hours"], sheet["can_edit"], sheet["team"], len(sheet["entries"])), ("1.50", True, [], 1))
        self.assertEqual(self.delete(url).status_code, 204)
        self.assertTrue(self.events("dsr_entry_added") and self.events("dsr_entry_updated") and self.events("dsr_entry_deleted"))

    def test_bad_input_is_a_field_error(self):
        self.as_user(self.dev)
        for field, body in (("task_name", {"task_name": " "}), ("hours", {"task_name": "a", "hours": "9" * 40}),
                            ("hours", {"task_name": "a", "hours": "25"}), ("hours", {"task_name": "a", "hours": "lots"}),
                            ("product", {"task_name": "a", "product": self.zep.pk}),
                            ("date", {"task_name": "a", "date": "nope"})):
            self.assertIn(field, self.ok(self.write(DSR, body), 400)["fields"], body)
        self.assertFalse(DSREntry.objects.exists())

    def test_others_sheets_and_closed_days(self):
        theirs, old = self.entry(self.viewer), self.entry(self.dev, day=self.today - timedelta(days=1))
        self.as_user(self.dev)
        self.assertEqual(self.get(f"{DSR}?user_id={self.viewer.pk}").status_code, 403)
        self.assertEqual(self.get(f"{DSR}log/?user_id=all").status_code, 403)
        self.assertEqual(self.write(DSR, {"task_name": "a", "user_id": self.viewer.pk}).status_code, 403)
        self.assertEqual(self.patch(f"{DSR}{theirs.pk}/", {"notes": "x"}).status_code, 404)
        self.assertEqual(self.delete(f"{DSR}{theirs.pk}/").status_code, 404)
        self.assertEqual(self.delete(f"{DSR}{old.pk}/").status_code, 403)
        self.assertEqual(self.write(DSR, {"task_name": "a", "date": str(self.today - timedelta(days=1))}).status_code, 403)
        self.as_user(self.admin)
        sheet = self.ok(self.get(f"{DSR}?user_id={self.viewer.pk}"))
        self.assertEqual(([e["id"] for e in sheet["entries"]], bool(sheet["team"])), ([theirs.pk], True))
        self.ok(self.patch(f"{DSR}{old.pk}/", {"notes": "fixed"}))
        tomorrow = str(self.today + timedelta(days=1))
        self.assertEqual(self.write(DSR, {"task_name": "a", "date": tomorrow}).status_code, 403)
        for junk in ("abc", "9" * 30, str(self.stranger.pk)):
            self.assertEqual(self.get(f"{DSR}?user_id={junk}").status_code, 404, junk)
        log = self.ok(self.get(f"{DSR}log/?user_id=all"))
        self.assertEqual((log["count"], [d["date"] for d in log["days"]]),
                         (2, [str(self.today), str(self.today - timedelta(days=1))]))
        r = self.get(f"{DSR}log/?user_id=all&export=csv")
        self.assertEqual((r.status_code, r["Content-Type"][:8]), (200, "text/csv"))

    def test_suggestions(self):
        self.export.status = "in_progress"
        self.export.save()
        self.as_user(self.dev)
        rows = self.ok(self.get(DSR + "suggestions/"))["suggestions"]
        self.assertIn(self.export.pk, [r["ticket_id"] for r in rows])
        self.assertIn("hours", self.ok(self.write(DSR + "suggestions/add/", {"ticket_id": self.export.pk, "hours": "9" * 40}), 400)["fields"])
        self.assertIn("ticket_id", self.ok(self.write(DSR + "suggestions/add/", {"ticket_id": self.secret.pk, "hours": "1"}), 400)["fields"])
        made = self.ok(self.write(DSR + "suggestions/add/", {"ticket_id": self.export.pk, "hours": "45m"}), 201)
        self.assertEqual((made["ticket"]["key"], made["hours_spent"]), (self.export.key, "0.75"))
        self.assertIn("added", self.ok(self.write(DSR + "suggestions/add-all/", {})))

    def test_extreme_dates_do_not_crash(self):
        page = self.html_as(self.dev)
        self.as_user(self.dev)
        for query in ("?date=0001-01-01", "?date=9999-12-31"):
            for url in ("/dsr/day/" + query, "/dsr/" + query, DSR + query, DSR + "log/" + query, DSR + "suggestions/" + query):
                client = self.c if url.startswith(BASE) else page
                self.assertEqual(client.get(url).status_code, 200, url)
        for url in ("/dsr/?to=0001-01-01", "/dsr/?from=0001-01-01&to=0001-01-02", DSR + "log/?from=0001-01-01&to=9999-12-31"):
            self.assertEqual((self.c if url.startswith(BASE) else page).get(url).status_code, 200, url)

    def test_website_rejects_junk_without_crashing(self):
        page = self.html_as(self.dev)
        response = page.post("/dsr/add/", {"task_name": "x", "category": "other", "status": "completed", "hours_spent": "9" * 40})
        self.assertLess(response.status_code, 400)
        self.assertFalse(DSREntry.objects.exists())
        self.assertEqual(self.html_as(self.admin).get("/dsr/day/?user_id=abc").status_code, 404)


class LeaveTest(Batch7Case):
    def apply_body(self, **kw):
        day = str(self.workday(2))
        return {"policy_id": self.casual.pk, "start_date": day, "end_date": day, **kw}

    def test_preview_apply_cancel(self):
        self.as_user(self.dev)
        preview = self.ok(self.write(LEAVE + "preview/", self.apply_body()))
        self.assertEqual((preview["days"], preview["paid"], preview["unpaid"]), ("1.0", "1.0", "0.0"))
        self.assertFalse(LeaveRequest.objects.exists())
        made = self.ok(self.write(LEAVE, self.apply_body(reason=" Trip ")), 201)
        self.assertEqual((made["status"], made["reason"]), ("pending", "Trip"))
        self.assertTrue(Notification.objects.filter(user=self.admin, kind="leave_request").exists())
        self.assertEqual(self.write(LEAVE, self.apply_body()).status_code, 400)  # overlaps
        mine = self.ok(self.get(LEAVE))
        self.assertEqual(([r["id"] for r in mine["requests"]], mine["balances"][0]["pending"], mine["can_approve"]),
                         ([made["id"]], "1.0", False))
        url = f"{LEAVE}{made['id']}/cancel/"
        self.as_user(self.viewer)
        self.assertEqual(self.write(url, {}).status_code, 404)
        self.as_user(self.dev)
        self.assertEqual(self.ok(self.write(url, {}))["status"], "cancelled")
        self.assertEqual(self.write(url, {}).status_code, 409)

    def test_website_and_api_split_the_same_request_alike(self):
        self.casual.max_consecutive_days = 1
        self.casual.save()
        body = {"policy_id": self.casual.pk, "start_date": str(self.workday(2)), "end_date": str(self.workday(4))}
        self.html_as(self.dev).post(reverse("leave:apply"), body)
        self.as_user(self.viewer)
        api = self.ok(self.write(LEAVE, body), 201)
        web = LeaveRequest.objects.get(user=self.dev)
        self.assertEqual((api["paid_days"], api["unpaid_days"]), (f"{web.paid_days:.1f}", f"{web.unpaid_days:.1f}"))
        self.assertEqual(api["paid_days"], "1.0")

    def test_approve_and_reject(self):
        first, second = self.leave(self.dev, self.workday(2)), self.leave(self.viewer, self.workday(3))
        self.as_user(self.admin)
        queue = self.ok(self.get(LEAVE + "approvals/"))
        self.assertEqual((queue["counts"]["pending"], queue["results"][0]["id"], queue["results"][0]["auto"]["paid"]),
                         (2, first.pk, "1.0"))
        bad = {"split_mode": "manual", "paid_days": "5", "unpaid_days": "0"}
        self.assertEqual(self.write(f"{LEAVE}{first.pk}/approve/", bad).status_code, 400)
        done = self.ok(self.write(f"{LEAVE}{first.pk}/approve/", {"split_mode": "manual", "paid_days": "0", "unpaid_days": "1", "note": "ok"}))
        self.assertEqual((done["status"], done["paid_days"], done["unpaid_days"], done["decision_note"]),
                         ("approved", "0.0", "1.0", "ok"))
        self.assertEqual(self.write(f"{LEAVE}{first.pk}/reject/", {}).status_code, 409)
        self.assertEqual(self.ok(self.write(f"{LEAVE}{second.pk}/reject/", {"note": "busy"}))["status"], "rejected")
        self.assertEqual(Notification.objects.filter(kind="leave_decision").count(), 2)
        foreign = LeaveRequest.objects.create(company=self.other, user=self.stranger, policy=LeavePolicy.objects.create(company=self.other, name="F"),
                                              start_date=self.today, end_date=self.today, days=1)
        for pk in (foreign.pk, 10**22):
            self.assertEqual(self.write(f"{LEAVE}{pk}/approve/", {}).status_code, 404)

    def test_a_request_whose_date_has_passed_can_still_be_rejected(self):
        api, web = self.leave(self.dev, self.today - timedelta(days=7)), self.leave(self.viewer, self.today - timedelta(days=7))
        self.as_user(self.admin)
        self.assertEqual(self.write(f"{LEAVE}{api.pk}/approve/", {}).status_code, 400)
        self.ok(self.write(f"{LEAVE}{api.pk}/reject/", {"note": "late"}))
        self.html_as(self.admin).post(reverse("leave:decision", args=[web.pk, "reject"]),
                                      {"start_date": str(web.start_date), "end_date": str(web.end_date), "split_mode": "auto"})
        web.refresh_from_db()
        self.assertEqual(web.status, "rejected")

    def test_far_off_dates_are_refused_without_crashing(self):
        self.as_user(self.dev)
        for url in (LEAVE, LEAVE + "preview/"):
            self.assertEqual(self.write(url, self.apply_body(end_date="9999-12-31")).status_code, 400, url)
            self.assertEqual(self.write(url, self.apply_body(start_date="9999-12-30", end_date="9999-12-31")).status_code, 400, url)
        page = self.html_as(self.dev)
        for url in (reverse("leave:apply"), reverse("leave:split_preview")):
            self.assertEqual(page.post(url, self.apply_body(start_date="9999-12-01", end_date="9999-12-31")).status_code, 200, url)
        for query in ("?year=99999", "?year=-1"):
            self.assertEqual(page.get("/leave/" + query).status_code, 200, query)
            self.assertEqual(self.c.get(LEAVE + query).status_code, 200, query)
        self.assertFalse(LeaveRequest.objects.exists())

    def test_calendar_hides_leave_types_from_non_approvers(self):
        self.leave(self.viewer, self.workday(2), status="approved")
        month = self.workday(2).strftime("%Y-%m")
        for user, shown in ((self.dev, ""), (self.admin, "Casual")):
            self.as_user(user)
            data = self.ok(self.get(f"{LEAVE}calendar/?month={month}"))
            entries = [e for week in data["weeks"] for day in week for e in day["entries"]]
            self.assertEqual(([e["policy"] for e in entries], data["show_types"]), ([shown], bool(shown)))
        self.ok(self.get(LEAVE + "calendar/?month=junk"))

    def test_policies(self):
        self.as_user(self.admin)
        made = self.ok(self.write(LEAVE + "policies/", {"name": "Sick", "max_days_per_year": "6"}), 201)
        self.assertEqual((made["max_days_per_year"], made["is_paid"]), ("6.0", True))
        url = f"{LEAVE}policies/{made['id']}/"
        edited = self.ok(self.patch(url, {"color": "green"}))
        self.assertEqual((edited["name"], edited["color"], edited["max_days_per_year"]), ("Sick", "green", "6.0"))
        self.assertIn("name", self.ok(self.write(LEAVE + "policies/", {"name": "Casual"}), 400)["fields"])
        self.assertIn("name", self.ok(self.patch(url, {"name": "casual"}), 400)["fields"])
        self.assertIn("max_consecutive_days", self.ok(self.patch(url, {"max_consecutive_days": "7"}), 400)["fields"])
        page = self.html_as(self.admin)
        response = page.post(reverse("leave:policy_add"), {"name": "Casual", "is_paid": "on"})
        self.assertEqual((response.status_code, LeavePolicy.objects.filter(company=self.acme).count()), (302, 2))


class ExpenseTest(Batch7Case):
    def test_add_edit_flags_comments_delete(self):
        self.as_user(self.admin)
        made = self.ok(self.write(EXPENSES, {"amount": "1,234.50", "paid_by": self.dev.pk, "category": "other", "category_other": "Cake"}), 201)
        self.assertEqual((made["amount"], made["label"], made["date"]), ("1234.50", "Cake", str(self.today)))
        url = f"{EXPENSES}{made['id']}/"
        self.assertEqual(self.ok(self.patch(url, {"note": "for party"}))["amount"], "1234.50")
        self.assertTrue(self.ok(self.write(url + "salary/", {"to_salary": True}))["to_salary"])
        self.ok(self.write(url + "salary/", {"to_salary": True}))
        self.assertEqual(self.events("expense_salary"), 1)
        paid = self.ok(self.write(url + "repaid/", {"repaid": True}))
        self.assertEqual((paid["repaid_on"], paid["to_salary"]), (str(self.today), False))
        self.assertEqual(self.write(url + "salary/", {"to_salary": True}).status_code, 409)
        detail = self.ok(self.write(url + "comments/", {"body": "Receipt?"}), 201)
        comment = detail["comments"][0]
        self.as_user(self.ann)
        self.assertEqual(self.delete(f"{url}comments/{comment['id']}/").status_code, 403)
        self.as_user(self.admin)
        self.assertEqual(self.delete(f"{url}comments/{comment['id']}/").status_code, 204)
        self.assertFalse(ExpenseComment.objects.exists())
        self.assertEqual(self.delete(url).status_code, 204)

    def test_list_filters_salary_all_and_export(self):
        a, b = self.expense(note="=cmd()"), self.expense(paid_by=self.admin, amount_paise=500)
        self.as_user(self.ann)
        data = self.ok(self.get(EXPENSES))
        self.assertEqual((data["count"], data["total"], len(data["by_person"])), (2, "128.45", 2))
        self.assertEqual(self.ok(self.get(f"{EXPENSES}?paid_by={self.dev.pk}"))["count"], 1)
        r = self.get(EXPENSES + "export/")
        self.assertEqual((r.status_code, "'=cmd()" in r.content.decode()), (200, True))
        self.assertEqual(self.ok(self.write(EXPENSES + "salary-all/", {"paid_by": self.dev.pk, "mode": "salary"}))["count"], 1)
        a.refresh_from_db(), b.refresh_from_db()
        self.assertEqual((a.to_salary, b.to_salary), (True, False))

    def test_on_a_payslip_is_frozen_and_other_company_is_missing(self):
        run = PayrollRun.objects.create(company=self.acme, period_start=self.today, period_end=self.today)
        row = self.expense(to_salary=True, paid_in_run=run)
        foreign = Expense.objects.create(company=self.other, amount_paise=1, date=self.today, paid_by=self.stranger, created_by=self.stranger)
        self.as_user(self.ann)
        url = f"{EXPENSES}{row.pk}/"
        self.assertEqual(self.patch(url, {"note": "x"}).status_code, 409)
        self.assertEqual(self.delete(url).status_code, 409)
        for action, body in (("salary/", {"to_salary": False}), ("repaid/", {"repaid": True})):
            self.assertEqual(self.write(url + action, body).status_code, 409)
        for pk in (foreign.pk, 10**22):
            self.assertEqual(self.get(f"{EXPENSES}{pk}/").status_code, 404)

    def test_bad_values_are_refused_without_crashing(self):
        self.as_user(self.ann)
        good = {"amount": "10", "paid_by": self.dev.pk, "category": "tea"}
        for field, extra in (("date", {"date": "0001-01-01"}), ("date", {"date": "9999-12-31"}), ("amount", {"amount": "9" * 40}),
                             ("paid_by", {"paid_by": self.viewer.pk}), ("paid_by", {"paid_by": 10**22})):
            self.assertIn(field, self.ok(self.write(EXPENSES, {**good, **extra}), 400)["fields"], extra)
        page = self.html_as(self.ann)
        page.post("/expenses/", {**good, "date": "0001-01-01"})
        self.assertFalse(Expense.objects.exists())
        queries = ("?month=0000-01", "?month=0001-01", "?month=9999-12", "?paid_by=" + "9" * 30, "?paid_by=%C2%B2")
        for query in queries:
            for url in ("/expenses/", "/expenses/export.csv", EXPENSES, EXPENSES + "export/"):
                client = self.c if url.startswith(BASE) else page
                self.assertEqual(client.get(url + query).status_code, 200, url + query)
        self.assertLess(page.post("/expenses/salary-all/", {"paid_by": "9" * 30}).status_code, 400)
        self.assertEqual(self.write(EXPENSES + "salary-all/", {"paid_by": 10**22, "mode": "salary"}).status_code, 400)

    def test_rows_already_saved_with_bad_dates_do_not_break_the_list(self):
        from datetime import date

        self.expense(date=date(1, 1, 1))
        self.expense(date=date(9999, 12, 31))
        page = self.html_as(self.ann)
        self.as_user(self.ann)
        for url in ("/expenses/", "/expenses/?month=all"):
            self.assertEqual(page.get(url).status_code, 200, url)
        self.assertEqual(self.ok(self.get(EXPENSES + "?month=all"))["count"], 2)
