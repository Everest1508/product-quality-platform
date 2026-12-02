import uuid
from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.appauth import service
from apps.appauth.models import AppAuthEvent, AppCard, AppCardAccessLog, AppUser, DeletedAppUser

BASE = "/api/app-auth/"
CLOUD = BASE + "cloud/"


def make_client(email):
    u = AppUser.objects.create(email=email, name=email.split("@")[0], email_verified=True)
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {service.make_access_token(u)}")
    return u, c


def card(cid=None, name="Asha Rao", at=None, **extra):
    at = at or timezone.now() - timedelta(hours=1)
    return {"client_id": str(cid or uuid.uuid4()), "name": name, "updated_at_client": at.isoformat(), **extra}


class CloudApiTest(TestCase):
    def setUp(self):
        cache.clear()
        self.u, self.c = make_client("ann@example.com")
        self.c.post(CLOUD + "consent", {"enabled": True, "consent_version": 1}, format="json")

    def put(self, cards, c=None):
        return (c or self.c).put(CLOUD + "cards", {"cards": cards}, format="json")

    def test_consent_is_stored_and_audited(self):
        self.u.refresh_from_db()
        self.assertTrue(self.u.cloud_backup_enabled)
        self.assertEqual(self.u.cloud_consent_version, 1)
        self.assertIsNotNone(self.u.cloud_consent_at)
        self.c.post(CLOUD + "consent", {"enabled": False, "consent_version": 1}, format="json")
        self.u.refresh_from_db()
        self.assertFalse(self.u.cloud_backup_enabled)
        self.assertIsNotNone(self.u.cloud_consent_off_at)
        self.assertEqual(list(AppAuthEvent.objects.filter(event__startswith="cloud_consent").values_list("event", flat=True).order_by("id")),
                         ["cloud_consent_on", "cloud_consent_off"])

    def test_upload_refused_while_backup_off(self):
        self.c.post(CLOUD + "consent", {"enabled": False, "consent_version": 1}, format="json")
        r = self.put([card()])
        self.assertEqual((r.status_code, r.data["code"]), (403, "backup_off"))
        self.assertEqual(AppCard.objects.count(), 0)

    def test_old_consent_version_is_refused(self):
        r = self.c.post(CLOUD + "consent", {"enabled": True, "consent_version": 0}, format="json")
        self.assertEqual(r.status_code, 400)
        AppUser.objects.filter(pk=self.u.pk).update(cloud_consent_version=0)
        self.assertEqual(self.put([card()]).data["code"], "consent_required")

    def test_upsert_and_last_write_wins(self):
        cid, t = uuid.uuid4(), timezone.now() - timedelta(hours=2)
        self.assertEqual(self.put([card(cid, "Old", t)]).data, {"saved": 1})
        self.assertEqual(self.put([card(cid, "Newer", t + timedelta(hours=1))]).data, {"saved": 1})
        self.assertEqual(self.put([card(cid, "Stale", t - timedelta(hours=1))]).data, {"saved": 0})  # ignored
        self.assertEqual(AppCard.objects.get().name, "Newer")

    def test_same_card_twice_in_a_batch_keeps_the_newer(self):
        cid, t = uuid.uuid4(), timezone.now() - timedelta(hours=2)
        self.put([card(cid, "B", t + timedelta(minutes=5)), card(cid, "A", t)])
        self.assertEqual(AppCard.objects.get().name, "B")

    def test_future_client_clock_is_clamped(self):
        cid = uuid.uuid4()
        self.put([card(cid, "Future", timezone.now() + timedelta(days=400))])
        self.assertLess(AppCard.objects.get().updated_at_client, timezone.now() + timedelta(minutes=6))

    def test_upload_is_a_fixed_number_of_queries(self):
        cards = [card() for _ in range(200)]
        with self.assertNumQueries(6):  # user, savepoint, select, count, insert, release
            self.put(cards)
        self.assertEqual(AppCard.objects.count(), 200)

    def test_restore_pull_roundtrip_and_paging(self):
        sent = [card(name=f"P{i}", phones=["+91 99999 00000"], tags=["a"], is_favorite=True) for i in range(5)]
        self.put(sent)
        r = self.c.get(CLOUD + "cards", {"limit": 2})
        self.assertEqual(len(r.data["cards"]), 2)
        got, after = list(r.data["cards"]), r.data["next"]
        while after:
            r = self.c.get(CLOUD + "cards", {"limit": 2, "after": after})
            got += r.data["cards"]
            after = r.data["next"]
        self.assertEqual({c["client_id"] for c in got}, {c["client_id"] for c in sent})
        self.assertEqual(got[0]["phones"], ["+91 99999 00000"])
        self.assertTrue(got[0]["is_favorite"])
        self.assertNotIn("id", got[0])
        since = self.c.get(CLOUD + "cards").data["server_time"]
        self.assertEqual(self.c.get(CLOUD + "cards", {"since": since}).data["cards"], [])  # nothing changed since

    def test_users_cannot_see_or_touch_each_others_cards(self):
        _, other = make_client("bob@example.com")
        other.post(CLOUD + "consent", {"enabled": True, "consent_version": 1}, format="json")
        cid = uuid.uuid4()
        self.put([card(cid, "Mine")])
        self.assertEqual(other.get(CLOUD + "cards").data["cards"], [])
        self.put([card(cid, "Bobs", timezone.now())], other)  # same client id, different owner: a separate row
        self.assertEqual(sorted(AppCard.objects.values_list("name", flat=True)), ["Bobs", "Mine"])
        other.delete(CLOUD + f"cards/{cid}")
        self.assertEqual([c["name"] for c in self.c.get(CLOUD + "cards").data["cards"]], ["Mine"])
        self.assertEqual(APIClient().get(CLOUD + "cards").status_code, 401)

    def test_delete_one_card_is_immediate_and_idempotent(self):
        cid = uuid.uuid4()
        self.put([card(cid), card()])
        for _ in range(2):
            self.assertEqual(self.c.delete(CLOUD + f"cards/{cid}").data, {"ok": True})
        self.assertEqual(AppCard.objects.count(), 1)

    def test_delete_data_hides_now_and_purge_erases_after_30_days(self):
        self.put([card(), card()])
        r = self.c.delete(CLOUD + "data")
        self.assertEqual(r.data["purge_on"], (timezone.now() + timedelta(days=30)).date().isoformat())
        self.u.refresh_from_db()
        self.assertFalse(self.u.cloud_backup_enabled)
        self.assertEqual(self.c.get(CLOUD + "cards").data["cards"], [])
        self.assertEqual(AppCard.objects.live().count(), 0)
        self.assertEqual(AppCard.objects.count(), 2)
        call_command("purge_cardsnap_cards", stdout=StringIO())
        self.assertEqual(AppCard.objects.count(), 2)  # too early
        AppCard.objects.update(deletion_requested_at=timezone.now() - timedelta(days=31))
        call_command("purge_cardsnap_cards", stdout=StringIO())
        self.assertEqual(AppCard.objects.count(), 0)

    def test_upsert_clears_pending_deletion(self):
        cid = uuid.uuid4()
        self.put([card(cid, "A", timezone.now() - timedelta(hours=3))])
        self.c.delete(CLOUD + "data")
        self.c.post(CLOUD + "consent", {"enabled": True, "consent_version": 1}, format="json")
        self.put([card(cid, "A", timezone.now() - timedelta(hours=5))])  # even an older copy: it is wanted again
        self.assertEqual(AppCard.objects.live().count(), 1)

    def test_purge_also_removes_cards_whose_owner_is_gone(self):
        self.put([card()])
        service.delete_account(self.u)
        card_row = AppCard.objects.get()
        self.assertIsNone(card_row.user)
        self.assertIsNotNone(card_row.deletion_requested_at)
        self.assertEqual(DeletedAppUser.objects.count(), 1)  # the analytics snapshot is unchanged
        AppCard.objects.update(deletion_requested_at=timezone.now() - timedelta(days=40))
        call_command("purge_cardsnap_cards", stdout=StringIO())
        self.assertEqual(AppCard.objects.count(), 0)

    def test_delete_me_flags_cards(self):
        self.put([card()])
        self.assertEqual(self.c.delete(BASE + "me", {"confirm": "DELETE"}, format="json").status_code, 200)
        self.assertEqual(AppCard.objects.live().count(), 0)
        self.assertEqual(AppCard.objects.count(), 1)

    def test_caps_and_validation(self):
        self.assertEqual(self.put([card() for _ in range(201)]).status_code, 400)
        for bad in ({"phones": ["1"] * 21}, {"tags": ["x" * 101]}, {"name": "n" * 256}, {"notes": "n" * 5001},
                    {"emails": "a@b.c"}, {"updated_at_client": "yesterday"}):
            r = self.put([card(**bad) if "updated_at_client" not in bad else {**card(), **bad}])
            self.assertEqual((r.status_code, r.data["code"]), (400, "invalid_card"), bad)
        self.assertEqual(AppCard.objects.count(), 0)  # nothing from a rejected batch is kept

    def test_one_bad_card_rejects_the_whole_batch(self):
        self.assertEqual(self.put([card(), card(name="n" * 300)]).status_code, 400)
        self.assertEqual(AppCard.objects.count(), 0)

    def test_per_user_limit(self):
        from apps.appauth import cloud
        cloud.MAX_CARDS, old = 3, cloud.MAX_CARDS
        try:
            self.assertEqual(self.put([card() for _ in range(3)]).status_code, 200)
            r = self.put([card()])
            self.assertEqual((r.status_code, r.data["code"]), (409, "limit_reached"))
            first = AppCard.objects.first()
            self.assertEqual(self.put([card(first.client_id, "edit", timezone.now())]).status_code, 200)  # editing is fine
        finally:
            cloud.MAX_CARDS = old

    def test_photos_are_never_stored(self):
        self.put([card(photo="data:image/png;base64,AAAA", image_path="/x.jpg")])
        row = AppCard.objects.values().get()
        self.assertFalse(any("photo" in k or "image" in k for k in row))
        self.assertNotIn("photo", self.c.get(CLOUD + "cards").data["cards"][0])













