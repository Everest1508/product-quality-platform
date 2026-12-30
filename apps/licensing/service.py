"""Beforth Retail licence keys, byte for byte the same as the vendor tool (rebuild/src/Shared/License.cs).

A key is `base64url(payload).base64url(signature)`. The payload is compact JSON with the fields Customer, Machine,
Issued, Expires and Note, in that order. The signature is ECDSA P-256 over the payload bytes with SHA-256, written as
the raw 64 bytes r||s (what .NET writes), not DER.

The private key is NEVER stored in the database or git. It is read from the environment variable
`LICENSE_PRIVATE_KEY` (base64 of the PKCS#8 key, the same text as ~/.beforth-license/private.key). The app trusts
`PUBLIC_KEY`, so it must match that private key.
"""
import base64
import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

# The public key the shipped app trusts (Shared/License.cs). Public by design.
PUBLIC_KEY = "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEsap9w5I8kjzM7fc1NM4nfDXInE3nDK45IzFQCiIwILnSf/SKbdLpmDqr0jUeUXlJABpc77ed+cKvbQO2sHBE6g=="
MACHINE_RE = re.compile(r"^[0-9A-F]{4}(-[0-9A-F]{4}){3}$")
MAX_DAYS = 3650


class NotConfigured(Exception):
    """LICENSE_PRIVATE_KEY is missing or unreadable."""


@dataclass
class Check:
    valid: bool
    message: str
    customer: str = ""
    machine: str = ""
    issued: date | None = None
    expires: date | None = None
    days_left: int = 0


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _un64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def configured() -> bool:
    try:
        _private()
        return True
    except NotConfigured:
        return False


def _private():
    raw = "".join(os.environ.get("LICENSE_PRIVATE_KEY", "").split())
    if not raw:
        raise NotConfigured("LICENSE_PRIVATE_KEY is not set on the server.")
    try:
        key = serialization.load_der_private_key(base64.b64decode(raw), password=None)
    except Exception as exc:
        raise NotConfigured("LICENSE_PRIVATE_KEY is not a valid key.") from exc
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise NotConfigured("LICENSE_PRIVATE_KEY is not an elliptic-curve key.")
    return key


def _public():
    return serialization.load_der_public_key(base64.b64decode(PUBLIC_KEY))


def normalise_machine(text: str) -> str:
    return (text or "").strip().upper()


def issue(customer: str, machine: str, days: int, start: date, note: str = "") -> tuple[str, date]:
    """The key and its expiry date. The caller has already checked the fields."""
    expires = start + timedelta(days=days)
    private = _private()
    # Dates are written without a time zone, so the shop's PC reads the same day wherever it is.
    payload = json.dumps({"Customer": customer, "Machine": machine, "Issued": f"{start:%Y-%m-%d}T00:00:00",
                          "Expires": f"{expires:%Y-%m-%d}T00:00:00", "Note": note},
                         separators=(",", ":")).encode()
    r, s = decode_dss_signature(private.sign(payload, ec.ECDSA(hashes.SHA256())))
    return _b64(payload) + "." + _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big")), expires


def check(key: str, machine: str | None = None, today: date | None = None) -> Check:
    text = "".join((key or "").split())
    if not text:
        return Check(False, "Paste a licence key.")
    try:
        part_a, part_b = text.split(".")
        payload, raw = _un64(part_a), _un64(part_b)
        if len(raw) != 64:
            raise ValueError
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        _public().verify(der, payload, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return Check(False, "This licence key is not genuine.")
    except Exception:
        return Check(False, "This is not a valid licence key.")
    try:
        data = json.loads(payload)
        issued = datetime.fromisoformat(data["Issued"]).date()
        expires = datetime.fromisoformat(data["Expires"]).date()
        info = dict(customer=str(data["Customer"]), machine=str(data["Machine"]), issued=issued, expires=expires)
    except Exception:
        return Check(False, "This is not a valid licence key.")
    if machine and normalise_machine(machine) != info["machine"].upper():
        return Check(False, "This licence key was issued for a different PC.", **info)
    left = (expires - (today or date.today())).days
    if left < 0:
        return Check(False, f"This licence expired on {expires:%d %b %Y}.", days_left=left, **info)
    return Check(True, f"Licensed to {info['customer']} until {expires:%d %b %Y}.", days_left=left, **info)
