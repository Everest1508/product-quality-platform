from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import Company, Membership
from apps.dashboards.service import log_activity
from apps.ingestion.models import ErrorGroup
from apps.notifications.models import ReadMark
from apps.products.models import Product, ProductAccess, ProductMilestone
from apps.tickets.models import Ticket, TicketComment
from apps.webapi.tests.test_session import BASE, PW, WebCase

LIST, FILTERS, META = BASE + "tickets/", BASE + "tickets/filters/", BASE + "meta/"


def detail(t):
    return f"{BASE}tickets/{t.pk}/"


def comments(t):
    return f"{BASE}tickets/{t.pk}/comments/"


class TicketCase(WebCase):
    """Acme has two products. Ann owns Acme. dev can open only Aurora; viewer only Zephyr; support nothing."""

    def setUp(self):
        super().setUp()
        U = get_user_model()
        self.dev = U.objects.create_user("dev", "dev@example.com", PW, first_name="Dev", last_name="One")
        self.viewer = U.objects.create_user("vic", "vic@example.com", PW)
        self.support = U.objects.create_user("sue", "sue@example.com", PW)
        self.admin = U.objects.create_user("adm", "adm@example.com", PW)
        for user, role in ((self.dev, "developer"), (self.viewer, "viewer"), (self.support, "support"), (self.admin, "admin")):
            Membership.objects.create(user=user, company=self.acme, role=role)
        self.aum = Product.objects.create(company=self.acme, name="Aurora", slug="aurora", key="AUM")
        self.zep = Product.objects.create(company=self.acme, name="Zephyr", slug="zephyr", key="ZEP")
        ProductAccess.objects.create(company=self.acme, product=self.aum, user=self.dev)
        ProductAccess.objects.create(company=self.acme, product=self.zep, user=self.viewer)

        self.login_page = self.ticket("Login page crashes", self.aum, status="open", priority="critical", ticket_type="bug")
        self.export = self.ticket("Export to CSV", self.aum, status="in_progress", priority="low", ticket_type="feature",
                                  deadline=timezone.now() - timedelta(days=1))
        self.done = self.ticket("Old question", self.aum, status="closed", priority="high", ticket_type="question",
                                deadline=timezone.now() - timedelta(days=9))
        self.secret = self.ticket("Secret Zephyr work", self.zep, status="testing", priority="medium")
        self.loose = self.ticket("No product here", None, status="resolved", priority="medium")
        self.export.assignees.add(self.dev)
        self.login_page.assignees.add(self.ann, self.dev)
        self.secret.assignees.add(self.viewer)

        foreign_product = Product.objects.create(company=self.other, name="Foreign", slug="foreign", key="FOR")
        self.foreign = Ticket.objects.create(company=self.other, product=foreign_product, title="Other company ticket")
        self.stranger = U.objects.create_user("zed", "zed@example.com", PW)
        Membership.objects.create(user=self.stranger, company=self.other, role="owner")
        self.foreign.assignees.add(self.stranger)

    def ticket(self, title, product, **kw):
        return Ticket.objects.create(company=self.acme, title=title, product=product, **kw)

    def as_user(self, user):
        self.c.logout()
        self.c.force_login(user)
        session = self.c.session
        session["active_company_id"] = self.acme.pk
        session.save()

    def ids(self, query=""):
        r = self.c.get(LIST + query)
        self.assertEqual(r.status_code, 200, (query, r.content[:200]))
        return [t["id"] for t in r.json()["results"]]

    def html_ids(self, query=""):
        r = self.client.get("/tickets/list/" + query, HTTP_HX_REQUEST="true")
        self.assertEqual(r.status_code, 200, (query, r.content[:200]))
        return [t.pk for t in r.context["page"]], r.context["page"].paginator.count, r.context["open_count"]

    def same(self, *tickets):
        return sorted(t.pk for t in tickets)


