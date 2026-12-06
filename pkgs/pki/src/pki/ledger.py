"""The cert-issuance ledger: a plain, human-reviewable, git-diffable JSON
file (external/private/secrets/pki/issued-certs.json) that's the single
source of truth for what's been issued and revoked. `index_txt()` turns it
into the openssl `ca` database that `pki gencrl` signs a CRL from; nothing
database-shaped is ever committed.

Entries: `serial` is a decimal string, `authority_key_id` is "AB:CD:..." and
the dates are "2026-12-07T23:30:00Z" (the format cfssl used, kept so entries
from before the switch to openssl stay readable).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

# RFC 5280 §5.3.1 CRLReason (value 7 is reserved/unused).
REVOCATION_REASONS = {
    "unspecified": 0,
    "keycompromise": 1,
    "cacompromise": 2,
    "affiliationchanged": 3,
    "superseded": 4,
    "cessationofoperation": 5,
    "certificatehold": 6,
    "removefromcrl": 8,
    "privilegewithdrawn": 9,
    "aacompromise": 10,
}

# The spelling openssl `ca` expects in index.txt.
_OPENSSL_REASONS = {
    "unspecified": "unspecified",
    "keycompromise": "keyCompromise",
    "cacompromise": "CACompromise",
    "affiliationchanged": "affiliationChanged",
    "superseded": "superseded",
    "cessationofoperation": "cessationOfOperation",
    "certificatehold": "certificateHold",
    "removefromcrl": "removeFromCRL",
    # openssl `ca` has no names for these two; "unspecified" keeps the entry on the CRL
    "privilegewithdrawn": "unspecified",
    "aacompromise": "unspecified",
}

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def normalize_key_id(key_id: str) -> str:
    """"65:56:EC:45" and "6556ec45" -> "6556ec45"."""
    return key_id.replace(":", "").lower()


def load(path: Path) -> dict:
    if not path.exists():
        return {"certs": {}}
    return json.loads(path.read_text())


def save(path: Path, ledger: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n")


def record_issued(
    ledger: dict,
    *,
    name: str,
    cn: str,
    sans: list[str],
    profile: str,
    serial: str,
    authority_key_id: str,
    not_before: str,
    not_after: str,
    pem: str,
) -> dict:
    ledger.setdefault("certs", {})[name] = {
        "cn": cn,
        "sans": sans,
        "profile": profile,
        "serial": serial,
        "authority_key_id": authority_key_id,
        "not_before": not_before,
        "not_after": not_after,
        "pem": pem,
        "revoked": False,
        "revoked_at": None,
        "reason": None,
    }
    return ledger


def mark_revoked(ledger: dict, name: str, reason: str = "unspecified") -> dict:
    if reason not in REVOCATION_REASONS:
        raise ValueError(f"unknown revocation reason {reason!r}, expected one of {sorted(REVOCATION_REASONS)}")
    certs = ledger.get("certs", {})
    if name not in certs:
        raise KeyError(f"{name!r} is not in the ledger -- nothing to revoke")
    certs[name]["revoked"] = True
    certs[name]["revoked_at"] = datetime.now(timezone.utc).strftime(_TIME_FORMAT)
    certs[name]["reason"] = reason
    return ledger


def _asn1_time(ledger_time: str) -> str:
    """RFC 5280 §4.1.2.5: UTCTime (YYMMDDHHMMSSZ) before 2050, else
    GeneralizedTime -- what openssl `ca` stores in index.txt."""
    dt = datetime.strptime(ledger_time, _TIME_FORMAT)
    return dt.strftime("%y%m%d%H%M%SZ" if dt.year < 2050 else "%Y%m%d%H%M%SZ")


def index_txt(ledger: dict, *, authority_key_id: str) -> str:
    """The openssl `ca` database for `gencrl`: one `R` line per revoked cert
    issued by the CA with `authority_key_id` (certs of an older root are
    left out -- that root's CRL is not ours to sign). Valid certs need no
    line, a CRL only lists revocations."""
    wanted = normalize_key_id(authority_key_id)
    lines = []
    for entry in ledger.get("certs", {}).values():
        if not entry["revoked"] or normalize_key_id(entry["authority_key_id"]) != wanted:
            continue
        lines.append(
            "\t".join(
                [
                    "R",
                    _asn1_time(entry["not_after"]),
                    f"{_asn1_time(entry['revoked_at'])},{_OPENSSL_REASONS[entry['reason']]}",
                    f"{int(entry['serial']):X}",
                    "unknown",
                    "/CN=" + entry["cn"].replace("/", "\\/"),
                ]
            )
        )
    return "".join(line + "\n" for line in lines)
