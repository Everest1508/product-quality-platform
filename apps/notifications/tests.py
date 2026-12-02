import json
import types
from unittest import mock

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Company, Membership
from apps.notifications import service
from apps.notifications.models import Notification, PushSubscription
from apps.products.models import Product
from apps.tickets.models import Ticket

User = get_user_model()


class SyncThread:
    """Runs the target when started, so a test can see what a background send did."""

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def sync_threads():
    """Swap the `threading` name inside the service module only. Patching
    `threading.Thread` itself replaces it for every library in the process."""
    return mock.patch.object(service, "threading", types.SimpleNamespace(Thread=SyncThread))


def make(username, company, role="developer"):
    user = User.objects.create_user(username, f"{username}@t.local", "pass1234")
    Membership.objects.create(user=user, company=company, role=role)
    return user


class Base(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Acme", slug="acme")
        self.other = Company.objects.create(name="Other", slug="other")
        self.ann = make("ann", self.company, "owner")
        self.bob = make("bob", self.company)
        self.eve = make("eve", self.other, "owner")


class NotifyTest(Base):
    def test_it_creates_a_row_for_the_recipient(self):
        n = service.notify(user=self.bob, company=self.company, kind="comment", title="Hi", url="/tickets/1/", actor=self.ann)
        self.assertEqual((n.user, n.company, n.actor), (self.bob, self.company, self.ann))
        self.assertFalse(n.is_read)

    def test_you_are_never_notified_of_your_own_action(self):
        self.assertIsNone(service.notify(user=self.ann, company=self.company, kind="comment", title="x", actor=self.ann))
        self.assertEqual(Notification.objects.count(), 0)

    def test_notify_many_sends_one_per_person(self):
        rows = service.notify_many([self.bob, self.bob, self.ann], company=self.company, kind="system", title="x", actor=self.ann)
        self.assertEqual([r.user for r in rows], [self.bob])

    def test_only_site_relative_paths_are_kept(self):
        for bad in ("https://evil.example/x", "//evil.example", "javascript:alert(1)", "/\\evil", ""):
            self.assertEqual(service.safe_path(bad), "", bad)
        self.assertEqual(service.safe_path("/tickets/3/"), "/tickets/3/")

    def test_long_text_is_trimmed_not_rejected(self):
        n = service.notify(user=self.bob, company=self.company, kind="system", title="t" * 500, body="b" * 900)
        self.assertEqual((len(n.title), len(n.body)), (200, 300))


class ViewsTest(Base):
    def setUp(self):
        super().setUp()
        self.mine = service.notify(user=self.bob, company=self.company, kind="comment", title="Mine", url="/tickets/9/")
        self.theirs = service.notify(user=self.ann, company=self.company, kind="comment", title="Hers", url="/tickets/9/")
        self.client.login(username="bob", password="pass1234")










class AssignmentTest(Base):
    def setUp(self):
        super().setUp()
        self.product = Product.objects.create(name="App", slug="app", company=self.company)
        self.ticket = Ticket.objects.create(company=self.company, product=self.product, title="Broken", created_by=self.ann)

    def test_new_assignees_are_told_but_not_the_actor(self):
        self.ticket.set_assignees([self.ann, self.bob], actor=self.ann)
        rows = Notification.objects.filter(kind="assigned")
        self.assertEqual([r.user for r in rows], [self.bob])
        self.assertEqual(rows[0].url, f"/tickets/{self.ticket.pk}/")

    def test_people_already_assigned_are_not_told_again(self):
        self.ticket.set_assignees([self.bob], actor=self.ann)
        self.ticket.set_assignees([self.bob], actor=self.ann)
        self.assertEqual(Notification.objects.filter(kind="assigned").count(), 1)


class PushSubscriptionTest(Base):
    payload = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "k", "auth": "a"}}

    def post(self, data, name="bob"):
        c = Client(); c.login(username=name, password="pass1234")
        return c.post(reverse("notifications:push_subscribe"), json.dumps(data), content_type="application/json")




    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="priv", WEBPUSH_VAPID_SUBJECT="mailto:a@b.c")
    def test_a_push_goes_to_each_subscription_of_the_recipient_only(self):
        PushSubscription.objects.create(user=self.bob, endpoint="https://push.example/b", p256dh="k", auth="a")
        PushSubscription.objects.create(user=self.ann, endpoint="https://push.example/a", p256dh="k", auth="a")
        sent = []
        with mock.patch.object(service, "_send_all", lambda subs, payload: sent.append((subs, payload))), sync_threads():
            service.notify(user=self.bob, company=self.company, kind="comment", title="Hello", actor=self.ann)
        self.assertEqual(len(sent), 1)
        self.assertEqual([s.endpoint for s in sent[0][0]], ["https://push.example/b"])
        self.assertEqual(json.loads(sent[0][1])["title"], "Hello")

    def test_no_keys_means_no_push(self):
        PushSubscription.objects.create(user=self.bob, endpoint="https://push.example/b", p256dh="k", auth="a")
        sent = []
        with mock.patch.object(service, "_send_all", lambda subs, payload: sent.append(1)), sync_threads():
            service.notify(user=self.bob, company=self.company, kind="comment", title="Hello", actor=self.ann)
        self.assertEqual(sent, [])


class LiveDeliveryTest(TransactionTestCase):
    """The row is pushed down the same socket as presence."""

    def setUp(self):
        self.company = Company.objects.create(name="Acme", slug="acme")
        self.bob = make("bob", self.company)
        client = Client(); client.login(username="bob", password="pass1234")
        self.cookie = f"sessionid={client.cookies['sessionid'].value}".encode()

    def test_a_new_notification_arrives_on_the_open_socket(self):
        from core.asgi import application

        async def run():
            comm = WebsocketCommunicator(application, "/ws/presence/", headers=[(b"origin", b"http://localhost"), (b"cookie", self.cookie)])
            connected, _ = await comm.connect()
            self.assertTrue(connected)
            await comm.receive_json_from()  # presence snapshot
            await database_sync_to_async(service.notify)(user=self.bob, company=self.company, kind="comment", title="Ping", url="/tickets/1/")
            msg = await comm.receive_json_from()
            self.assertEqual(msg["event"], "notification")
            self.assertEqual(msg["notification"]["title"], "Ping")
            self.assertEqual(msg["unread"], 1)
            await comm.disconnect()

        async_to_sync(run)()


class KindFilterTest(ViewsTest):
    pass
