"""Licence keys: who may issue, what is stored, and that the key never leaves the server."""
import os
from unittest import mock

from apps.licensing import service
from apps.licensing.models import IssuedLicense
from apps.licensing.tests import MACHINE, throwaway
from apps.webapi.tests.test_batch9 import Batch9Case
from apps.webapi.tests.test_session import BASE

URL, CHECK = BASE + "licences/", BASE + "licences/check/"
BODY = {"customer": "Kitchen to Shop", "machine": "dde8-386d-d9c6-290c", "days": 365}


class LicenceApiTest(Batch9Case):
    def read(self, url):
        r = self.c.get(url)
        self.assertEqual(r.status_code, 200, r.content[:300])
        return r.json()

    def send(self, url, data, status=200):
        r = self.post(url, data)
        self.assertEqual(r.status_code, status, r.content[:300])
        return r.json()

    def setUp(self):
        super().setUp()
        self.private, public = throwaway()
        for patcher in (mock.patch.dict(os.environ, {"LICENSE_PRIVATE_KEY": self.private}),
                        mock.patch.object(service, "PUBLIC_KEY", public)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_only_admins_of_the_main_company(self):
        self.assertError(self.c.get(URL), 401, "not_authenticated")
        for user in (self.dev, self.viewer, self.support):
            self.as_user(user)
            self.assertEqual(self.c.get(URL).status_code, 403, user.username)
            self.assertEqual(self.post(URL, BODY).status_code, 403, user.username)
            self.assertEqual(self.post(CHECK, {"key": "x"}).status_code, 403, user.username)
        self.as_user(self.ann)
        self.assertEqual(self.c.get(URL).status_code, 200)
        self.assertEqual(IssuedLicense.objects.count(), 0)

    def test_issue_stores_and_lists(self):
        self.as_user(self.ann)
        made = self.send(URL, BODY, 201)
        self.assertEqual((made["machine"], made["days"], made["customer"]), (MACHINE, 365, "Kitchen to Shop"))
        self.assertTrue(service.check(made["key"], MACHINE).valid)
        listing = self.read(URL)
        self.assertTrue(listing["configured"])
        self.assertEqual([x["key"] for x in listing["licences"]], [made["key"]])
        self.assertEqual(listing["licences"][0]["issued_by"]["id"], self.ann.id)

    def test_bad_input(self):
        self.as_user(self.ann)
        for patch, field in (({"machine": "1234"}, "machine"), ({"machine": "ZZZZ-ZZZZ-ZZZZ-ZZZZ"}, "machine"),
                             ({"days": 0}, "days"), ({"days": 99999}, "days"), ({"customer": "  "}, "customer"),
                             ({"customer": ""}, "customer")):
            r = self.post(URL, {**BODY, **patch})
            self.assertEqual(r.status_code, 400, patch)
            self.assertIn(field, r.json()["fields"])
        self.assertEqual(IssuedLicense.objects.count(), 0)

    def test_no_signing_key_answers_503_and_stores_nothing(self):
        self.as_user(self.ann)
        with mock.patch.dict(os.environ, {"LICENSE_PRIVATE_KEY": ""}):
            self.assertFalse(self.read(URL)["configured"])
            r = self.post(URL, BODY)
        self.assertEqual((r.status_code, r.json()["code"]), (503, "licence_key_missing"))
        self.assertEqual(IssuedLicense.objects.count(), 0)

    def test_the_private_key_is_never_in_an_answer(self):
        self.as_user(self.ann)
        made = self.post(URL, BODY)
        for r in (made, self.c.get(URL), self.post(CHECK, {"key": made.json()["key"]})):
            self.assertNotIn(self.private.encode(), r.content)

    def test_check(self):
        self.as_user(self.ann)
        key = self.send(URL, BODY, 201)["key"]
        good = self.send(CHECK, {"key": key, "machine": MACHINE})
        self.assertTrue(good["valid"])
        self.assertEqual(good["customer"], "Kitchen to Shop")
        bad = self.send(CHECK, {"key": key, "machine": "AAAA-BBBB-CCCC-DDDD"})
        self.assertFalse(bad["valid"])
        self.assertFalse(self.send(CHECK, {"key": "nonsense"})["valid"])
