from datetime import timedelta
from unittest import mock

from django.utils import timezone

from apps.accounts.models import Membership
from apps.dashboards.models import ActivityLog
from apps.notifications.models import Notification, ReadMark
from apps.tickets.models import Ticket, TicketComment
from apps.webapi.tests.test_session import BASE
from apps.webapi.tests.test_tickets import LIST, TicketCase, detail

PEOPLE, BULK = BASE + "tickets/people/", BASE + "tickets/bulk-delete/"


def url(t, action):
    return f"{BASE}tickets/{t.pk}/{action}/"


class WriteCase(TicketCase):
    def as_user(self, user):
        super().as_user(user)
        self.token_value = self.c.get(BASE + "session/").cookies["csrftoken"].value

    def send(self, method, address, data=None, token=True):
        extra = {"HTTP_X_CSRFTOKEN": self.token_value} if token else {}
        return getattr(self.c, method)(address, {} if data is None else data, format="json", **extra)

    def every_write(self, t):
        return [("patch", detail(t), {"title": "hacked"}), ("delete", detail(t), None),
                ("post", url(t, "status"), {"status": "closed"}), ("post", url(t, "priority"), {"priority": "low"}),
                ("post", url(t, "assign"), {"assignees": []}), ("post", url(t, "deadline"), {"deadline": None}),
                ("post", url(t, "follow"), {"following": True}), ("post", url(t, "comments"), {"body": "hi"})]

    def snapshot(self):
        return (list(Ticket.objects.order_by("pk").values("pk", "title", "status", "priority", "deadline")),
                list(Ticket.assignees.through.objects.order_by("pk").values_list("ticket_id", "user_id")),
                Ticket.watchers.through.objects.count(), TicketComment.objects.count(), ActivityLog.objects.count(),
                Notification.objects.count())

    def events(self, t):
        return list(ActivityLog.objects.filter(target_object_id=t.pk).order_by("pk").values_list("event_type", flat=True))

    def told(self, user):
        return list(Notification.objects.filter(user=user).order_by("pk").values_list("kind", flat=True))


class WriteAccessTest(WriteCase):
    def all_writes(self, t):
        return self.every_write(t) + [("post", LIST, {"title": "x"}), ("post", BULK, {"ids": [t.pk]})]

    def test_signed_out_is_401_and_changes_nothing(self):
        before = self.snapshot()
        self.token_value = self.c.get(BASE + "session/").cookies["csrftoken"].value
        for method, address, data in self.all_writes(self.export):
            self.assertError(self.send(method, address, data), 401, "not_authenticated")
        self.assertEqual(self.snapshot(), before)

    def test_every_write_needs_the_csrf_token(self):
        self.as_user(self.ann)
        before = self.snapshot()
        for method, address, data in self.all_writes(self.export):
            self.assertError(self.send(method, address, data, token=False), 403, "csrf_failed")
        self.assertEqual(self.snapshot(), before)

    def test_hidden_other_company_and_unknown_tickets_are_404(self):
        self.as_user(self.dev)  # dev cannot open Zephyr
        before = self.snapshot()
        for t in (self.secret, self.foreign, Ticket(pk=999999)):
            for method, address, data in self.every_write(t):
                self.assertError(self.send(method, address, data), 404, "not_found")
        r = self.send("post", BULK, {"ids": [self.secret.pk, self.foreign.pk, 999999]})
        self.assertEqual(r.json(), {"deleted": 0})
        self.assertEqual(self.snapshot(), before)

    def test_viewer_may_change_a_ticket_they_can_open_as_on_the_html_page(self):
        self.as_user(self.viewer)
        self.assertEqual(self.send("post", url(self.secret, "status"), {"status": "open"}).status_code, 200)