class ScanCountTest(TestCase):
    def setUp(self):
        cache.clear()
        self.u, self.c = make_client("ann@example.com")
        self.c.post(CLOUD + "consent", {"enabled": True, "consent_version": 1}, format="json")

    def put(self, **kw):
        return self.c.put(CLOUD + "cards", {"cards": [card(**kw)]}, format="json")

    def test_stored_returned_and_defaults_to_one(self):
        cid = uuid.uuid4()
        self.put(cid=cid, scan_count=3)
        self.assertEqual(AppCard.objects.get().scan_count, 3)
        self.assertEqual(self.c.get(CLOUD + "cards").data["cards"][0]["scan_count"], 3)
        AppCard.objects.all().delete()
        self.put()  # not sent: a new card counts as scanned once
        self.assertEqual(AppCard.objects.get().scan_count, 1)

    def test_bad_values_keep_the_stored_one(self):
        cid, t = uuid.uuid4(), timezone.now() - timedelta(hours=5)
        self.put(cid=cid, scan_count=4, at=t)
        for i, bad in enumerate((0, -2, 10001, "5", 2.5, True, None, [3])):
            r = self.put(cid=cid, scan_count=bad, name=f"Edit{i}", at=t + timedelta(minutes=i + 1))
            self.assertEqual(r.status_code, 200, bad)
            row = AppCard.objects.get()
            self.assertEqual((row.scan_count, row.name), (4, f"Edit{i}"), bad)  # other fields still saved
        AppCard.objects.all().delete()
        self.put(scan_count=0)  # invalid on a new card: the default
        self.assertEqual(AppCard.objects.get().scan_count, 1)

    def test_limits_are_accepted(self):
        for n in (1, 10000):
            AppCard.objects.all().delete()
            self.put(scan_count=n)
            self.assertEqual(AppCard.objects.get().scan_count, n)

    def test_last_write_wins(self):
        cid, t = uuid.uuid4(), timezone.now() - timedelta(hours=5)
        self.put(cid=cid, scan_count=2, at=t)
        self.put(cid=cid, scan_count=5, at=t + timedelta(hours=1))
        self.put(cid=cid, scan_count=9, at=t - timedelta(hours=1))  # stale: ignored
        self.assertEqual(AppCard.objects.get().scan_count, 5)



