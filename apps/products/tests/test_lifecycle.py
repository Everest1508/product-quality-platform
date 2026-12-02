"""The project lifecycle: phases, who may move a project, the reason, the log and who is told."""

from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import Company, Membership
from apps.notifications.models import Notification
from apps.products import lifecycle as lc
from apps.products.models import Product, ProductAccess, ProjectLogEntry
