class CreateTest(WriteCase):
    def create(self, **data):
        return self.send("post", LIST, {"title": "New one", **data})

    def test_minimum(self):
        self.as_user(self.support)
        with mock.patch("apps.tickets.service.notify_ticket_created") as discord:
            r = self.create()
        self.assertEqual(r.status_code, 201, r.content)
        t = Ticket.objects.get(pk=r.json()["id"])
        self.assertEqual((t.company, t.created_by, t.source, t.ticket_type, t.priority, t.status, t.product),
                         (self.acme, self.support, "manual", "bug", "medium", "open", None))
        self.assertEqual((r.json()["key"], r.json()["warning"]), (f"#{t.pk}", None))
        discord.assert_called_once()
        self.assertEqual(self.events(t), ["ticket_created"])

    def test_everything_and_the_people_without_access_are_left_out_with_a_warning(self):
        self.as_user(self.dev)
        r = self.create(title="  Padded  ", description="a\nb", type="feature", priority="high", product=self.aum.pk,
                        assignees=[self.ann.pk, self.viewer.pk], deadline="2027-01-02T10:00:00+05:30")
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()
        self.assertEqual((data["title"], data["key"], data["deadline"], [p["id"] for p in data["assignees"]]),
                         ("Padded", "AUM-004", "2027-01-02T10:00:00+05:30", [self.ann.pk]))
        self.assertEqual(data["warning"], "Not assigned (no access to Aurora): vic.")
        self.assertEqual((self.told(self.ann), self.told(self.viewer)), (["assigned"], []))

    def test_bad_input_creates_nothing(self):
        self.as_user(self.dev)
        count = Ticket.objects.count()
        for field, data in (("title", {"title": ""}), ("title", {"title": "   "}), ("title", {"title": "x" * 501}),
                            ("title", {"title": None}), ("type", {"type": "epic"}), ("priority", {"priority": "urgent"}),
                            ("product", {"product": self.zep.pk}), ("product", {"product": self.foreign.product_id}),
                            ("product", {"product": 10**30}), ("product", {"product": "abc"}),
                            ("assignees", {"assignees": [self.stranger.pk]}), ("assignees", {"assignees": [999999]}),
                            ("assignees", {"assignees": "me"}), ("assignees", {"assignees": [10**30]}),
                            ("deadline", {"deadline": "tomorrow"})):
            r = self.create(**data)
            self.assertError(r, 400, "invalid")
            self.assertIn(field, r.json()["fields"], data)
        self.assertError(self.send("post", LIST, ["x"]), 400, "invalid")
        self.assertEqual(Ticket.objects.count(), count)


class EditTest(WriteCase):
    def test_only_what_is_sent_changes(self):
        self.as_user(self.dev)
        self.export.description = "keep me"
        self.export.save()
        r = self.send("patch", detail(self.export), {"title": "Renamed"})
        self.assertEqual((r.status_code, r.json()["title"], r.json()["warning"]), (200, "Renamed", None))
        self.export.refresh_from_db()
        self.assertEqual((self.export.description, self.export.priority, self.export.status, [u.pk for u in self.export.assignees.all()]),
                         ("keep me", "low", "in_progress", [self.dev.pk]))
        self.assertIsNotNone(self.export.deadline)
        self.assertEqual(self.events(self.export), ["ticket_updated"])

    def test_all_fields_and_new_assignees_are_told(self):
        self.as_user(self.dev)
        r = self.send("patch", detail(self.export), {"description": "", "type": "bug", "priority": "critical",
                                                     "assignees": [self.ann.pk, self.dev.pk], "deadline": None})
        self.assertEqual((r.json()["priority"], r.json()["type"], r.json()["deadline"], r.json()["status"]),
                         ("critical", "bug", None, "in_progress"))
        self.assertEqual(self.told(self.ann), ["assigned"])

    def test_empty_patch_does_nothing(self):
        self.as_user(self.ann)
        before = self.snapshot()
        self.assertEqual(self.send("patch", detail(self.export), {}).status_code, 200)
        self.assertEqual(self.snapshot(), before)

    def test_refused_values_change_nothing(self):
        self.as_user(self.ann)
        before = self.snapshot()
        for field, data in (("status", {"status": "closed"}), ("product", {"product": self.zep.pk}),
                            ("title", {"title": ""}), ("priority", {"priority": "urgent", "title": "no"}),
                            ("assignees", {"assignees": [self.viewer.pk], "title": "no"}),  # cannot open Aurora
                            ("assignees", {"assignees": [self.stranger.pk]})):
            r = self.send("patch", detail(self.export), data)
            self.assertError(r, 400, "invalid")
            self.assertIn(field, r.json()["fields"], data)
        self.assertEqual(self.snapshot(), before)

    def test_someone_already_on_the_ticket_can_stay_even_without_access(self):
        self.export.assignees.add(self.viewer)
        self.as_user(self.ann)
        r = self.send("patch", detail(self.export), {"assignees": [self.viewer.pk, self.dev.pk]})
        self.assertEqual(r.status_code, 200, r.content)


