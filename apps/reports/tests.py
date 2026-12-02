import csv
import io

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from apps.accounts.models import Company, Membership
from apps.leads.models import Lead
from apps.products.models import Product
from apps.tickets.models import Ticket

from .registry import REPORTS

User = get_user_model()







