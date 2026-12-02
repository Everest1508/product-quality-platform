"""The sign-in page: accessibility, the `?next=` hop, and what it must not leak.

This page is reached precisely when something has already gone wrong for the
visitor, so it is the worst place to be ordinary -- a missing label, a control
that only a mouse can reach, or a success that drops you somewhere unrelated
all land hardest here.
"""

import os
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils.html import strip_tags

from apps.accounts.forms import LoginForm
from apps.core.redirects import safe_next

User = get_user_model()


def body(html):
    """The rendered markup with `<style>`/`<script>` removed.

    base.html inlines the entire stylesheet into every page, so `aria-invalid`,
    `<svg` and `h2` all appear there as CSS selectors. Asserting against the
    raw response therefore matches the stylesheet instead of the page and
    passes (or fails) for the wrong reason -- which is exactly what the first
    version of these tests did.
    """
    start = html.find("<body")
    body_html = html[start:] if start != -1 else html
    body_html = re.sub(r"<style\b.*?</style>", "", body_html, flags=re.S)
    body_html = re.sub(r"<script\b.*?</script>", "", body_html, flags=re.S)
    return body_html








class SafeNextTest(TestCase):
    def test_a_plain_path_is_kept(self):
        self.assertEqual(safe_next("/tickets/"), "/tickets/")

    def test_a_relative_path_is_kept(self):
        self.assertEqual(safe_next("team/"), "team/")

    def test_the_protocol_relative_forms_are_rejected(self):
        for hostile in ("//evil.example", "/\\evil.example", "///evil.example"):
            self.assertIsNone(safe_next(hostile), msg=hostile)

    def test_an_absolute_url_to_another_host_is_rejected(self):
        self.assertIsNone(safe_next("http://evil.example/x"))

    def test_its_own_host_is_still_not_trusted(self):
        """This app has no ALLOWED_HOSTS guarantee at this layer; be strict."""
        self.assertIsNone(safe_next("http://testserver/tickets/"))

    def test_empty_and_missing_values_are_none(self):
        for empty in (None, "", "   "):
            self.assertIsNone(safe_next(empty))