class ActionTest(WriteCase):
    def test_status_does_everything_the_html_page_does(self):
        self.export.watchers.add(self.ann)
        self.export.created_at = timezone.now()
        self.as_user(self.dev)
        with mock.patch("apps.tickets.service.notify_ticket_status_changed") as discord, \
                mock.patch("apps.dsr.service.auto_log_ticket_dsr") as dsr:
            r = self.send("post", url(self.export, "status"), {"status": "resolved"})
            again = self.send("post", url(self.export, "status"), {"status": "resolved"})
        self.assertEqual((r.status_code, r.json()["status"], again.status_code), (200, "resolved", 200))
        discord.assert_called_once()
        dsr.assert_called_once()
        self.assertEqual(self.told(self.ann), ["comment"])
        self.assertEqual(self.events(self.export), ["ticket_status_changed"])

    def test_status_warning_is_passed_on(self):
        self.as_user(self.dev)
        with mock.patch("apps.dsr.service.needs_time_notice", return_value="Add your time."):
            self.assertEqual(self.send("post", url(self.export, "status"), {"status": "resolved"}).json()["warning"], "Add your time.")

    def test_bad_status(self):
        self.as_user(self.ann)
        for data in ({"status": "done"}, {}, {"status": 5}, {"status": None}, ["open"]):
            r = self.send("post", url(self.export, "status"), data)
            self.assertError(r, 400, "invalid_status")
            self.assertIn("is not a valid status", r.json()["message"])

    def test_a_status_that_is_not_valid_text_is_a_plain_400(self):
        self.as_user(self.ann)
        r = self.c.generic("POST", url(self.export, "status"), rb'{"status":"\ud800"}', content_type="application/json",
                           HTTP_X_CSRFTOKEN=self.token_value)
        self.assertError(r, 400, "invalid_status")

    def test_priority(self):
        self.as_user(self.ann)
        for _ in range(2):
            self.assertEqual(self.send("post", url(self.export, "priority"), {"priority": "high"}).json()["priority"], "high")
        self.assertEqual(self.events(self.export), ["ticket_priority_changed"])
        self.assertError(self.send("post", url(self.export, "priority"), {"priority": "x"}), 400, "invalid")

    def test_assign_moves_open_and_assigned_like_the_html_page(self):
        t = self.ticket("fresh", self.aum)
        self.as_user(self.ann)
        r = self.send("post", url(t, "assign"), {"assignees": [self.dev.pk]})
        self.assertEqual((r.json()["status"], [p["id"] for p in r.json()["assignees"]]), ("assigned", [self.dev.pk]))
        self.send("post", url(t, "assign"), {"assignees": [self.dev.pk]})  # no change, no second history line
        r = self.send("post", url(t, "assign"), {"assignees": []})
        self.assertEqual((r.json()["status"], r.json()["assignees"]), ("open", []))
        self.assertEqual((self.events(t), self.told(self.dev)), (["ticket_assigned", "ticket_assigned"], ["assigned"]))
        for bad in ([self.viewer.pk], [self.stranger.pk]):
            self.assertError(self.send("post", url(t, "assign"), {"assignees": bad}), 400, "invalid")
        self.assertError(self.send("post", url(t, "assign"), {}), 400, "invalid")

    def test_deadline(self):
        self.as_user(self.ann)
        r = self.send("post", url(self.login_page, "deadline"), {"deadline": "2027-03-04T09:30:00Z"})
        self.assertEqual(r.json()["deadline"], "2027-03-04T15:00:00+05:30")
        self.assertEqual(ActivityLog.objects.latest("pk").description, "2027-03-04 3:00 PM")
        self.assertIsNone(self.send("post", url(self.login_page, "deadline"), {"deadline": None}).json()["deadline"])
        for bad in ({}, {"deadline": "soon"}, {"deadline": "2027-13-40T00:00:00Z"}, {"deadline": "0001-01-01T00:00:00"},
                    {"deadline": "9999-12-31T23:59:59Z"}):
            self.assertError(self.send("post", url(self.login_page, "deadline"), bad), 400, "invalid")

    def test_follow_is_not_a_toggle(self):
        self.as_user(self.dev)
        for _ in range(2):
            self.assertEqual(self.send("post", url(self.export, "follow"), {"following": True}).json(),
                             {"following": True, "watcher_count": 1})
        self.assertEqual(self.send("post", url(self.export, "follow"), {"following": False}).json(),
                         {"following": False, "watcher_count": 0})
        self.assertEqual(self.events(self.export), ["ticket_followed", "ticket_unfollowed"])

    def test_comment_mentions_and_notices(self):
        self.export.watchers.add(self.admin)
        self.as_user(self.dev)
        r = self.send("post", url(self.export, "comments"), {"body": "  @ann look, @vic too\n "})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["body"], r.json()["author"]["id"], [m["username"] for m in r.json()["mentions"]]),
                         ("@ann look, @vic too", self.dev.pk, ["ann"]))  # vic cannot open Aurora
        self.assertEqual((self.told(self.ann), self.told(self.admin), self.told(self.viewer), self.told(self.dev)),
                         (["mention"], ["comment"], [], []))
        for bad in ({}, {"body": ""}, {"body": " \n "}, {"body": None}):
            self.assertError(self.send("post", url(self.export, "comments"), bad), 400, "invalid")
        self.assertEqual(TicketComment.objects.count(), 1)

    def test_writes_queue_no_messages_and_do_not_mark_read(self):
        self.as_user(self.ann)
        for method, address, data in self.every_write(self.export):
            if method != "delete":
                r = self.send(method, address, data)
                self.assertLess(r.status_code, 300, (address, r.content))
                self.assertNotIn("messages", r.cookies)
        self.assertFalse(ReadMark.objects.exists())

    def test_history_includes_types_outside_the_models_list(self):
        self.as_user(self.ann)
        self.send("patch", detail(self.export), {"title": "t2"})
        self.send("post", url(self.export, "priority"), {"priority": "high"})
        self.assertEqual([a["event_type"] for a in self.c.get(detail(self.export)).json()["activity"]],
                         ["ticket_updated", "ticket_priority_changed"])


