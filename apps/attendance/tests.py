from datetime import date, datetime, time, timedelta
from decimal import Decimal
import re

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.attendance import service
from apps.attendance.models import AttendanceRecord, month_bounds, punch
from apps.dashboards.models import ActivityLog

User = get_user_model()


def make_user(username, company, role):
    user = User.objects.create_user(username, f"{username}@test.local", "pass1234")
    from apps.accounts.models import Membership

    Membership.objects.create(user=user, company=company, role=role)
    return user


class AttendanceTestBase(TestCase):
    def setUp(self):
        from apps.accounts.models import Company

        self.company = Company.objects.create(name="Acme", slug="acme")
        self.other_company = Company.objects.create(name="Other", slug="other")

        self.owner = make_user("owner", self.company, "owner")
        self.dev = make_user("dev", self.company, "developer")
        self.viewer = make_user("viewer", self.company, "viewer")
        self.outsider = make_user("outsider", self.other_company, "owner")

        self.client = Client()


class PunchToggleTest(AttendanceTestBase):
    def test_first_punch_creates_record_with_check_in_only(self):
        record, action = punch(self.company, self.dev)

        self.assertEqual(action, "checked_in")
        self.assertIsNotNone(record.check_in)
        self.assertIsNone(record.check_out)
        self.assertTrue(record.is_open)
        self.assertEqual(record.date, timezone.localdate())

    def test_second_punch_closes_the_day(self):
        punch(self.company, self.dev, moment=timezone.now() - timedelta(hours=4))
        record, action = punch(self.company, self.dev, moment=timezone.now())

        self.assertEqual(action, "checked_out")
        self.assertIsNotNone(record.check_out)
        self.assertTrue(record.is_complete)
        self.assertEqual(record.worked_minutes, 240)

    def test_third_punch_same_day_is_a_noop(self):
        punch(self.company, self.dev, moment=timezone.now() - timedelta(minutes=3))
        punch(self.company, self.dev)
        record, action = punch(self.company, self.dev)

        self.assertEqual(action, "unchanged")
        self.assertEqual(AttendanceRecord.objects.filter(company=self.company, user=self.dev).count(), 1)

    def test_check_out_never_precedes_check_in(self):
        now = timezone.now()
        record, action = punch(
            self.company, self.dev, moment=now, notes=""
        )
        # Simulate a clock skew: punching out with an earlier timestamp.
        record.check_out = record.check_in - timedelta(hours=1)
        record.save()
        self.assertEqual(record.worked_minutes, 0)


class PunchClampTest(AttendanceTestBase):
    def test_punch_clamps_checkout_to_checkin(self):
        now = timezone.now()
        record, _ = punch(self.company, self.dev, moment=now)
        record.check_out = now - timedelta(minutes=30)
        record.save()
        record.refresh_from_db()
        # worked_minutes floors at zero rather than going negative.
        self.assertEqual(record.worked_minutes, 0)


class DurationTest(AttendanceTestBase):
    def test_worked_minutes_and_hours(self):
        now = timezone.now()
        record, _ = punch(self.company, self.dev, moment=now - timedelta(hours=7, minutes=30))
        record.check_out = now
        record.save()

        self.assertEqual(record.worked_minutes, 450)
        self.assertEqual(record.worked_hours, Decimal("7.50"))
        self.assertEqual(record.worked_formatted, "7h 30m")

    def test_open_record_has_zero_worked_minutes(self):
        record, _ = punch(self.company, self.dev)
        self.assertEqual(record.worked_minutes, 0)
        self.assertEqual(record.worked_hours, Decimal("0.00"))

    def test_no_record_at_all(self):
        record = AttendanceRecord(company=self.company, user=self.dev)
        self.assertFalse(record.is_open)
        self.assertFalse(record.is_complete)
        self.assertEqual(record.worked_minutes, 0)
        self.assertEqual(record.elapsed_formatted, "N/A")