from apps.appauth.models import ScanFeedback  # noqa: E402

SCAN = BASE + "scan-feedback"


def fb(version="1.0.38", mode="front", parser="local", fields=None, conf=None):
    return {"app_version": version, "scan_mode": mode, "parser": parser, "fields": fields or {}, **({"confidence": conf} if conf else {})}


def seed(version, **statuses):
    kw = {"app_version": version}
    for f, st in statuses.items():
        kw[f"{f}_status"] = st
    return ScanFeedback.objects.create(**kw)


class ScanFeedbackApiTest(TestCase):
    def setUp(self):
        cache.clear()
        self.u, self.c = make_client("ann@example.com")

    def test_valid_body_is_saved_and_never_linked_to_the_user(self):
        r = self.c.post(SCAN, fb(fields={"name": "ok", "company": "edited", "phones": "fixed_format"}, conf={"company": 0.41}), format="json")
        self.assertEqual((r.status_code, r.data), (200, {"ok": True}))
        row = ScanFeedback.objects.get()
        self.assertEqual((row.app_version, row.scan_mode, row.parser), ("1.0.38", "front", "local"))
        self.assertEqual((row.name_status, row.company_status, row.phones_status, row.emails_status), ("ok", "edited", "fixed_format", ""))
        self.assertEqual((row.company_conf, row.name_conf), (0.41, None))
        self.assertIsNotNone(row.received_at)
        names = {f.name for f in ScanFeedback._meta.get_fields()}
        self.assertFalse(names & {"user", "user_id", "app_user", "email", "ip"})  # nothing identifies the sender

    def test_bad_values_are_dropped_not_stored(self):
        body = fb(mode="sideways", parser="magic",
                  fields={"name": "ok", "company": "great", "designation": "fixed_format", "emails": "fixed_format", "ssn": "ok",
                          "website": 7, "address": ["ok"], "phones": "added"},
                  conf={"name": 1.5, "company": -0.1, "phones": True, "emails": "0.5", "address": 0.2, "ssn": 0.9})
        body["notes"] = "Asha Rao +91 99999 00000"
        self.assertEqual(self.c.post(SCAN, body, format="json").status_code, 200)
        row = ScanFeedback.objects.values().get()
        self.assertEqual((row["scan_mode"], row["parser"]), ("", ""))
        self.assertEqual({k: v for k, v in row.items() if k.endswith("_status") and v}, {"name_status": "ok", "phones_status": "added"})
        self.assertEqual({k: v for k, v in row.items() if k.endswith("_conf") and v is not None}, {})
        self.assertNotIn("Asha", str(row))

    def test_nan_confidence_is_dropped(self):
        raw = '{"app_version": "1.0.38", "fields": {"name": "ok"}, "confidence": {"name": NaN}}'
        self.assertEqual(self.c.post(SCAN, raw, content_type="application/json").status_code, 200)
        self.assertIsNone(ScanFeedback.objects.get().name_conf)

    def test_missing_fields_are_fine_and_empty_reports_store_nothing(self):
        self.assertEqual(self.c.post(SCAN, fb(fields={"name": "ok"}), format="json").status_code, 200)
        self.assertEqual(self.c.post(SCAN, {"app_version": "1.0.38"}, format="json").status_code, 200)
        self.assertEqual(self.c.post(SCAN, fb(fields={"x": "ok"}), format="json").status_code, 200)
        self.assertEqual(ScanFeedback.objects.count(), 1)

    def test_invalid_requests(self):
        for body in ({"fields": {"name": "ok"}}, fb(version="x" * 21), fb(version="1 0"), fb(version=5), [1], "text"):
            r = self.c.post(SCAN, body, format="json")
            self.assertEqual((r.status_code, r.data["code"]), (400, "invalid_request"), body)
        self.assertEqual(self.c.post(SCAN, "{not json", content_type="application/json").status_code, 400)
        self.assertEqual(ScanFeedback.objects.count(), 0)

    def test_oversize_body_is_rejected(self):
        body = fb(fields={"name": "ok"})
        body["padding"] = "a" * 5000
        r = self.c.post(SCAN, body, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (400, "invalid_request"))
        self.assertEqual(ScanFeedback.objects.count(), 0)

    def test_needs_sign_in_and_is_rate_limited(self):
        self.assertEqual(APIClient().post(SCAN, fb(fields={"name": "ok"}), format="json").status_code, 401)
        for _ in range(120):
            self.assertEqual(self.c.post(SCAN, fb(fields={"name": "ok"}), format="json").status_code, 200)
        r = self.c.post(SCAN, fb(fields={"name": "ok"}), format="json")
        self.assertEqual((r.status_code, r.data["code"]), (429, "rate_limited"))
        _, other = make_client("bob@example.com")  # the limit is per person
        self.assertEqual(other.post(SCAN, fb(fields={"name": "ok"}), format="json").status_code, 200)

    def test_old_rows_are_purged_after_400_days(self):
        old, recent = seed("1.0.1", name="ok"), seed("1.0.2", name="ok")
        ScanFeedback.objects.filter(pk=old.pk).update(received_at=timezone.now() - timedelta(days=401))
        ScanFeedback.objects.filter(pk=recent.pk).update(received_at=timezone.now() - timedelta(days=399))
        call_command("purge_cardsnap_cards", stdout=StringIO())
        self.assertEqual(list(ScanFeedback.objects.values_list("pk", flat=True)), [recent.pk])