class AccessTest(TicketCase):
    def urls(self):
        return [META, LIST, FILTERS, detail(self.export), comments(self.export)]

    def test_signed_out_is_401_everywhere(self):
        for url in self.urls():
            self.assertError(self.c.get(url), 401, "not_authenticated")
        self.assertFalse(ReadMark.objects.exists())

    def test_each_role_sees_only_its_products(self):
        everything = self.same(self.login_page, self.export, self.done, self.secret, self.loose)
        for user in (self.ann, self.admin):
            self.as_user(user)
            self.assertEqual(sorted(self.ids()), everything)
        for user, seen in ((self.dev, (self.login_page, self.export, self.done, self.loose)),
                           (self.viewer, (self.secret, self.loose)), (self.support, (self.loose,))):
            self.as_user(user)
            self.assertEqual(sorted(self.ids()), self.same(*seen), user.username)
            for t in (self.login_page, self.export, self.done, self.secret, self.loose):
                for url in (detail(t), comments(t)):
                    if t in seen:
                        self.assertEqual(self.c.get(url).status_code, 200, (user.username, url))
                    else:
                        self.assertError(self.c.get(url), 404, "not_found")

    def test_another_company_and_unknown_ids_are_404_and_not_marked_read(self):
        self.as_user(self.ann)
        for url in (detail(self.foreign), comments(self.foreign), BASE + "tickets/999999/",
                    BASE + "tickets/999999999999999999999/", BASE + "tickets/999999999999999999999/comments/"):
            self.assertError(self.c.get(url), 404, "not_found")
        self.assertFalse(ReadMark.objects.exists())

    def test_the_active_company_decides(self):
        Membership.objects.create(user=self.stranger, company=self.acme, role="viewer")
        self.as_user(self.stranger)
        self.assertEqual(self.ids(), [self.loose.pk])
        self.assertError(self.c.get(detail(self.foreign)), 404, "not_found")

    def test_staff_without_a_company(self):
        staff = get_user_model().objects.create_user("root", "", PW, is_staff=True)
        self.c.force_login(staff)
        for url in (LIST, FILTERS, detail(self.export), comments(self.export)):
            self.assertError(self.c.get(url), 403, "no_company")
        self.assertEqual(self.c.get(META).status_code, 200)


class MetaAndFiltersTest(TicketCase):
    def test_meta_follows_the_models(self):
        self.as_user(self.support)
        data = self.c.get(META).json()
        self.assertEqual(sorted(data), ["correction_statuses", "dsr_categories", "dsr_statuses", "error_severities", "error_statuses",
                                        "expense_categories", "lead_statuses", "leave_statuses", "notification_kinds",
                                        "product_environments", "product_icons", "project_stages",
                                        "roles", "rule_actions", "rule_triggers", "survey_statuses", "survey_types",
                                        "ticket_priorities", "ticket_statuses", "ticket_types"])
        self.assertEqual([o["value"] for o in data["ticket_statuses"]], Ticket.Status.values)
        self.assertIn({"value": "in_progress", "label": "In Progress"}, data["ticket_statuses"])
        self.assertEqual([o["value"] for o in data["roles"]], Membership.Role.values)

    def filters(self, user):
        self.as_user(user)
        data = self.c.get(FILTERS).json()
        return [p["name"] for p in data["products"]], sorted(p["id"] for p in data["assignees"])

    def pks(self, *users):
        return sorted(u.pk for u in users)

    def test_options_never_reveal_hidden_products_or_people(self):
        self.assertEqual(self.filters(self.ann), (["Aurora", "Zephyr"], self.pks(self.ann, self.admin, self.dev, self.viewer)))
        # dev: Aurora people (the admins and dev). Not viewer (Zephyr only), not support, nobody from the other company.
        self.assertEqual(self.filters(self.dev), (["Aurora"], self.pks(self.ann, self.admin, self.dev)))
        self.assertEqual(self.filters(self.viewer), (["Zephyr"], self.pks(self.ann, self.admin, self.viewer)))
        # No products: only people on tickets they can see.
        self.assertEqual(self.filters(self.support), ([], []))
        self.loose.assignees.add(self.dev)
        self.assertEqual(self.filters(self.support), ([], self.pks(self.dev)))

    def test_someone_who_left_but_is_still_on_a_visible_ticket_is_offered(self):
        gone = get_user_model().objects.create_user("gone", "gone@example.com", PW)
        self.done.assignees.add(gone)
        self.assertIn(gone.pk, self.filters(self.dev)[1])
        self.assertNotIn(gone.pk, self.filters(self.viewer)[1])


