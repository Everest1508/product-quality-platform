"""The toast queue has to survive the trip from a view to the DOM.

79 call sites across the app call `messages.success`/`error` and every one of
them rendered nothing. Two independent bugs, both in `core/base.html`:

  * the seed ran on `alpine:init`, which Alpine dispatches *before* it walks the
    DOM, so the container's state did not exist yet and the `if (container.__x)`
    guard silently did nothing;
  * it then reached into `container.__x.$data`, and `.$data` is a magic string
    that only Alpine's own evaluator understands -- in plain JavaScript it is
    `undefined.messages`, so even a reachable container would have thrown.

The seed is now a JSON payload the container's `x-init` parses, which is the
only place the messages can be handed to Alpine without one of those two traps.
"""

import json

from django.contrib.messages import constants as message_constants
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase
from django.utils import timezone

from apps.accounts.models import Company, Membership, User









class ToastSeedIsWiredTest(TestCase):
    """The seed and the container have to be on the page, in that order."""

    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@test.com", "pass1234")
        self.company = Company.objects.create(name="Acme", slug="acme")
        Membership.objects.create(user=self.user, company=self.company, role="owner")
        self.client.login(username="alice", password="pass1234")

    def get_html(self, path):
        return self.client.get(path).content.decode()

    def add_policy(self):
        """POST a policy, then read the page the redirect points at.

        Deliberately not `follow=True`: the test client would consume the queued
        message rendering the redirect, and the page fetched afterwards would
        carry an empty queue -- which is exactly what makes a toast test pass
        for the wrong reason.
        """
        response = self.client.post(
            "/leave/policies/add/",
            {
                "name": "Casual",
                "max_days_per_year": "12",
                "max_consecutive_days": "3",
                "is_paid": "on",
                "color": "green",
            },
        )
        self.assertEqual(response.status_code, 302)
        return self.get_html(response.url)


    def test_no_seed_tag_when_there_is_nothing_to_say(self):
        """An empty queue must not ship an empty script block."""
        html = self.get_html("/leave/")
        self.assertNotIn('id="toast-seed"', html)