class DeleteTest(WriteCase):
    def test_only_admins_and_the_creator(self):
        self.export.created_by = self.dev
        self.export.save()
        self.as_user(self.dev)
        self.assertTrue(self.c.get(detail(self.export)).json()["can_delete"])
        self.assertFalse(self.c.get(detail(self.login_page)).json()["can_delete"])
        r = self.send("delete", detail(self.login_page))
        self.assertError(r, 403, "forbidden")
        self.assertEqual(r.json()["message"], "You can only delete tickets you created.")
        self.assertEqual(self.send("delete", detail(self.export)).status_code, 204)
        self.assertEqual(self.events(self.export), ["ticket_deleted"])
        self.assertError(self.send("delete", detail(self.export)), 404, "not_found")
        for user in (self.ann, self.admin):
            self.as_user(user)
            self.assertTrue(self.c.get(detail(self.secret)).json()["can_delete"])
        self.assertEqual(self.send("delete", detail(self.secret)).status_code, 204)

    def test_bulk_deletes_only_what_is_allowed(self):
        Ticket.objects.filter(pk=self.export.pk).update(created_by=self.dev)
        self.as_user(self.dev)
        r = self.send("post", BULK, {"ids": [self.export.pk, self.login_page.pk, self.secret.pk, self.foreign.pk]})
        self.assertEqual(r.json(), {"deleted": 1})
        self.assertEqual(Ticket.objects.count(), 5)
        for bad in ({}, {"ids": []}, {"ids": ["a"]}, {"ids": list(range(1, 102))}, {"ids": [10**30]}):
            self.assertError(self.send("post", BULK, bad), 400, "invalid")


class PeopleTest(WriteCase):
    def people(self, query=""):
        r = self.c.get(PEOPLE + query)
        self.assertEqual(r.status_code, 200, r.content)
        return sorted(p["username"] for p in r.json()["people"])

    def test_who_can_be_assigned(self):
        self.as_user(self.dev)
        self.assertEqual(self.people(f"?product={self.aum.pk}"), ["adm", "ann", "dev"])
        self.assertEqual(self.people(), ["adm", "ann", "dev", "sue", "vic"])  # as the HTML create form offers
        for bad in (self.zep.pk, self.foreign.product_id, "abc", "99999999999999999999", "-1"):
            self.assertError(self.c.get(PEOPLE + f"?product={bad}"), 404, "not_found")

    def test_signed_out(self):
        self.assertError(self.c.get(PEOPLE), 401, "not_authenticated")


class HtmlEditPageTest(WriteCase):
    """The edit page used to offer, and accept, every account on the whole install."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.ann)

    def submit(self, *assignees):
        return self.client.post(f"/tickets/{self.export.pk}/edit/", {
            "title": "t", "ticket_type": "bug", "priority": "low", "status": "in_progress",
            "assignees": [u.pk for u in assignees]})

    def test_people_from_other_companies_are_neither_offered_nor_accepted(self):
        page = self.client.get(f"/tickets/{self.export.pk}/edit/")
        offered = set(page.context["form"].fields["assignees"].queryset)
        self.assertNotIn(self.stranger, offered)
        self.submit(self.stranger)
        self.assertNotIn(self.stranger, self.export.assignees.all())

    def test_a_current_assignee_who_left_can_stay_and_new_ones_are_told(self):
        Membership.objects.filter(user=self.dev).delete()
        self.assertEqual(self.submit(self.dev, self.admin).status_code, 302)
        self.assertEqual(set(self.export.assignees.all()), {self.dev, self.admin})
        self.assertEqual(self.told(self.admin), ["assigned"])
