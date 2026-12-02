"""A person removed from their team is locked out, not handed a workspace of their own.

Removing a member deletes their Membership. A person with no Membership used to
land in company setup after signing in, where they could open a new company and
own it. They are now stopped at sign-in, and signed out if it happens mid-session.
"""

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.access import NO_WORKSPACE_MESSAGE
from apps.accounts.models import Company, ExternalAccessToken, Membership

User = get_user_model()