class OnePunchPerDayTest(AttendanceTestBase):
    def test_unique_constraint_blocks_duplicate_day(self):
        from django.db import IntegrityError, transaction

        now = timezone.now()
        AttendanceRecord.objects.create(
            company=self.company, user=self.dev, date=now.date(), check_in=now
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                AttendanceRecord.objects.create(
                    company=self.company, user=self.dev, date=now.date(), check_in=now
                )

    def test_same_user_different_day_allowed(self):
        now = timezone.now()
        punch(self.company, self.dev, moment=now - timedelta(days=1))
        punch(self.company, self.dev, moment=now)
        self.assertEqual(AttendanceRecord.objects.filter(user=self.dev).count(), 2)

    def test_same_day_different_company_allowed(self):
        now = timezone.now()
        AttendanceRecord.objects.create(
            company=self.company, user=self.dev, date=now.date(), check_in=now
        )
        AttendanceRecord.objects.create(
            company=self.other_company, user=self.outsider, date=now.date(), check_in=now
        )
        self.assertEqual(AttendanceRecord.objects.filter(date=now.date()).count(), 2)


class PunchViewTest(AttendanceTestBase):
    pass







class SelfServiceAccessTest(AttendanceTestBase):
    pass




class PrivilegedScopeTest(AttendanceTestBase):
    """Admins may look at anyone in their own company, and no further."""





    def punch_control_of(self, response):
        body = response.content.decode()
        start = body.index('id="punch-control"')
        end = body.find('class="att-stats"', start)
        return body[start:end]





class TeamViewAccessTest(AttendanceTestBase):
    pass








class AdminEditTest(AttendanceTestBase):
    def setUp(self):
        super().setUp()
        # A finished day in the past. An edit may not put a punch in the future,
        # so a record dated today would make these tests depend on the hour.
        day = timezone.localdate() - timedelta(days=2)
        check_in = timezone.make_aware(datetime.combine(day, time(10, 0)))
        self.record = AttendanceRecord.objects.create(
            company=self.company, user=self.dev, date=day,
            check_in=check_in, check_out=check_in + timedelta(hours=8),
        )








class ReportTest(AttendanceTestBase):
    def test_who_is_in_lists_only_open_records(self):
        open_record, _ = punch(self.company, self.dev)
        punch(self.company, self.viewer, moment=timezone.now() - timedelta(minutes=3))
        punch(self.company, self.viewer)  # closes viewer's day

        on_clock = service.get_who_is_in(self.company)
        self.assertEqual([r["user"] for r in on_clock], [self.dev])
        self.assertFalse(on_clock[0]["is_stale"])

    def test_stale_flag_for_forgotten_checkout(self):
        yesterday = timezone.now() - timedelta(days=1)
        punch(self.company, self.dev, moment=yesterday)

        on_clock = service.get_who_is_in(self.company)
        self.assertTrue(on_clock[0]["is_stale"])

    def test_monthly_rows_totals(self):
        now = timezone.now()
        punch_moment = now if now.day == 1 else now - timedelta(days=1)
        punch(self.company, self.dev, moment=punch_moment)
        record = AttendanceRecord.objects.get(user=self.dev)
        record.check_out = record.check_in + timedelta(hours=6)
        record.save()

        rows = service.get_monthly_rows(self.company, now.year, now.month)
        row = next(r for r in rows if r["user"] == self.dev)
        self.assertEqual(row["present_days"], 1)
        self.assertEqual(row["total_minutes"], 360)
        self.assertEqual(row["total_formatted"], "6h 00m")
        self.assertEqual(row["avg_per_day_formatted"], "6h 00m")

    def test_monthly_rows_exclude_other_months(self):
        now = timezone.now()
        other = now.replace(month=1, day=15) if now.month != 1 else now.replace(month=2, day=15)
        punch(self.company, self.dev, moment=other)

        rows = service.get_monthly_rows(self.company, now.year, now.month)
        # Members are always listed, so assert on the minutes rather than on
        # the row count -- another month's punches must contribute nothing.
        self.assertEqual(
            {r["user"].pk for r in rows},
            {self.owner.pk, self.dev.pk, self.viewer.pk},
        )
        self.assertTrue(all(r["total_minutes"] == 0 for r in rows))

    def test_month_grid_covers_every_day(self):
        now = timezone.now()
        grid = service.get_month_grid(self.company, now.year, now.month, self.dev)
        self.assertEqual(len(grid["days"]), 31 if now.month in (1, 3, 5, 7, 8, 10, 12) else 30)
        self.assertEqual(grid["present_days"], 0)

    def test_month_grid_flags_weekends_and_today(self):
        now = timezone.now()
        grid = service.get_month_grid(self.company, now.year, now.month, self.dev)
        today_cells = [d for d in grid["days"] if d["is_today"]]
        self.assertEqual(len(today_cells), 1)
        self.assertTrue(any(d["is_weekend"] for d in grid["days"]))

    def test_empty_month_lists_members_with_zero(self):
        """Every employee appears even with no punches, so nobody vanishes."""
        now = timezone.now()
        rows = service.get_monthly_rows(self.company, now.year, now.month)
        self.assertEqual(
            {r["user"].pk for r in rows},
            {self.owner.pk, self.dev.pk, self.viewer.pk},
        )
        for row in rows:
            self.assertEqual(row["present_days"], 0)
            self.assertEqual(row["total_minutes"], 0)
            self.assertEqual(row["total_formatted"], "0h 00m")
            self.assertEqual(row["avg_per_day_formatted"], "—")

    def test_member_with_no_punches_does_not_change_other_totals(self):
        punch(self.company, self.dev)
        now = timezone.now()
        rows = service.get_monthly_rows(self.company, now.year, now.month)
        dev = next(r for r in rows if r["user"] == self.dev)
        viewer = next(r for r in rows if r["user"] == self.viewer)
        self.assertEqual(dev["present_days"], 1)
        self.assertEqual(viewer["present_days"], 0)


class MonthParsingTest(AttendanceTestBase):
    def test_valid_month_parses(self):
        self.assertEqual(service.parse_month("2026-03"), (2026, 3))

    def test_invalid_month_falls_back_to_today(self):
        today = timezone.localdate()
        for raw in ("garbage", "2026-13", "2026-00", "", None, "2026-1-5-x"):
            self.assertEqual(service.parse_month(raw), (today.year, today.month), raw)

    def test_month_shift_crosses_year_boundary(self):
        self.assertEqual(service.month_shift(2026, 1, -1), (2025, 12))
        self.assertEqual(service.month_shift(2026, 12, 1), (2027, 1))

    def test_month_bounds_are_inclusive(self):
        first, last = service.month_bounds(2026, 2)
        self.assertEqual(first.day, 1)
        self.assertEqual(last.day, 28)

    def test_month_bounds_december(self):
        first, last = service.month_bounds(2026, 12)
        self.assertEqual(first.month, 12)
        self.assertEqual(last.month, 12)
        self.assertEqual(last.day, 31)


class TimesheetViewTest(AttendanceTestBase):
    pass




class MonthFilterTest(AttendanceTestBase):
    """The month arrows must scope the table, not just relabel it."""

    def _dates_in(self, month):
        self.client.login(username="owner", password="pass1234")
        response = self.client.get(
            reverse("attendance:my_attendance"), {"month": month}
        )
        self.assertEqual(response.status_code, 200)
        return {r.date for r in response.context["records"]}

    def _seed_day(self, day):
        check_in = timezone.make_aware(datetime(day.year, day.month, day.day, 9))
        return AttendanceRecord.objects.create(
            company=self.company,
            user=self.owner,
            date=day,
            check_in=check_in,
            check_out=check_in + timedelta(hours=8),
        )








class LeaveShowsInAttendanceTest(AttendanceTestBase):
    """Approved leave must read as leave, not as an absence."""

    def setUp(self):
        super().setUp()
        from apps.leave.models import LeavePolicy, LeaveRequest

        self.policy = LeavePolicy.objects.create(
            company=self.company,
            name="Casual",
            max_days_per_year=Decimal("12.0"),
            max_consecutive_days=Decimal("5.0"),
        )
        self.foreign_policy = LeavePolicy.objects.create(
            company=self.other_company, name="Casual", max_days_per_year=Decimal("12.0")
        )

    def grant(self, user, start, end, status="approved", days=Decimal("3.0"), policy=None):
        from apps.leave.models import LeaveRequest

        return LeaveRequest.objects.create(
            company=self.company,
            user=user,
            policy=policy or self.policy,
            start_date=start,
            end_date=end,
            days=days,
            status=status,
        )

    def test_team_today_flags_on_leave(self):
        today = timezone.localdate()
        self.grant(self.dev, today, today, days=Decimal("1.0"))
        rows = {r["user"].pk: r for r in service.get_team_today(self.company)}
        self.assertTrue(rows[self.dev.pk]["on_leave"])
        self.assertFalse(rows[self.owner.pk]["on_leave"])

    def test_pending_leave_is_not_on_leave(self):
        today = timezone.localdate()
        self.grant(self.dev, today, today, status="pending", days=Decimal("1.0"))
        rows = {r["user"].pk: r for r in service.get_team_today(self.company)}
        self.assertFalse(rows[self.dev.pk]["on_leave"])


    def test_timesheet_counts_leave_days(self):
        first, _ = month_bounds(timezone.localdate().year, timezone.localdate().month)
        self.grant(self.dev, first, first + timedelta(days=1), days=Decimal("2.0"))
        rows = {r["user"].pk: r for r in service.get_monthly_rows(
            self.company, first.year, first.month
        )}
        self.assertEqual(rows[self.dev.pk]["leave_day_count"], 2)
        self.assertEqual(rows[self.owner.pk]["leave_day_count"], 0)

    def test_month_grid_marks_leave_and_excludes_from_absent(self):
        today = timezone.localdate()
        self.grant(self.dev, today, today, days=Decimal("1.0"))
        grid = service.get_month_grid(self.company, today.year, today.month, self.dev)
        day = next(d for d in grid["days"] if d["date"] == today)
        self.assertTrue(day["on_leave"])
        self.assertEqual(grid["leave_days"], 1)


    def test_leave_from_another_company_is_ignored(self):
        from apps.leave.models import LeaveRequest

        today = timezone.localdate()
        LeaveRequest.objects.create(
            company=self.other_company,
            user=self.outsider,
            policy=self.foreign_policy,
            start_date=today,
            end_date=today,
            days=Decimal("1.0"),
            status="approved",
        )
        rows = {r["user"].pk: r for r in service.get_team_today(self.company)}
        self.assertFalse(any(r["on_leave"] for r in rows.values()))

    def test_leave_map_clips_to_requested_range(self):
        from apps.leave.service import approved_leave_map

        first, _ = month_bounds(2026, 3)
        self.grant(self.dev, date(2026, 1, 1), date(2026, 12, 31), days=Decimal("260.0"))
        leave_map = approved_leave_map(self.company, first, date(2026, 3, 31))
        self.assertEqual(leave_map[self.dev.pk], set(
            date(2026, 3, d) for d in range(1, 32)
        ))


class LatePenaltyTest(AttendanceTestBase):
    """The office rule: 10:00 start, 15 min grace, Rs 50 / Rs 100, half day after
    an hour. Bands are stored as minutes-after-start on `WorkShift`, not as
    clock times, so each boundary is a single number to test."""

    def punch_at(self, at, day=None):
        day = day or timezone.localdate()
        # Saturday and Sunday are weekly offs, where nobody is late: use the Friday.
        day -= timedelta(days=max(0, day.weekday() - 4))
        return AttendanceRecord.objects.create(
            company=self.company,
            user=self.dev,
            date=day,
            check_in=timezone.make_aware(datetime.combine(day, at)),
            check_out=timezone.make_aware(
                datetime.combine(day, datetime.strptime("19:00", "%H:%M").time())
            ),
        )

    def test_the_default_shift_is_the_office_hours(self):
        shift = service.shift_for(self.company)
        self.assertEqual(shift.start_time, time(10, 0))
        self.assertEqual(shift.end_time, time(18, 30))
        self.assertEqual(shift.break_minutes, 30)
        # 8.5 hours less a 30 minute break.
        self.assertEqual(shift.worked_minutes_per_day, 480)

    def test_a_company_with_no_shift_row_still_gets_one(self):
        from apps.attendance.models import WorkShift

        self.assertFalse(WorkShift.objects.filter(company=self.company).exists())
        self.assertEqual(service.shift_for(self.company).start_time, time(10, 0))

    def test_the_band_boundaries(self):
        shift = service.shift_for(self.company)
        cases = [
            (0, "on_time"),
            (10, "on_time"),
            (15, "on_time"),   # 10:15 is still on time
            (16, "minor"),     # 10:16 is late enough to cost Rs 50
            (30, "minor"),     # 10:30 is the top of the minor band
            (31, "major"),
            (60, "major"),     # 11:00 is still Rs 100
            (61, "half_day"),  # 11:01 costs half a day
        ]
        for minutes, expected in cases:
            with self.subTest(late=minutes):
                self.assertEqual(shift.band_for_late_minutes(minutes), expected)

    def test_early_arrival_is_not_late(self):
        record = self.punch_at(time(8, 15))
        self.assertEqual(service.lateness_for(record), 0)
        self.assertIsNone(service.late_penalty_for(record))

    def test_a_minor_arrival_costs_fifty_with_a_reason(self):
        penalty = service.late_penalty_for(self.punch_at(time(10, 20)))
        self.assertEqual(penalty["band"], "minor")
        self.assertEqual(Decimal(penalty["amount"]), Decimal("50.00"))
        self.assertEqual(penalty["late_minutes"], 20)
        self.assertIn("10:20 AM", penalty["reason"])
        # The date is part of the reason, not only a sibling field.
        self.assertIn(penalty["date"], penalty["reason"])

    def test_a_major_arrival_costs_a_hundred(self):
        penalty = service.late_penalty_for(self.punch_at(time(10, 45)))
        self.assertEqual(penalty["band"], "major")
        self.assertEqual(Decimal(penalty["amount"]), Decimal("100.00"))

    def test_more_than_an_hour_late_is_a_half_day(self):
        penalty = service.late_penalty_for(self.punch_at(time(11, 30)))
        self.assertEqual(penalty["band"], "half_day")
        # Priced in payroll, not here, so the amount is zero by design.
        self.assertEqual(Decimal(penalty["amount"]), Decimal("0"))
        self.assertIn("half day", penalty["reason"])

    def test_no_punch_is_not_lateness(self):
        """A missing arrival has no time to be late with; guessing costs money."""
        record = AttendanceRecord.objects.create(
            company=self.company, user=self.dev, date=timezone.localdate()
        )
        self.assertEqual(service.lateness_for(record), 0)
        self.assertIsNone(service.late_penalty_for(record))

    def test_penalties_in_a_period_are_ordered_and_scoped(self):
        from datetime import date as _date

        self.punch_at(time(10, 45), _date(2026, 3, 2))
        self.punch_at(time(10, 20), _date(2026, 3, 3))
        self.punch_at(time(10, 0), _date(2026, 3, 4))  # on time
        self.punch_at(time(11, 30), _date(2026, 3, 9))  # outside the window
        found = service.late_penalties_in_period(
            self.company, self.dev, _date(2026, 3, 1), _date(2026, 3, 5)
        )
        self.assertEqual([f["date"] for f in found], ["2026-03-02", "2026-03-03"])
        self.assertEqual(
            [f["band"] for f in found], ["major", "minor"]
        )

    def test_another_person_and_another_company_are_never_counted(self):
        from apps.attendance.models import WorkShift

        self.punch_at(time(10, 45))
        WorkShift.objects.create(company=self.other_company)  # must not leak
        self.assertEqual(
            service.late_penalties_in_period(
                self.other_company, self.dev, timezone.localdate(),
                timezone.localdate(),
            ),
            [],
        )
        self.assertEqual(
            service.late_penalties_in_period(
                self.company, self.owner, timezone.localdate(),
                timezone.localdate(),
            ),
            [],
        )


class MissingCheckoutTest(AttendanceTestBase):
    """A punch with no check-out must be visibly different from a live one.

    `is_open` is true both for somebody working right now and for a punch
    somebody forgot to close weeks ago. Both used to render as "On clock" with
    a counter that kept ticking, so the second one was invisible.
    """

    def open_record(self, days_ago=0, check_in_hour=10):
        day = timezone.localdate() - timedelta(days=days_ago)
        check_in = timezone.make_aware(
            datetime.combine(day, time(check_in_hour, 0)),
            timezone.get_current_timezone(),
        )
        return AttendanceRecord.objects.create(
            company=self.company, user=self.dev, date=day, check_in=check_in,
        )

    def month_of(self, record):
        """The ?month= that shows `record`.

        The month views are month-scoped, and a punch a few days back can easily
        fall in the previous month -- on the 2nd of one, "2 days ago" is a
        September punch and October's grid is empty. Every assertion below has
        to ask for the right month rather than assume the current one.
        """
        return f"{record.date:%Y-%m}"

    # --- the three states are distinguishable ---

    def test_an_open_day_today_is_on_the_clock(self):
        record = self.open_record(days_ago=0)
        self.assertTrue(record.is_open)
        self.assertTrue(record.is_open_today)
        self.assertFalse(record.is_stale)
        self.assertEqual(record.missing_checkout_label, "today")

    def test_an_open_day_from_a_previous_day_is_stale_not_on_the_clock(self):
        record = self.open_record(days_ago=3)
        self.assertTrue(record.is_open)
        self.assertFalse(record.is_open_today)
        self.assertTrue(record.is_stale)
        self.assertEqual(record.missing_checkout_label, "3d")

    def test_a_closed_day_is_neither(self):
        day = timezone.localdate() - timedelta(days=2)
        at = timezone.make_aware(
            datetime.combine(day, time(10, 0)), timezone.get_current_timezone()
        )
        record = AttendanceRecord.objects.create(
            company=self.company, user=self.dev, date=day, check_in=at, check_out=at,
        )
        self.assertFalse(record.is_open)
        self.assertFalse(record.is_open_today)
        self.assertFalse(record.is_stale)
        self.assertEqual(record.open_days, 0)

    def test_the_service_reads_staleness_off_the_record(self):
        """`get_who_is_in` computed `is_stale` privately, so nothing else could.

        Two definitions of the same fact is how the other four screens ended up
        unable to tell the cases apart.
        """
        self.open_record(days_ago=5)
        today = self.open_record(days_ago=0)
        rows = {r["record"].pk: r for r in service.get_who_is_in(self.company)}
        self.assertTrue(rows[list(rows)[0]]["is_stale"])
        self.assertFalse(rows[today.pk]["is_stale"])

    # --- an unclosed day counts for the hours it demonstrably worked ---

    def test_the_raw_span_stays_zero_because_the_punches_say_nothing(self):
        record = self.open_record(days_ago=2)
        self.assertEqual(record.worked_minutes, 0)

    def test_an_unclosed_day_counts_its_elapsed_time(self):
        record = self.open_record(days_ago=0)
        record.check_in = timezone.now() - timedelta(minutes=300)
        record.save()
        shift = service.shift_for(self.company)
        self.assertEqual(service.effective_span_for(record, shift), 300)
        self.assertEqual(service.net_minutes_for(record, shift), 300)

    def test_a_long_open_day_is_capped_at_one_working_day(self):
        """Without the cap a forgotten punch accrues hours forever.

        A record left open since October would otherwise report its full elapsed
        span -- hundreds of hours -- inside a single month.
        """
        record = self.open_record(days_ago=30)
        shift = service.shift_for(self.company)
        day = shift.worked_minutes_per_day
        record.check_in = timezone.now() - timedelta(days=30)
        record.save()
        self.assertEqual(service.effective_span_for(record, shift), day)
        # The cap is already net of the break, so it is not deducted twice.
        self.assertEqual(service.net_minutes_for(record, shift), day)

    def test_a_closed_day_is_unaffected_by_the_cap(self):
        day = timezone.localdate() - timedelta(days=1)
        at = timezone.make_aware(
            datetime.combine(day, time(10, 0)), timezone.get_current_timezone()
        )
        record = AttendanceRecord.objects.create(
            company=self.company, user=self.dev, date=day,
            check_in=at, check_out=at + timedelta(hours=9),
        )
        shift = service.shift_for(self.company)
        self.assertEqual(service.effective_span_for(record, shift), 540)
        self.assertEqual(service.net_minutes_for(record, shift), 510)

    def test_no_check_in_means_no_hours_at_all(self):
        day = timezone.localdate() - timedelta(days=1)
        record = AttendanceRecord.objects.create(
            company=self.company, user=self.dev, date=day,
        )
        shift = service.shift_for(self.company)
        self.assertEqual(service.effective_span_for(record, shift), 0)
        self.assertEqual(service.net_minutes_for(record, shift), 0)

    def test_an_unclosed_day_does_not_create_a_late_penalty(self):
        """The cap changes reporting only. Payroll reads `check_in` alone."""
        # Weekends have no start time (`lateness_for` returns 0 for Sat/Sun),
        # so the record must land on a weekday: "yesterday" is Sunday on a
        # Monday, and the test failed every Monday morning.
        day = timezone.localdate() - timedelta(days=1)
        if day.weekday() >= 5:
            day -= timedelta(days=day.weekday() - 4)  # back to the Friday
        late = timezone.make_aware(
            datetime.combine(day, time(10, 50)), timezone.get_current_timezone()
        )
        AttendanceRecord.objects.create(
            company=self.company, user=self.dev, date=day, check_in=late,
        )
        penalties = service.late_penalties_in_period(
            self.company, self.dev, day, day,
        )
        self.assertEqual(len(penalties), 1)
        self.assertEqual(penalties[0]["band"], "major")

    # --- and it is visible, and fixable, on every screen that shows a day ---

    def my_page(self, **params):
        self.client.login(username="dev", password="pass1234")
        url = reverse("attendance:my_attendance")
        return self.client.get(url, params)

    def team_page(self):
        self.client.login(username="owner", password="pass1234")
        return self.client.get(reverse("attendance:team_attendance"))











    # --- setting the check-out resolves every surface at once ---






class PunchPanelTest(AttendanceTestBase):
    """The punch control is the page's only job, so its content is a contract."""

    def setUp(self):
        super().setUp()
        # The panel is read for "today"; a weekly off shows a different one
        # (see test_weekly_off), so these run on a seven day week.
        service.set_weekly_off(self.company, [])

    def punch_in(self, at):
        from apps.attendance.models import AttendanceRecord

        today = timezone.localdate()
        return AttendanceRecord.objects.create(
            company=self.company, user=self.dev, date=today, check_in=at,
        )

    def panel(self):
        self.client.login(username="dev", password="pass1234")
        return self.client.get(reverse("attendance:my_attendance")).content.decode()

    def panel_markup(self):
        """Just the punch control, without the stylesheet.

        Asserting words like "late" against the whole page matches `.punch-late`
        in the CSS and passes for the wrong reason.
        """
        body = self.panel()
        start = body.index('id="punch-control"')
        # `att-stats` is a class; anchoring on an id that does not exist silently
        # slices to the end of the page and matches words in later markup.
        end = body.find('class="att-stats"', start)
        self.assertNotEqual(end, -1, "punch panel is no longer before the stats")
        return body[start:end]

    def htmx_panel(self):
        self.client.login(username="dev", password="pass1234")
        return self.client.post(
            reverse("attendance:punch"), headers={"HX-Request": "true"}
        ).content.decode()

    def at(self, hour, minute=0, days_ago=0):
        day = timezone.localdate() - timedelta(days=days_ago)
        return timezone.make_aware(
            datetime.combine(day, time(hour, minute)), timezone.get_current_timezone()
        )






























class DoubleTapAndConstraintTest(AttendanceTestBase):
    """A double tap closed the day at 0 minutes and blocked checking in again."""

    def test_a_second_tap_right_after_checking_in_is_ignored(self):
        now = timezone.now()
        record, first = punch(self.company, self.dev, moment=now)
        _, second = punch(self.company, self.dev, moment=now + timedelta(seconds=2))
        self.assertEqual((first, second), ("checked_in", "too_soon"))
        record.refresh_from_db()
        self.assertIsNone(record.check_out)

    def test_a_real_check_out_after_the_gap_still_works(self):
        now = timezone.now()
        punch(self.company, self.dev, moment=now - timedelta(minutes=3))
        record, action = punch(self.company, self.dev, moment=now)
        self.assertEqual(action, "checked_out")
        self.assertIsNotNone(record.check_out)


    def test_a_company_cannot_have_two_work_shifts(self):
        from django.db import IntegrityError, transaction

        from apps.attendance.models import WorkShift

        WorkShift.objects.create(company=self.company)
        with self.assertRaises(IntegrityError), transaction.atomic():
            WorkShift.objects.create(company=self.company)

    def test_shift_for_keeps_returning_the_one_row(self):
        first = service.shift_for(self.company)
        self.assertEqual(service.shift_for(self.company).pk, first.pk)




class TeamPageShowsYouTest(AttendanceTestBase):
    """An admin could not find their own row in the team view."""

    def get(self, username="owner"):
        self.client.login(username=username, password="pass1234")
        return self.client.get(reverse("attendance:team_attendance"))








class PunchPanelLiveCounterTest(AttendanceTestBase):
    """The counter's start time used to be pasted in as an unquoted ISO string,
    which is a syntax error in Alpine, so it never ticked."""




class WeekendWorkNotLateTest(TestCase):
    def test_weekend_punch_is_never_late(self):
        from datetime import date, time
        from types import SimpleNamespace
        from apps.attendance.models import WorkShift
        from apps.attendance.service import lateness_for
        tz = timezone.get_current_timezone()
        for day, expected in ((date(2026, 10, 10), 0), (date(2026, 10, 11), 0), (date(2026, 10, 12), 240)):
            rec = SimpleNamespace(date=day, check_in=timezone.make_aware(datetime.combine(day, time(14, 0)), tz))
            # An unsaved shift, so it carries the default weekly offs (Saturday and Sunday).
            shift = WorkShift(start_time=time(10, 0))
            self.assertEqual(lateness_for(rec, shift), expected)





class HolidayShowsAsHolidayTest(AttendanceTestBase):
    """A company holiday is not an absence and not "no punch"."""


    def test_my_month_marks_the_day_as_rest_with_its_name(self):
        from apps.payroll.models import Holiday

        today = timezone.localdate()
        day = today - timedelta(days=1)
        while day.weekday() >= 5:
            day -= timedelta(days=1)
        if day.month != today.month:
            self.skipTest("the last weekday is in the previous month")
        Holiday.objects.create(company=self.company, date=day, name="Founders day")
        self.client.login(username="dev", password="pass1234")
        page = self.client.get(reverse("attendance:my_attendance"))
        self.assertContains(page, "holiday: Founders day")