class ListShapeTest(TicketCase):
    def test_one_item(self):
        self.as_user(self.ann)
        item = [t for t in self.c.get(LIST).json()["results"] if t["id"] == self.login_page.pk][0]
        self.assertEqual({k: v for k, v in item.items() if k not in ("created_at", "updated_at")}, {
            "id": self.login_page.pk, "key": "AUM-001", "title": "Login page crashes", "type": "bug", "status": "open",
            "priority": "critical", "product": {"id": self.aum.pk, "name": "Aurora"},
            "assignees": [{"id": self.ann.pk, "name": "Ann Lee"}, {"id": self.dev.pk, "name": "Dev One"}],
            "deadline": None, "is_overdue": False, "is_unread": True,
        })
        self.assertTrue(item["created_at"].endswith("+05:30"), item["created_at"])

    def test_no_product_and_counts(self):
        self.as_user(self.ann)
        data = self.c.get(LIST).json()
        loose = [t for t in data["results"] if t["id"] == self.loose.pk][0]
        self.assertEqual((loose["product"], loose["key"]), (None, f"#{self.loose.pk}"))
        self.assertEqual((data["count"], data["open_count"], data["page"], data["pages"]), (5, 3, 1, 1))
        closed = self.c.get(LIST + "?status=closed").json()
        self.assertEqual((closed["count"], closed["open_count"]), (1, 0))

    def test_listing_does_not_mark_anything_read(self):
        self.as_user(self.ann)
        self.ids()
        self.c.get(comments(self.export))
        self.assertFalse(ReadMark.objects.exists())

    def test_query_count_does_not_grow_with_the_rows(self):
        self.as_user(self.dev)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.ids("?per_page=100")
            return len(ctx)

        few = count()
        for i in range(30):
            self.ticket(f"bulk {i}", self.aum).assignees.add(self.dev, self.ann)
        self.assertEqual(count(), few)
        self.assertLessEqual(few, 10)


