from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import Company, Membership, User
from apps.attendance import corrections
from apps.attendance.models import AttendanceRecord


class ClearCheckOutTest(TestCase):
    def setUp(self):
        self.co = Company.objects.create(name="Acme", slug="acme-clear")
        self.owner = User.objects.create_user("own", password="x")
        self.dev = User.objects.create_user("dev", password="x")
        Membership.objects.create(user=self.owner, company=self.co, role="owner")
        Membership.objects.create(user=self.dev, company=self.co, role="developer")
        self.day = timezone.localdate()
        now = timezone.now() - timedelta(minutes=10)
        self.record = AttendanceRecord.objects.create(
            company=self.co, user=self.dev, date=self.day, check_in=now - timedelta(hours=1), check_out=now)

    def test_still_working_removes_check_out_when_approved(self):
        row = corrections.request_correction(self.dev, self.co, self.day, None, None, "Checked out by mistake", clear_check_out=True)
        self.assertTrue(row.clear_check_out)
        corrections.decide(row.pk, self.owner, True)
        self.record.refresh_from_db()
        self.assertIsNone(self.record.check_out)
        self.assertIsNotNone(self.record.check_in)

    def test_nothing_to_cancel_without_a_check_out(self):
        self.record.check_out = None
        self.record.save()
        with self.assertRaises(corrections.CorrectionError):
            corrections.request_correction(self.dev, self.co, self.day, None, None, "x", clear_check_out=True)
