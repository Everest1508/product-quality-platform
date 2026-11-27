from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Membership
from apps.attendance.models import AttendanceRecord, weekly_off_for
from apps.expenses.models import Expense
from apps.notifications.models import Notification
from apps.payroll import service as payroll
from apps.payroll.models import Holiday, Payslip, PayrollProfile, PayrollRun
from apps.webapi.tests.test_batch6 import Batch6Case
from apps.webapi.tests.test_session import BASE

ATT, PAY = BASE + "attendance/", BASE + "payroll/"


class Batch8Case(Batch6Case):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.yesterday = self.today - timedelta(days=1)
        self.cycle = payroll.last_finished_cycle(self.today)
        self.key = payroll.cycle_key(self.cycle[1])

    def at(self, day, hour, minute=0):
        return timezone.make_aware(datetime.combine(day, time(hour, minute)), timezone.get_current_timezone())

    def record(self, user, day, start=10, end=18):
        return AttendanceRecord.objects.create(company=self.acme, user=user, date=day, check_in=self.at(day, start),
                                               check_out=self.at(day, end) if end else None)

    def salary(self, user, amount=30000, since=date(2026, 1, 1)):
        return PayrollProfile.objects.create(company=self.acme, user=user, monthly_salary=amount,
                                             effective_from=since, is_on_payroll=True)


class GateTest8(Batch8Case):
    def test_signed_out_and_csrf(self):
        self.c.logout()
        for url in (ATT + "me/", ATT + "team/", PAY + "runs/", PAY + "me/"):
            self.assertEqual(self.c.get(url).status_code, 401, url)
        self.as_user(self.ann)
        for url in (ATT + "punch/", ATT + "corrections/", ATT + "records/", PAY + "runs/", PAY + "profiles/"):
            self.assertEqual(self.c.post(url, {}, content_type="application/json").status_code, 403, url)
        self.assertFalse(AttendanceRecord.objects.exists())

    def test_members_cannot_reach_admin_or_other_peoples_data(self):
        row = self.record(self.viewer, self.yesterday)
        self.salary(self.viewer)
        run, _ = payroll.generate_run(self.acme, *self.cycle)
        slip = Payslip.objects.get(user=self.viewer)
        admin_urls = [ATT + "team/", ATT + "timesheet/", ATT + f"timesheet/{self.viewer.pk}/", PAY + "runs/",
                      PAY + f"runs/{run.pk}/", PAY + "preview/", PAY + f"payslips/{slip.pk}/", PAY + "holidays/",
                      PAY + "profiles/", ATT + f"records/{row.pk}/"]
        for user in (self.dev, self.viewer, self.support):
            self.as_user(user)
            for url in admin_urls:
                self.assertEqual(self.get(url).status_code, 403, url)
            for url, body in ((ATT + "records/", {}), (PAY + "runs/", {"month": self.key}), (PAY + "profiles/", {}),
                              (PAY + f"runs/{run.pk}/lock/", {"locked": True}), (PAY + "holidays/", {}),
                              (ATT + "corrections/1/approve/", {})):
                self.assertEqual(self.write(url, body).status_code, 403, url)
            self.assertEqual(self.patch(ATT + f"records/{row.pk}/", {"notes": "x"}).status_code, 403)
            self.assertEqual(self.delete(PAY + f"payslips/{slip.pk}/").status_code, 403)
        self.as_user(self.dev)
        self.assertEqual(self.get(PAY + f"me/{slip.pk}/").status_code, 404)
        self.assertEqual(self.get(ATT + f"me/?user_id={self.viewer.pk}").status_code, 403)