class FilterTest(TicketCase):
    def setUp(self):
        super().setUp()
        self.as_user(self.ann)
        self.client.force_login(self.ann)

    def check(self, query, *expected):
        """The API returns exactly these, and the HTML list agrees on the tickets, their order and both counts."""
        data = self.c.get(LIST + query).json()
        got = [t["id"] for t in data["results"]]
        self.assertEqual(sorted(got), self.same(*expected), query)
        self.assertEqual((got, data["count"], data["open_count"]), self.html_ids(query), query)

    def test_each_filter(self):
        everything = (self.login_page, self.export, self.done, self.secret, self.loose)
        self.check("", *everything)
        self.check("?status=open", self.login_page)
        self.check("?priority=medium", self.secret, self.loose)
        self.check("?type=feature", self.export)
        self.check(f"?product={self.zep.pk}", self.secret)
        self.check("?assigned=me", self.login_page)
        self.check("?assigned=unassigned", self.done, self.loose)
        self.check(f"?assigned={self.dev.pk}", self.login_page, self.export)
        self.check("?overdue=1", self.export)  # the closed one is past its date but not overdue
        self.check("?overdue=0", self.export)  # any value turns it on, as on the HTML page
        self.check("?overdue=", *everything)
        self.check("?q=csv", self.export)

    def test_filters_combine(self):
        self.check(f"?product={self.aum.pk}&assigned={self.dev.pk}&priority=low&type=feature&status=in_progress&overdue=1&q=export",
                   self.export)
        self.check(f"?product={self.aum.pk}&q=crash&assigned=me", self.login_page)
        self.check(f"?product={self.zep.pk}&status=open")

    def test_search_by_key(self):
        for q in ("AUM-001", "aum-1", "aum001", "aum 001", "AUM-0001"):
            self.check(f"?q={q}", self.login_page)
        self.check("?q=aum", self.login_page, self.export, self.done)
        self.check(f"?q=%23{self.loose.pk}", self.loose)
        self.check(f"?q=%23{self.export.pk}")  # a ticket with a product is not called #<id>
        for q in ("AUM-", "001", "AUM-999", "AUM-99999999999999999999", "%2399999999999999999999999"):
            self.check(f"?q={q}")

    def test_text_that_looks_like_a_key_still_matches_titles(self):
        other = self.ticket("Support for utf8 names", self.zep)
        self.check("?q=utf8", other)

    def test_key_search_never_reaches_hidden_tickets(self):
        self.as_user(self.dev)
        for q in ("ZEP-001", "zep", "FOR-001"):
            self.assertEqual(self.ids(f"?q={q}"), [], q)

    def test_wrong_values_match_nothing_and_never_crash(self):
        for query in ("?status=zzz", "?priority=zzz", "?type=zzz", "?product=abc", "?product=-1", "?product=999999",
                      "?product=99999999999999999999", "?product=1.5", "?assigned=abc", "?assigned=999999",
                      "?assigned=99999999999999999999", "?product=%C2%B2", f"?product={self.foreign.product_id}",
                      f"?assigned={self.stranger.pk}"):
            self.check(query)

    def test_hidden_product_filter_gives_nothing(self):
        self.as_user(self.dev)
        self.assertEqual(self.ids(f"?product={self.zep.pk}"), [])
        self.assertEqual(self.ids(f"?assigned={self.viewer.pk}"), [])

    def test_product_page_survives_wrong_values_too(self):
        for query in ("?product=abc", "?assigned=abc"):
            self.assertEqual(self.client.get(f"/products/{self.aum.pk}/tickets/" + query).status_code, 200)
        for url in ("/tickets/", "/tickets/?product=abc&assigned=abc", "/tickets/list/?assigned=abc", f"/products/{self.aum.pk}/tickets/kanban/?assigned=abc&sort=priority"):
            self.assertEqual(self.client.get(url).status_code, 200, url)


