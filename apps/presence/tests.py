from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, TransactionTestCase

from apps.accounts.models import Company, Membership
from apps.presence import service
from apps.presence.models import PresenceSession

User = get_user_model()


class ActivityLabelTest(TestCase):
    """The label comes from the path, so a client cannot choose its own."""

    def test_known_paths(self):
        cases = {
            "/tickets/": "Browsing tickets",
            "/tickets/14/": "Viewing ticket #14",
            "/errors/7/": "Looking at error group #7",
            "/dsr/": "Filling in the DSR",
            "/attendance/team/": "Checking team attendance",
            "/dashboards/": "On the home dashboard",
            "/": "On the home dashboard",
        }
        for path, label in cases.items():
            self.assertEqual(service.activity_for(path), label, path)

    def test_payroll_is_not_described(self):
        self.assertEqual(service.activity_for("/payroll/profiles/"), "In an admin area")

    def test_product_pages_name_no_product(self):
        self.assertEqual(service.activity_for("/products/9/"), "Browsing products")

    def test_unknown_path_is_generic(self):
        self.assertEqual(service.activity_for("/something/else/"), "Using the app")


class PresenceSocketTest(TransactionTestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Acme", slug="acme")
        self.other = Company.objects.create(name="Other", slug="other")
        self.ann = User.objects.create_user("ann", password="pass1234", first_name="Ann")
        self.bob = User.objects.create_user("bob", password="pass1234")
        self.eve = User.objects.create_user("eve", password="pass1234")
        Membership.objects.create(user=self.ann, company=self.company, role="admin")
        Membership.objects.create(user=self.bob, company=self.company, role="developer")
        Membership.objects.create(user=self.eve, company=self.other, role="owner")

        # Log in here, in sync code: the test client touches the database, which
        # an async test body must not do directly.
        self.cookies = {}
        for name in ("ann", "bob", "eve"):
            # One client each: logging out of a shared client deletes the session
            # the previous cookie points at.
            client = Client()
            client.login(username=name, password="pass1234")
            self.cookies[name] = f"sessionid={client.cookies['sessionid'].value}".encode()

    def cookie(self, username):
        return self.cookies[username]

    def communicator(self, username=None, origin=b"http://localhost"):
        from core.asgi import application

        headers = [(b"origin", origin)]
        if username:
            headers.append((b"cookie", self.cookie(username)))
        return WebsocketCommunicator(application, "/ws/presence/", headers=headers)

    def test_anonymous_is_refused(self):
        async def run():
            comm = self.communicator()
            connected, code = await comm.connect()
            self.assertFalse(connected)
            self.assertEqual(code, 4401)

        async_to_sync(run)()

    def test_removed_member_is_disconnected_on_next_ping(self):
        async def run():
            comm = self.communicator("bob")
            connected, _ = await comm.connect()
            self.assertTrue(connected)
            await comm.receive_json_from()
            await database_sync_to_async(
                Membership.objects.filter(user=self.bob, company=self.company).delete
            )()
            await comm.send_json_to({"type": "ping"})
            msg = await comm.receive_output()
            self.assertEqual(msg["type"], "websocket.close")
            self.assertEqual(msg["code"], 4403)
            await comm.disconnect()  # the server runs disconnect() after the close
            self.assertFalse(
                await database_sync_to_async(PresenceSession.objects.filter(user=self.bob).exists)()
            )

        async_to_sync(run)()

    def test_a_foreign_origin_is_refused_even_with_a_valid_session(self):
        async def run():
            comm = self.communicator("ann", origin=b"https://evil.example")
            connected, _ = await comm.connect()
            self.assertFalse(connected)

        async_to_sync(run)()

    def test_connect_sends_a_snapshot_with_the_user(self):
        async def run():
            comm = self.communicator("ann")
            connected, _ = await comm.connect()
            self.assertTrue(connected)
            msg = await comm.receive_json_from()
            self.assertEqual(msg["event"], "presence")
            self.assertEqual([u["username"] for u in msg["users"]], ["ann"])
            self.assertEqual(msg["users"][0]["status"], "online")
            await comm.disconnect()

        async_to_sync(run)()

    def test_a_check_in_and_a_check_out_reach_colleagues_at_once(self):
        from datetime import timedelta

        from channels.db import database_sync_to_async
        from django.utils import timezone

        from apps.attendance.models import AttendanceRecord, punch

        bob = get_user_model().objects.get(username="bob")
        company = Membership.objects.get(user=bob).company

        async def run():
            ann, bobs = self.communicator("ann"), self.communicator("bob")
            await ann.connect()
            await ann.receive_json_from()
            await bobs.connect()
            await ann.receive_json_from()  # ann hears that bob joined

            async def seen():
                update = await ann.receive_json_from()
                return next(u for u in update["users"] if u["username"] == "bob")["clocked_in_at"]

            await database_sync_to_async(punch)(company, bob, timezone.now() - timedelta(minutes=2))
            self.assertIsNotNone(await seen())
            await database_sync_to_async(punch)(company, bob)
            self.assertIsNone(await seen())
            # Another day's record says nothing about now.
            await database_sync_to_async(AttendanceRecord.objects.create)(
                company=company, user=bob, date=timezone.localdate() - timedelta(days=3))
            self.assertTrue(await ann.receive_nothing())
            await ann.disconnect()
            await bobs.disconnect()

        async_to_sync(run)()

    def test_activity_is_labelled_by_the_server_and_seen_by_colleagues(self):
        async def run():
            ann = self.communicator("ann")
            bob = self.communicator("bob")
            await ann.connect()
            await ann.receive_json_from()
            await bob.connect()
            await bob.receive_json_from()
            await ann.receive_json_from()  # ann hears that bob joined

            await bob.send_json_to(
                {"type": "activity", "path": "/tickets/4/", "active": True, "activity": "Hacking the planet"}
            )
            update = await ann.receive_json_from()
            bob_row = next(u for u in update["users"] if u["username"] == "bob")
            self.assertEqual(bob_row["activity"], "Viewing ticket #4")
            await ann.disconnect()
            await bob.disconnect()

        async_to_sync(run)()

    def test_an_inactive_tab_shows_as_away(self):
        async def run():
            comm = self.communicator("ann")
            await comm.connect()
            await comm.receive_json_from()
            await comm.send_json_to({"type": "activity", "path": "/dsr/", "active": False})
            update = await comm.receive_json_from()
            self.assertEqual(update["users"][0]["status"], "away")
            await comm.disconnect()

        async_to_sync(run)()

    def test_other_companies_are_never_listed(self):
        async def run():
            ann = self.communicator("ann")
            eve = self.communicator("eve")
            await ann.connect()
            await ann.receive_json_from()
            await eve.connect()
            eve_snapshot = await eve.receive_json_from()
            self.assertEqual([u["username"] for u in eve_snapshot["users"]], ["eve"])
            self.assertTrue(await ann.receive_nothing())
            await ann.disconnect()
            await eve.disconnect()

        async_to_sync(run)()

    def test_leaving_removes_the_session(self):
        async def run():
            comm = self.communicator("ann")
            await comm.connect()
            await comm.receive_json_from()
            self.assertEqual(await database_sync_to_async(PresenceSession.objects.count)(), 1)
            await comm.disconnect()
            self.assertEqual(await database_sync_to_async(PresenceSession.objects.count)(), 0)

        async_to_sync(run)()

    def test_a_stale_session_is_not_listed(self):
        from datetime import timedelta

        from django.utils import timezone

        PresenceSession.objects.create(
            company=self.company, user=self.bob, channel_name="gone",
            last_seen=timezone.now() - timedelta(minutes=2),
        )
        PresenceSession.objects.filter(channel_name="gone").update(
            last_seen=timezone.now() - timedelta(minutes=2)
        )
        self.assertEqual(service.snapshot(self.company), [])









class PresenceTicketTest(PresenceSocketTest):
    """A page on another host has no session cookie here; a short-lived ticket stands in for it."""

    def communicator_with(self, query):
        from core.asgi import application

        return WebsocketCommunicator(application, f"/ws/presence/?{query}", headers=[(b"origin", b"http://localhost")])

    def test_ticket_opens_the_socket_without_a_cookie(self):
        ticket = service.make_ticket(self.ann, self.company.pk)

        async def run():
            comm = self.communicator_with(f"ticket={ticket}")
            connected, _ = await comm.connect()
            self.assertTrue(connected)
            self.assertEqual((await comm.receive_json_from())["event"], "presence")
            await comm.disconnect()

        async_to_sync(run)()

    def test_bad_ticket_is_refused(self):
        async def run():
            comm = self.communicator_with("ticket=nope")
            connected, code = await comm.connect()
            self.assertFalse(connected)
            self.assertEqual(code, 4401)

        async_to_sync(run)()

    def test_ticket_for_a_company_the_user_left_is_refused(self):
        ticket = service.make_ticket(self.ann, self.other.pk)  # ann is not in "other"
        self.assertIsNone(service.read_ticket(ticket))

    def test_ticket_endpoint_needs_sign_in(self):
        self.assertEqual(Client().post("/api/web/v1/presence/ticket/", HTTP_HOST="localhost").status_code, 401)