class AttendanceTest(Batch8Case):
    def test_punch_and_my_page(self):
        self.as_user(self.dev)
        first = self.ok(self.write(ATT + "punch/", {"notes": "hi"}))
        self.assertEqual((first["action"], first["today"]["is_open"]), ("checked_in", True))
        self.assertEqual(self.ok(self.write(ATT + "punch/", {}))["action"], "too_soon")
        self.assertEqual(self.events("attendance_checked_in"), 1)
        self.assertTrue(Notification.objects.filter(user=self.dev, kind="system").exists())
        page = self.ok(self.get(ATT + "me/"))
        self.assertEqual((page["can_punch"], len(page["records"]), len(page["week"]), page["person"]["id"]),
                         (True, 1, 7, self.dev.pk))
        self.assertEqual(page["month"], self.today.strftime("%Y-%m"))
        self.as_user(self.admin)
        other = self.ok(self.get(ATT + f"me/?user_id={self.dev.pk}"))
        self.assertEqual((other["person"]["id"], other["can_punch"], other["corrections"]), (self.dev.pk, False, []))

    def test_team_and_timesheet(self):
        self.record(self.dev, self.yesterday, end=None)
        self.as_user(self.ann)
        day = self.ok(self.get(ATT + f"team/?date={self.yesterday}"))
        mine = next(r for r in day["rows"] if r["person"]["id"] == self.dev.pk)
        self.assertEqual((day["date"], mine["state"], mine["record"]["is_stale"]), (str(self.yesterday), "stale", True))
        week = self.ok(self.get(ATT + f"team/week/?date={self.yesterday}"))
        self.assertEqual((len(week["days"]), len(week["rows"][0]["days"])), (7, 7))
        month = self.yesterday.strftime("%Y-%m")
        sheet = self.ok(self.get(ATT + f"timesheet/?month={month}"))
        self.assertEqual(next(r for r in sheet["rows"] if r["person"]["id"] == self.dev.pk)["present_days"], 1)
        r = self.get(ATT + f"timesheet/?month={month}&export=csv")
        self.assertEqual(r["Content-Type"][:8], "text/csv")
        grid = self.ok(self.get(ATT + f"timesheet/{self.dev.pk}/?month={month}"))
        self.assertEqual((grid["present_days"], grid["days"][0]["date"]), (1, f"{month}-01"))
        for pk in (self.stranger.pk, 10**22):
            self.assertEqual(self.get(ATT + f"timesheet/{pk}/").status_code, 404)

    def test_add_and_edit_a_day(self):
        self.as_user(self.admin)
        body = {"user_id": self.dev.pk, "date": str(self.yesterday), "check_in": f"{self.yesterday}T10:00",
                "notes": "forgot"}
        self.assertIn("notes", self.ok(self.write(ATT + "records/", {**body, "notes": " "}), 400)["fields"])
        made = self.ok(self.write(ATT + "records/", body), 201)
        self.assertEqual((made["is_edited"], made["check_out"]), (True, None))
        self.assertEqual(self.write(ATT + "records/", body).status_code, 409)
        url = ATT + f"records/{made['id']}/"
        done = self.ok(self.patch(url, {"check_out": f"{self.yesterday}T18:00"}))
        self.assertEqual((bool(done["check_in"]), bool(done["check_out"]), done["notes"]), (True, True, "forgot"))
        self.assertEqual(self.patch(url, {"check_out": f"{self.yesterday}T09:00"}).status_code, 400)
        self.assertEqual(self.patch(url, {"check_out": "junk"}).status_code, 400)
        self.assertIsNone(self.ok(self.patch(url, {"check_out": ""}))["check_out"])

    def test_corrections(self):
        self.as_user(self.dev)
        body = {"date": str(self.yesterday), "check_in": "10:00", "check_out": "18:00", "reason": "forgot"}
        made = self.ok(self.write(ATT + "corrections/", body), 201)
        self.assertEqual(self.write(ATT + "corrections/", body).status_code, 400)
        mine = self.ok(self.get(ATT + "corrections/"))
        self.assertEqual(([c["id"] for c in mine["mine"]], mine["pending"], mine["can_review"]), ([made["id"]], [], False))
        self.as_user(self.viewer)
        self.assertEqual(self.write(ATT + f"corrections/{made['id']}/cancel/", {}).status_code, 404)
        self.as_user(self.admin)
        self.assertEqual(self.ok(self.get(ATT + "corrections/"))["pending"][0]["can_decide"], True)
        done = self.ok(self.write(ATT + f"corrections/{made['id']}/approve/", {"note": "ok"}))
        self.assertEqual((done["status"], AttendanceRecord.objects.get().is_edited), ("approved", True))
        self.assertEqual(self.write(ATT + f"corrections/{made['id']}/reject/", {}).status_code, 409)
        # Nobody decides their own while another owner or admin exists.
        own = self.ok(self.write(ATT + "corrections/", body), 201)
        self.assertEqual(self.write(ATT + f"corrections/{own['id']}/approve/", {}).status_code, 403)
        self.assertEqual(self.ok(self.write(ATT + f"corrections/{own['id']}/cancel/", {}))["status"], "cancelled")

    def test_weekly_off(self):
        self.as_user(self.ann)
        response = self.c.put(ATT + "weekly-off/", {"days": [6]}, format="json",
                              HTTP_X_CSRFTOKEN=self.token())
        self.assertEqual((response.status_code, sorted(weekly_off_for(self.acme))), (200, [6]))
        bad = self.c.put(ATT + "weekly-off/", {"days": list(range(7))}, format="json",
                         HTTP_X_CSRFTOKEN=self.token())
        self.assertEqual(bad.status_code, 400)

    def test_bad_values_do_not_crash_or_wipe(self):
        row = self.record(self.dev, self.today, end=None)
        page = self.html_as(self.ann)
        for url in ("/attendance/?user_id=abc", "/attendance/timesheet/?user_id=abc"):
            self.assertEqual(page.get(url).status_code, 404, url)
        for url in ("/attendance/?month=%C2%B2-1", "/attendance/timesheet/?month=%C2%B2-1",
                    "/attendance/team/?date=0001-01-01", "/attendance/team/?view=week&date=0001-01-01",
                    "/attendance/corrections/request/?date=0001-01-01"):
            self.assertEqual(page.get(url).status_code, 200, url)
        self.assertEqual(page.get(f"/attendance/add/{self.dev.pk}/0001-01-01/").status_code, 404)
        self.assertEqual(page.post(f"/attendance/add/{self.dev.pk}/0001-01-01/",
                                   {"check_in": "0001-01-01T00:00", "notes": "x"}).status_code, 404)
        page.post(reverse("attendance:attendance_edit", args=[row.pk]), {"check_in": "junk", "check_out": "junk"})
        row.refresh_from_db()
        self.assertIsNotNone(row.check_in)
        response = self.html_as(self.dev).post("/attendance/corrections/request/",
                                               {"date": "9999-12-31", "check_out": "10:00", "out_next_day": "1", "reason": "x"})
        self.assertLess(response.status_code, 500)
        self.as_user(self.ann)
        for url in ("me/?month=%C2%B2-1", "team/?date=0001-01-01", "team/week/?date=0001-01-01",
                    "timesheet/?month=%C2%B2-1"):
            self.assertEqual(self.get(ATT + url).status_code, 200, url)
        for day in ("0001-01-01", "9999-12-31", "junk"):
            body = {"user_id": self.dev.pk, "date": day, "check_in": f"{day}T00:00", "notes": "x"}
            self.assertEqual(self.write(ATT + "records/", body).status_code, 400, day)
            self.assertEqual(self.write(ATT + "corrections/", {"date": day, "check_out": "10:00", "out_next_day": True,
                                                             "reason": "x"}).status_code, 400, day)
        self.assertEqual(AttendanceRecord.objects.count(), 1)