class SortAndPageTest(TicketCase):
    def setUp(self):
        super().setUp()
        self.as_user(self.ann)
        self.client.force_login(self.ann)

    def sorted_values(self, sort, field):
        got = self.c.get(LIST + f"?sort={sort}").json()["results"]
        self.assertEqual([t["id"] for t in got], self.html_ids(f"?sort={sort}")[0], sort)
        return [t[field] for t in got]

    def test_priority_by_rank(self):
        up = ["low", "medium", "medium", "high", "critical"]
        self.assertEqual(self.sorted_values("priority", "priority"), up)
        self.assertEqual(self.sorted_values("-priority", "priority"), up[::-1])

    def test_status_by_workflow(self):
        up = ["open", "in_progress", "testing", "resolved", "closed"]
        self.assertEqual(self.sorted_values("status", "status"), up)
        self.assertEqual(self.sorted_values("-status", "status"), up[::-1])

    def test_title_created_updated(self):
        titles = sorted(t["title"] for t in self.c.get(LIST).json()["results"])
        self.assertEqual(self.sorted_values("title", "title"), titles)
        self.assertEqual(self.sorted_values("-title", "title"), titles[::-1])
        for key in ("created", "updated"):
            up = self.sorted_values(key, key + "_at")
            self.assertEqual(up, sorted(up))
            self.assertEqual(self.sorted_values("-" + key, key + "_at"), up[::-1])

    def test_default_and_unknown_sort_are_newest_first(self):
        newest = self.ids("?sort=-created")
        for query in ("", "?sort=zzz", "?sort=--priority", "?sort=assignees", "?sort=created_by__password"):
            self.assertEqual(self.ids(query), newest, query)

    def test_ties_go_newest_id_first(self):
        Ticket.objects.update(priority="high", created_at=timezone.now())
        expected = sorted(self.ids(), reverse=True)
        for sort in ("", "priority", "-priority", "created"):
            self.assertEqual(self.ids(f"?sort={sort}"), expected, sort)

    def test_pages(self):
        for i in range(20):
            self.ticket(f"more {i:02d}", self.aum, priority="high")
        first = self.c.get(LIST).json()
        self.assertEqual((len(first["results"]), first["count"], first["pages"], first["page"]), (20, 25, 2, 1))
        self.assertEqual(first["open_count"], 23)  # counted over every match, not just this page
        pages = [self.ids(f"?sort=-priority&per_page=10&page={n}") for n in (1, 2, 3)]
        self.assertEqual([len(p) for p in pages], [10, 10, 5])
        self.assertEqual(len(set(sum(pages, []))), 25)  # nothing repeated or skipped across ties
        for query, size, page in (("?per_page=10", 10, 1), ("?per_page=50", 25, 1), ("?per_page=100", 25, 1),
                                  ("?per_page=7", 20, 1), ("?per_page=100000", 20, 1), ("?page=abc", 20, 1),
                                  ("?page=0", 5, 2), ("?page=-3", 5, 2), ("?page=999", 5, 2)):
            data = self.c.get(LIST + query).json()
            self.assertEqual((len(data["results"]), data["page"]), (size, page), query)
            self.assertEqual([t["id"] for t in data["results"]], self.html_ids(query)[0], query)

    def test_empty(self):
        data = self.c.get(LIST + "?q=nothing-like-this").json()
        self.assertEqual(data, {"results": [], "count": 0, "open_count": 0, "page": 1, "pages": 1})


class DetailTest(TicketCase):
    def test_full_body(self):
        t = self.login_page
        error = ErrorGroup.objects.create(company=self.acme, product=self.aum, fingerprint="f", title="Boom",
                                          first_seen=timezone.now(), last_seen=timezone.now())
        milestone = ProductMilestone.objects.create(company=self.acme, product=self.aum, title="v2", target_date="2026-12-01")
        t.description, t.created_by, t.linked_error_group, t.milestone = "Line 1\n<b>x</b> https://e.com", self.dev, error, milestone
        t.former_assignees = "Old Hand"
        t.save()
        t.watchers.add(self.ann, self.admin)
        log_activity(self.acme, "ticket_created", "Created", actor=self.dev, target_content_type="ticket", target_object_id=t.pk)
        log_activity(self.acme, "ticket_commented", "Commented", actor=self.dev, target_content_type="ticket", target_object_id=t.pk)
        log_activity(self.acme, "ticket_status_changed", "Moved", target_content_type="ticket", target_object_id=t.pk)
        log_activity(self.acme, "ticket_created", "Someone else's", target_content_type="ticket", target_object_id=self.export.pk)
        self.as_user(self.ann)
        data = self.c.get(detail(t)).json()
        self.assertEqual(data["description"], "Line 1\n<b>x</b> https://e.com")  # raw text, not HTML
        self.assertEqual(
            {k: data[k] for k in ("source", "created_by", "former_assignees", "watcher_count", "following", "linked_error_group", "milestone")},
            {"source": "manual", "created_by": {"id": self.dev.pk, "name": "Dev One"}, "former_assignees": "Old Hand",
             "watcher_count": 2, "following": True, "linked_error_group": {"id": error.pk},
             "milestone": {"id": milestone.pk, "name": "v2"}})
        self.assertEqual([(a["title"], a["actor"]) for a in data["activity"]],
                         [("Created", {"id": self.dev.pk, "name": "Dev One"}), ("Moved", None)])
        self.assertEqual((data["key"], data["assignees"][0]["name"]), ("AUM-001", "Ann Lee"))

    def test_empty_values(self):
        self.as_user(self.support)
        data = self.c.get(detail(self.loose)).json()
        self.assertEqual([data[k] for k in ("product", "created_by", "linked_error_group", "milestone", "activity", "assignees",
                                            "following", "watcher_count")], [None, None, None, None, [], [], False, 0])

    def test_error_and_milestone_from_a_hidden_product_are_left_out(self):
        error = ErrorGroup.objects.create(company=self.acme, product=self.zep, fingerprint="z", title="Hidden",
                                          first_seen=timezone.now(), last_seen=timezone.now())
        milestone = ProductMilestone.objects.create(company=self.acme, product=self.zep, title="Secret plan", target_date="2026-12-01")
        Ticket.objects.filter(pk=self.export.pk).update(linked_error_group=error, milestone=milestone)
        self.as_user(self.dev)
        data = self.c.get(detail(self.export)).json()
        self.assertEqual((data["linked_error_group"], data["milestone"]), (None, None))
        self.as_user(self.ann)
        data = self.c.get(detail(self.export)).json()
        self.assertEqual((data["linked_error_group"], data["milestone"]["name"]), ({"id": error.pk}, "Secret plan"))

    def test_opening_marks_read_for_this_person_only(self):
        self.as_user(self.dev)
        self.c.get(detail(self.export))
        self.c.get(detail(self.export))
        self.assertEqual(list(ReadMark.objects.values_list("user_id", "kind", "object_id")),
                         [(self.dev.pk, "ticket", self.export.pk)])

    def test_activity_stops_at_100(self):
        for i in range(105):
            log_activity(self.acme, "ticket_assigned", f"e{i}", target_content_type="ticket", target_object_id=self.export.pk)
        self.as_user(self.ann)
        activity = self.c.get(detail(self.export)).json()["activity"]
        self.assertEqual((len(activity), activity[0]["title"], activity[-1]["title"]), (100, "e0", "e99"))


