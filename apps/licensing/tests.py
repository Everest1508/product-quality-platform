import base64
import os
from datetime import date
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import SimpleTestCase

from apps.licensing import service

# Made by the vendor's C# tool (Rpro.LicenseTool issue), so this proves our checker reads what the shipped app writes.
C_SHARP_KEY = ("eyJDdXN0b21lciI6IkJlZm9ydGggRGVtbyIsIk1hY2hpbmUiOiJEREU4LTM4NkQtRDlDNi0yOTBDIiwiSXNzdWVkIjoiMjAyNi0xMi0zMFQwMDowMDowMCswNTozMCIs"
               "IkV4cGlyZXMiOiIyMDI3LTEyLTMwVDAwOjAwOjAwKzA1OjMwIiwiTm90ZSI6IiJ9.CBpahUaInK5Ap3X3gh_DW2qzmrlR9iRTrSelm3gAvst0vJ2AZy0Ew7caLcduK042F0fE9cyQXiDdoF1mjjkHPw")
MACHINE = "DDE8-386D-D9C6-290C"


def throwaway():
    """A private key for tests, and the matching public key text. Never the real one."""
    private = ec.generate_private_key(ec.SECP256R1())
    return (base64.b64encode(private.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                                   serialization.NoEncryption())).decode(),
            base64.b64encode(private.public_key().public_bytes(serialization.Encoding.DER,
                                                               serialization.PublicFormat.SubjectPublicKeyInfo)).decode())


class ServiceTest(SimpleTestCase):
    def setUp(self):
        private, public = throwaway()
        for patcher in (mock.patch.dict(os.environ, {"LICENSE_PRIVATE_KEY": private}),
                        mock.patch.object(service, "PUBLIC_KEY", public)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_reads_a_key_made_by_the_csharp_tool(self):
        real = "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEsap9w5I8kjzM7fc1NM4nfDXInE3nDK45IzFQCiIwILnSf/SKbdLpmDqr0jUeUXlJABpc77ed+cKvbQO2sHBE6g=="
        with mock.patch.object(service, "PUBLIC_KEY", real):
            result = service.check(C_SHARP_KEY, MACHINE, today=date(2027, 1, 1))
        self.assertTrue(result.valid, result.message)
        self.assertEqual((result.customer, result.machine, result.expires), ("Beforth Demo", MACHINE, date(2027, 12, 30)))

    def test_issue_then_check(self):
        key, expires = service.issue("Shop", MACHINE, 365, date(2026, 12, 30), "hello")
        self.assertEqual(expires, date(2027, 12, 30))
        result = service.check(key, MACHINE, today=date(2026, 12, 30))
        self.assertTrue(result.valid, result.message)
        self.assertEqual(result.days_left, 365)

    def test_whitespace_in_a_pasted_key_is_ignored(self):
        key, _ = service.issue("Shop", MACHINE, 30, date(2026, 12, 30))
        self.assertTrue(service.check(" " + key[:50] + "\n" + key[50:] + " ", MACHINE, today=date(2026, 12, 31)).valid)

    def test_wrong_pc_expired_changed_and_junk(self):
        key, _ = service.issue("Shop", MACHINE, 30, date(2026, 12, 30))
        self.assertEqual(service.check(key, "AAAA-BBBB-CCCC-DDDD").message, "This licence key was issued for a different PC.")
        self.assertIn("expired", service.check(key, MACHINE, today=date(2027, 3, 1)).message)
        payload, sig = key.split(".")
        self.assertEqual(service.check(payload + "." + sig[:-3] + ("AAA" if not sig.endswith("AAA") else "BBB")).message,
                         "This licence key is not genuine.")
        self.assertEqual(service.check(payload + "." + sig[:5] + "\u2013" + sig[6:]).message, "This is not a valid licence key.")
        for junk in ("", "abc", "a.b", "a.b.c"):
            self.assertFalse(service.check(junk).valid)

    def test_signed_by_another_key_is_not_genuine(self):
        other, _ = throwaway()
        with mock.patch.dict(os.environ, {"LICENSE_PRIVATE_KEY": other}):
            key, _ = service.issue("Shop", MACHINE, 30, date(2026, 12, 30))
        self.assertEqual(service.check(key, MACHINE, today=date(2026, 12, 31)).message, "This licence key is not genuine.")

    def test_no_signing_key_means_not_configured(self):
        with mock.patch.dict(os.environ, {"LICENSE_PRIVATE_KEY": ""}):
            self.assertFalse(service.configured())
            with self.assertRaises(service.NotConfigured):
                service.issue("Shop", MACHINE, 30, date(2026, 12, 30))
        with mock.patch.dict(os.environ, {"LICENSE_PRIVATE_KEY": "not-a-key"}):
            self.assertFalse(service.configured())
