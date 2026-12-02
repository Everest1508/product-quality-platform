"""The Today card on Home: punch in and out from the first page, on any day.

It used to hide Punch in on Saturday and Sunday, so someone opening Home on a
weekend found no way to start their day. The card now follows the company's
weekly off days instead, and a weekly off still lets you punch.
"""
from datetime import datetime, time

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Company, Membership
from apps.attendance import service
from apps.attendance.models import AttendanceRecord

User = get_user_model()


