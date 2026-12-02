import io
import json
import urllib.error
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.mail import EmailMessage, send_mail
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Company, Membership
from apps.appauth import mailflare_backend as mb
from apps.appauth.models import MailLog, MailflareConfig

BACKEND = {"EMAIL_BACKEND": "apps.appauth.mailflare_backend.MailflareEmailBackend",
           "DEFAULT_FROM_EMAIL": "CardSnap <no-reply@acme.test>", "DEBUG": False}
CFG = mb.Config("https://mf.test/api/v1/send", "SECRET-KEY-123", "box-1", "no-reply@acme.test", "env")


@override_settings(**BACKEND)
class BackendTest(TestCase):
    def send(self, **kw):
        return send_mail("Hi", "Body", None, ["a@x.com"], **kw)

    def test_posts_the_documented_payload_and_bearer_key(self):
        with mock.patch.object(mb, "load_config", return_value=CFG), \
             mock.patch.object(mb._opener, "open") as op:
            msg = EmailMessage("Hi", "Body", None, ["a@x.com"], bcc=["b@x.com"], cc=["c@x.com"])
            self.assertEqual(mb.MailflareEmailBackend().send_messages([msg]), 1)
        req = op.call_args[0][0]
        self.assertEqual(req.full_url, "https://mf.test/api/v1/send")
        self.assertEqual(req.get_header("Authorization"), "Bearer SECRET-KEY-123")
        self.assertEqual(json.loads(req.data), {
            "mailboxId": "box-1", "from": "CardSnap <no-reply@acme.test>", "to": ["a@x.com"],
            "cc": ["c@x.com"], "bcc": ["b@x.com"], "subject": "Hi", "text": "Body"})

    def test_saved_ui_mailbox_is_used_as_sender_without_env(self):
        ui = mb.Config(CFG.url, CFG.key, CFG.mailbox_id, "hello@acme.test", "ui")  # DEFAULT_FROM_EMAIL is no-reply@
        with mock.patch.object(mb, "load_config", return_value=ui), mock.patch.object(mb._opener, "open") as op:
            self.send()
        self.assertEqual(json.loads(op.call_args[0][0].data)["from"], "CardSnap <hello@acme.test>")
        with mock.patch.object(mb, "load_config", return_value=ui), mock.patch.object(mb._opener, "open"):
            with self.assertRaises(mb.MailflareError):  # an explicit other sender is still refused
                send_mail("Hi", "Body", "other@evil.test", ["a@x.com"])

    def test_wrong_from_address_fails_clearly_without_calling_the_api(self):
        with mock.patch.object(mb, "load_config", return_value=CFG), mock.patch.object(mb._opener, "open") as op:
            with self.assertRaisesMessage(mb.MailflareError, "not the allowed Mailflare mailbox"):
                send_mail("Hi", "Body", "other@evil.test", ["a@x.com"])
        op.assert_not_called()

    def test_api_error_is_reported_without_the_key(self):
        err = urllib.error.HTTPError("u", 401, "x", {}, io.BytesIO(b'{"error":"bad key"}'))
        with mock.patch.object(mb, "load_config", return_value=CFG), mock.patch.object(mb._opener, "open", side_effect=err):
            with self.assertRaises(mb.MailflareError) as cm:
                self.send()
        self.assertIn("401", str(cm.exception))
        self.assertNotIn("SECRET-KEY-123", str(cm.exception))

    def test_fail_silently_and_not_configured(self):
        with mock.patch.object(mb, "load_config", return_value=None):
            self.assertEqual(self.send(fail_silently=True), 0)
            with self.assertRaisesMessage(mb.MailflareError, "not configured"):
                self.send()




@override_settings(**BACKEND)
class MailLogTest(TestCase):
    def test_sends_and_failures_are_counted_without_secrets(self):
        with mock.patch.object(mb, "load_config", return_value=CFG), mock.patch.object(mb._opener, "open"):
            send_mail("Welcome", "Body", None, ["a@x.com"])
        with mock.patch.object(mb, "load_config", return_value=CFG):
            with self.assertRaises(mb.MailflareError):
                send_mail("Bad", "Body", "other@evil.test", ["b@x.com"])
        self.assertEqual(list(MailLog.objects.order_by("id").values_list("status", "to_addrs", "subject")),
                         [("sent", "a@x.com", "Welcome"), ("failed", "b@x.com", "Bad")])
        self.assertNotIn("SECRET-KEY-123", "".join(MailLog.objects.values_list("error", flat=True)))

