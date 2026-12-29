"""A company holiday is a paid day off: no check-in, and nothing recorded on one is ever late."""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from apps.attendance import service
from apps.attendance.models import AttendanceRecord
from apps.attendance.test_weekly_off import MONDAY, WeeklyOffBase
from apps.payroll.models import Holiday
from apps.payroll.service import late_pay_in_period

PUNCH, ME = "/api/web/v1/attendance/punch/", "/api/web/v1/attendance/me/"


class HolidayTest(WeeklyOffBase):
    def setUp(self):
        super().setUp()
        service.set_weekly_off(self.co, [])  # so "today" is a working day whenever the suite runs
        self.client.force_login(self.dev)

    def holiday(self, day):
        return Holiday.objects.create(company=self.co, date=day, name="Diwali")

    def test_there_is_no_check_in_on_a_holiday(self):
        self.holiday(timezone.localdate())
        page = self.client.get(ME).json()
        self.assertEqual((page["can_punch"], page["is_off_today"]), (False, True))
        answer = self.client.post(PUNCH, {}, content_type="application/json")
        self.assertEqual(answer.status_code, 409)
        self.assertIn("Diwali", answer.json()["message"])
        self.assertFalse(AttendanceRecord.objects.exists())
        self.assertEqual(self.client.get("/api/web/v1/home/").json()["attendance"]["holiday"], "Diwali")

    def test_a_day_opened_before_the_holiday_was_added_can_be_closed(self):
        record = AttendanceRecord.objects.create(
            company=self.co, user=self.dev, date=timezone.localdate(), check_in=timezone.now() - timedelta(minutes=5))
        self.holiday(timezone.localdate())
        self.assertTrue(self.client.get(ME).json()["can_punch"])
        self.assertEqual(self.client.post(PUNCH, {}, content_type="application/json").json()["action"], "checked_out")
        record.refresh_from_db()
        self.assertIsNotNone(record.check_out)

    def test_another_day_or_another_companys_holiday_changes_nothing(self):
        self.holiday(timezone.localdate() + timedelta(days=1))
        other = type(self.co).objects.create(name="Beta", slug="beta")
        Holiday.objects.create(company=other, date=timezone.localdate(), name="Theirs")
        self.assertTrue(self.client.get(ME).json()["can_punch"])
        self.assertEqual(self.client.post(PUNCH, {}, content_type="application/json").json()["action"], "checked_in")

    def test_a_late_arrival_on_a_holiday_costs_nothing(self):
        record = self.record(MONDAY, 12, 10)
        cost = lambda: late_pay_in_period(self.co, self.dev, MONDAY, MONDAY, Decimal("1000"))["half_day_loss"]
        self.assertEqual(cost(), Decimal("500.00"))
        self.holiday(MONDAY)
        self.assertEqual((service.lateness_for(record), cost()), (0, Decimal("0.00")))