class PayrollTest(Batch8Case):
    def test_preview_generate_lock_delete(self):
        self.salary(self.dev)
        expense = Expense.objects.create(company=self.acme, amount_paise=10000, date=self.cycle[0], category="tea",
                                         paid_by=self.dev, created_by=self.ann, to_salary=True)
        self.as_user(self.ann)
        preview = self.ok(self.get(PAY + "preview/"))
        self.assertEqual((preview["month"], preview["rows"][0]["reimbursement"], preview["run_id"]),
                         (self.key, "100.00", None))
        self.assertFalse(PayrollRun.objects.exists())
        self.assertIn("month", self.ok(self.write(PAY + "runs/", {}), 400)["fields"])
        detail = self.ok(self.write(PAY + "runs/", {"month": self.key}), 201)
        run_id, slip = detail["run"]["id"], detail["payslips"][0]
        self.assertEqual((slip["gross"], slip["stale"]), (preview["rows"][0]["gross"], False))
        self.salary(self.viewer)
        self.assertEqual(self.ok(self.get(PAY + "runs/"))["results"][0]["id"], run_id)
        self.assertEqual(self.get(PAY + f"runs/{run_id}/?export=csv")["Content-Type"][:8], "text/csv")
        self.assertTrue(self.ok(self.write(PAY + f"runs/{run_id}/lock/", {"locked": True}))["is_locked"])
        self.ok(self.write(PAY + f"runs/{run_id}/lock/", {"locked": True}))
        self.assertEqual(self.events("payroll_run_locked"), 1)
        self.assertEqual(self.write(PAY + "runs/", {"month": self.key}).status_code, 409)
        self.assertEqual(self.delete(PAY + f"payslips/{slip['id']}/").status_code, 409)
        self.ok(self.write(PAY + f"runs/{run_id}/lock/", {"locked": False}))
        self.assertEqual(self.ok(self.get(PAY + f"payslips/{slip['id']}/"))["calc"]["back"], "100.00")
        self.assertEqual(self.delete(PAY + f"payslips/{slip['id']}/").status_code, 204)
        expense.refresh_from_db()
        self.assertIsNone(expense.paid_in_run_id)
        for pk in (999, 10**22):
            self.assertEqual(self.get(PAY + f"runs/{pk}/").status_code, 404)
            self.assertEqual(self.get(PAY + f"payslips/{pk}/").status_code, 404)

    def test_website_slip_delete_releases_expenses(self):
        self.salary(self.dev)
        expense = Expense.objects.create(company=self.acme, amount_paise=10000, date=self.cycle[0], category="tea",
                                         paid_by=self.dev, created_by=self.ann, to_salary=True)
        payroll.generate_run(self.acme, *self.cycle)
        self.html_as(self.ann).post(reverse("payroll:payslip_delete", args=[Payslip.objects.get().pk]))
        expense.refresh_from_db()
        self.assertEqual((Payslip.objects.count(), expense.paid_in_run_id), (0, None))

    def test_my_payslips(self):
        self.salary(self.dev)
        payroll.generate_run(self.acme, *self.cycle)
        self.as_user(self.dev)
        mine = self.ok(self.get(PAY + "me/"))
        self.assertEqual((mine["on_payroll"], len(mine["results"])), (True, 1))
        slip = self.ok(self.get(PAY + f"me/{mine['results'][0]['id']}/"))
        self.assertEqual((slip["user"]["id"], slip["calc"]["monthly"]), (self.dev.pk, "30000.00"))

    def test_a_cycle_that_has_not_started_cannot_be_generated(self):
        self.salary(self.dev)
        self.as_user(self.ann)
        self.assertEqual(self.html_as(self.ann).get("/payroll/preview/?month=" + "9" * 30 + "-01").status_code, 200)
        self.as_user(self.ann)
        for month in ("2099-01", "junk", "9" * 30 + "-01"):
            self.assertIn("month", self.ok(self.write(PAY + "runs/", {"month": month}), 400)["fields"])
        self.html_as(self.ann).post("/payroll/preview/", {"month": "2099-01"})
        self.assertFalse(PayrollRun.objects.exists())

    def test_salaries(self):
        self.as_user(self.ann)
        body = {"user_id": self.dev.pk, "monthly_salary": "30000", "is_on_payroll": True, "notes": "start"}
        self.ok(self.write(PAY + "profiles/", body))
        self.ok(self.write(PAY + "profiles/", {"user_id": self.dev.pk, "monthly_salary": "32000"}))
        saved = PayrollProfile.objects.get()
        self.assertEqual((saved.monthly_salary, saved.is_on_payroll, saved.notes, saved.currency),
                         (Decimal("32000"), True, "start", "INR"))
        rows = self.ok(self.get(PAY + "profiles/"))["rows"]
        mine = next(r for r in rows if r["person"]["id"] == self.dev.pk)
        self.assertEqual((mine["profile"]["monthly_salary"], mine["estimate"] is not None), ("32000.00", True))
        for field, extra in (("effective_from", {"effective_from": "0001-01-01"}),
                             ("effective_from", {"effective_from": "9999-12-31"}),
                             ("monthly_salary", {"monthly_salary": "-1"})):
            self.assertIn(field, self.ok(self.write(PAY + "profiles/", {**body, **extra}), 400)["fields"], extra)
        for pk in (self.stranger.pk, 10**22):
            self.assertEqual(self.write(PAY + "profiles/", {**body, "user_id": pk}).status_code, 400)
        self.assertEqual(self.html_as(self.ann).post("/payroll/profiles/", {"membership": "abc"}).status_code, 404)
        m = Membership.objects.get(user=self.dev, company=self.acme)
        self.html_as(self.ann).post("/payroll/profiles/", {"membership": m.pk, "monthly_salary": "1",
                                                          "effective_from": "0001-01-01"})
        self.assertEqual(PayrollProfile.objects.count(), 1)

    def test_salary_rows_already_saved_with_bad_dates_do_not_break_the_preview(self):
        for since in (date(1, 1, 1), date(9999, 12, 31)):
            PayrollProfile.objects.all().delete()
            self.salary(self.dev, since=since)
            self.assertEqual(self.html_as(self.ann).get("/payroll/preview/").status_code, 200, since)
            self.as_user(self.ann)
            self.ok(self.get(PAY + "preview/"))

    def test_holidays(self):
        self.as_user(self.ann)
        made = self.ok(self.write(PAY + "holidays/", {"date": str(self.today), "name": " "}), 201)
        self.assertEqual(made["name"], "Holiday")
        self.assertIn("date", self.ok(self.write(PAY + "holidays/", {"date": str(self.today)}), 400)["fields"])
        self.assertEqual(len(self.ok(self.get(PAY + "holidays/"))["results"]), 1)
        self.assertEqual(self.delete(PAY + f"holidays/{made['id']}/").status_code, 204)
        self.assertFalse(Holiday.objects.exists())