class AutoPurgeTest(TestCase):
    def test_run_purge_erases_only_what_is_due(self):
        from apps.appauth import purge
        u, _ = make_client("ann@example.com")
        now = timezone.now()
        mk = lambda days: AppCard.objects.create(user=u, client_id=uuid.uuid4(), created_at_client=now, updated_at_client=now,  # noqa: E731
                                                  deletion_requested_at=None if days is None else now - timedelta(days=days))
        mk(31), mk(29), mk(None)
        old = seed("1.0.1", name="ok")
        ScanFeedback.objects.filter(pk=old.pk).update(received_at=now - timedelta(days=401))
        AppCardAccessLog.objects.create(staff_email="s@e.com", action="list")
        AppCardAccessLog.objects.update(created_at=now - timedelta(days=366))
        self.assertEqual(purge.run_purge(), (1, 1, 1))
        self.assertEqual(AppCard.objects.count(), 2)
        self.assertEqual(purge.run_purge(), (0, 0, 0))  # repeatable
        self.assertEqual(purge.run_purge(now + timedelta(days=2)), (1, 0, 0))  # the 29-day card is due two days later

    def test_background_thread_starts_once_and_can_be_turned_off(self):
        from unittest import mock

        from django.test import override_settings

        from apps.appauth import purge
        purge._started = False
        try:
            with mock.patch.object(purge.threading, "Thread") as thread:
                with override_settings(CARDSNAP_AUTO_PURGE=False):
                    self.assertFalse(purge.start_background_purge())
                self.assertTrue(purge.start_background_purge())
                self.assertFalse(purge.start_background_purge())  # a second worker call does nothing
                self.assertEqual(thread.call_count, 1)
                self.assertTrue(thread.call_args.kwargs["daemon"])
        finally:
            purge._started = False

    def test_loop_survives_a_failed_run(self):
        from unittest import mock

        from apps.appauth import purge
        calls = []

        def boom():
            calls.append(1)
            if len(calls) == 2:
                raise SystemExit  # stop the otherwise endless loop after the second run
            raise RuntimeError("db busy")

        with mock.patch.object(purge, "run_purge", boom), mock.patch.object(purge.time, "sleep"):
            with self.assertRaises(SystemExit):
                purge._loop()
        self.assertEqual(len(calls), 2)  # the first failure did not end the loop

    def test_asgi_entry_starts_it(self):
        self.assertIn("start_background_purge()", open("core/asgi.py").read())
