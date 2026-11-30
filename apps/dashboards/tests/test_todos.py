from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Company, Membership, User

from apps.dashboards.models import Todo


class TodoTest(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Acme")
        self.me = User.objects.create_user("me", password="x")
        self.other = User.objects.create_user("other", password="x")
        for u in (self.me, self.other):
            Membership.objects.create(user=u, company=self.company, role="viewer")
        self.client.force_login(self.me)
        s = self.client.session
        s["active_company_id"] = self.company.pk
        s.save()

    def test_add_toggle_delete_and_privacy(self):
        self.client.post(reverse("dashboards:todos"), {"text": "ship it"})
        t = Todo.objects.get(user=self.me)
        theirs = Todo.objects.create(user=self.other, text="secret")
        self.assertEqual(self.client.post(reverse("dashboards:todo_toggle", args=[theirs.pk])).status_code, 404)
        self.client.post(reverse("dashboards:todo_toggle", args=[t.pk]))
        t.refresh_from_db()
        self.assertTrue(t.done)
        self.assertNotContains(self.client.get(reverse("dashboards:todos")), "secret")
        self.client.post(reverse("dashboards:todo_delete", args=[t.pk]))
        self.assertFalse(Todo.objects.filter(pk=t.pk).exists())

    def test_due_date_and_clear_done(self):
        self.client.post(reverse("dashboards:todos"), {"text": "a", "due": "2026-10-12"})
        self.client.post(reverse("dashboards:todos"), {"text": "b", "due": "garbage"})
        a = Todo.objects.get(text="a")
        self.assertEqual(str(a.due), "2026-10-12")
        self.assertIsNone(Todo.objects.get(text="b").due)
        self.client.post(reverse("dashboards:todo_toggle", args=[a.pk]))
        self.client.post(reverse("dashboards:todo_clear_done"))
        self.assertEqual(list(Todo.objects.filter(user=self.me).values_list("text", flat=True)), ["b"])

    def test_priority_is_saved_and_bad_value_falls_back(self):
        self.client.post(reverse("dashboards:todos"), {"text": "hi", "priority": "3"})
        self.client.post(reverse("dashboards:todos"), {"text": "other", "priority": "9"})
        self.assertEqual(Todo.objects.get(text="hi").priority, Todo.Priority.HIGH)
        self.assertEqual(Todo.objects.get(text="other").priority, Todo.Priority.MEDIUM)

    def test_finishing_a_todo_adds_it_to_todays_dsr_and_undoing_removes_it(self):
        from django.utils import timezone

        from apps.dsr.models import DSREntry

        self.client.post(reverse("dashboards:todos"), {"text": "write report"})
        t = Todo.objects.get(text="write report")
        self.client.post(reverse("dashboards:todo_toggle", args=[t.pk]))
        self.client.post(reverse("dashboards:todo_toggle", args=[t.pk]))  # undo
        self.assertFalse(DSREntry.objects.filter(user=self.me).exists())
        self.client.post(reverse("dashboards:todo_toggle", args=[t.pk]))  # done again
        self.client.post(reverse("dashboards:todo_toggle", args=[t.pk]))  # undo
        self.client.post(reverse("dashboards:todo_toggle", args=[t.pk]))  # done
        rows = DSREntry.objects.filter(user=self.me, source="todo")
        self.assertEqual(rows.count(), 1)  # toggling never duplicates
        self.assertEqual((rows[0].task_name, rows[0].date), ("write report", timezone.localdate()))

    def test_completing_todo_with_time_records_hours_and_syncs_to_dsr(self):
        from decimal import Decimal
        from apps.dsr.models import DSREntry

        self.client.post(reverse("dashboards:todos"), {"text": "design landing page"})
        t = Todo.objects.get(text="design landing page")
        resp = self.client.post(reverse("dashboards:todo_toggle", args=[t.pk]), {"hours": "1h 30m"})
        t.refresh_from_db()
        self.assertTrue(t.done)
        self.assertEqual(t.hours_spent, Decimal("1.50"))
        self.assertContains(resp, "1h 30m")

        entry = DSREntry.objects.get(user=self.me, source_id=t.dsr_source_id)
        self.assertEqual(entry.hours_spent, Decimal("1.50"))
        self.assertIn("From to-do list", entry.notes)
        self.assertIn("elapsed", entry.notes)

        # Reopening clears the DSR entry and resets hours_spent
        self.client.post(reverse("dashboards:todo_toggle", args=[t.pk]))
        t.refresh_from_db()
        self.assertFalse(t.done)
        self.assertIsNone(t.hours_spent)
        self.assertFalse(DSREntry.objects.filter(user=self.me, source_id=t.dsr_source_id).exists())


    def test_ticking_an_old_todo_again_logs_on_today_and_leaves_the_past_day(self):
        from datetime import timedelta
        from decimal import Decimal

        from django.utils import timezone

        from apps.dsr.models import DSREntry

        self.client.post(reverse("dashboards:todos"), {"text": "audit"})
        t = Todo.objects.get(text="audit")
        toggle = reverse("dashboards:todo_toggle", args=[t.pk])
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        rows = DSREntry.objects.filter(user=self.me, source_id=t.dsr_source_id)

        def logged():
            return {r.date: r.hours_spent for r in rows.all()}

        self.client.post(toggle, {"hours": "1h"})
        rows.update(date=yesterday)  # as if it had been finished the day before

        self.client.post(toggle)  # reopen
        self.client.post(toggle, {"hours": "2h"})
        self.assertEqual(logged(), {yesterday: Decimal("1.00"), today: Decimal("2.00")})
        self.client.post(toggle)  # reopening removes only today's row
        self.assertEqual(logged(), {yesterday: Decimal("1.00")})
        self.client.post(toggle, {"hours": "30m"})
        self.assertEqual(logged(), {yesterday: Decimal("1.00"), today: Decimal("0.50")})

    def test_every_todo_action_toasts_over_htmx(self):
        """The list swaps a fragment (no shell), so each action's feedback must
        ride the HX-Trigger `django-message` header the middleware attaches."""
        def htmx_post(url, data=None):
            return self.client.post(url, data or {}, headers={"HX-Request": "true"})

        resp = htmx_post(reverse("dashboards:todos"), {"text": "ship it"})
        self.assertIn("Added", resp.headers["HX-Trigger"])
        self.assertIn("can't be empty", htmx_post(reverse("dashboards:todos"), {"text": "  "}).headers["HX-Trigger"])
        t = Todo.objects.get(text="ship it")
        self.assertIn("Marked", htmx_post(reverse("dashboards:todo_toggle", args=[t.pk])).headers["HX-Trigger"])
        self.assertIn("Reopened", htmx_post(reverse("dashboards:todo_toggle", args=[t.pk])).headers["HX-Trigger"])
        htmx_post(reverse("dashboards:todo_toggle", args=[t.pk]))  # done again, so clear has something to remove
        self.assertIn("Cleared 1 completed to-do", htmx_post(reverse("dashboards:todo_clear_done")).headers["HX-Trigger"])
        htmx_post(reverse("dashboards:todos"), {"text": "second"})
        t2 = Todo.objects.get(text="second")
        self.assertIn("Deleted", htmx_post(reverse("dashboards:todo_delete", args=[t2.pk])).headers["HX-Trigger"])

    def test_overdue_reminder_goes_out_once_a_day(self):
        from datetime import timedelta

        from django.core.management import call_command
        from django.utils import timezone

        from apps.notifications.models import Notification

        Todo.objects.create(user=self.me, company=self.company, text="late", due=timezone.localdate() - timedelta(days=1))
        Todo.objects.create(user=self.other, company=self.company, text="fine", due=timezone.localdate())
        call_command("notify_todos")
        call_command("notify_todos")
        self.assertEqual(Notification.objects.filter(user=self.me, title="You have overdue to-dos").count(), 1)
        self.assertFalse(Notification.objects.filter(user=self.other).exists())

    def test_dashboard_server_renders_todos_on_first_load(self):
        """The dashboard must render the to-dos directly into #todo-list on first paint
        rather than relying on an empty div with hx-trigger='load'."""
        Todo.objects.create(user=self.me, company=self.company, text="Urgent server task")
        resp = self.client.get(reverse("dashboards:index"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Urgent server task")
        self.assertContains(resp, 'id="todo-list"')
        self.assertNotContains(resp, 'hx-trigger="load"')

    def test_direct_browser_navigation_redirects_to_dashboard(self):
        """When a user directly navigates to /dashboards/todos/ in a browser, redirect
        them to the dashboard rather than rendering an unstyled partial fragment."""
        resp = self.client.get(reverse("dashboards:todos"), headers={"Sec-Fetch-Mode": "navigate"})
        self.assertRedirects(resp, reverse("dashboards:index"))