class CommentsTest(TicketCase):
    def test_oldest_first_with_mentions(self):
        first = TicketComment.objects.create(company=self.acme, ticket=self.export, author=self.ann, body="Hi @DEV\nlook")
        first.mentions.add(self.dev)
        TicketComment.objects.create(company=self.acme, ticket=self.export, author=None, body="from a removed account")
        TicketComment.objects.create(company=self.acme, ticket=self.login_page, author=self.ann, body="other ticket")
        self.as_user(self.dev)
        data = self.c.get(comments(self.export)).json()
        self.assertEqual((data["count"], data["page"], data["pages"]), (2, 1, 1))
        a, b = data["results"]
        self.assertEqual((a["id"], a["author"], a["body"], a["mentions"]),
                         (first.pk, {"id": self.ann.pk, "name": "Ann Lee"}, "Hi @DEV\nlook",
                          [{"id": self.dev.pk, "name": "Dev One", "username": "dev"}]))
        self.assertEqual((b["author"], b["mentions"]), (None, []))

    def test_pages_of_100_and_steady_query_count(self):
        self.as_user(self.ann)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.c.get(comments(self.export)).status_code, 200)
            return len(ctx)

        TicketComment.objects.create(company=self.acme, ticket=self.export, author=self.ann, body="0")
        few = count()
        for i in range(1, 105):
            TicketComment.objects.create(company=self.acme, ticket=self.export, author=self.dev, body=str(i)).mentions.add(self.ann)
        self.assertEqual(count(), few)
        data = self.c.get(comments(self.export)).json()
        self.assertEqual((len(data["results"]), data["count"], data["pages"]), (100, 105, 2))
        self.assertEqual([c["body"] for c in self.c.get(comments(self.export) + "?page=2").json()["results"]],
                         ["100", "101", "102", "103", "104"])
        self.assertEqual(len(self.c.get(comments(self.export) + "?per_page=10").json()["results"]), 10)
