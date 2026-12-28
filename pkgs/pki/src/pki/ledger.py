"""The cert-issuance ledger: a plain, human-reviewable, git-diffable JSON
file (external/private/secrets/pki/issued-certs.json) that's the single
source of truth for what's been issued and revoked. `index_txt()` turns it
into the openssl `ca` database that `pki gencrl` signs a CRL from; nothing
database-shaped is ever committed.

`certs` maps a name to an ordered list of generations, oldest first. A name
is therefore a certificate identity that may hold several certificates: a
renewal appends a generation instead of replacing the previous one, so a
certificate that is still deployed stays in the ledger (and on the CRL if it
is revoked) until it expires. Each generation carries its own key material
fingerprint, validity and revocation state:

  serial            decimal string, like the cfssl-era entries
  authority_key_id  "AB:CD:..."
  not_before        "2026-12-07T23:30:00Z"
  not_after         same format
  ous               subject OU values (group names) in order
  superseded_by     decimal serial of the next generation, null for the newest
  revoked           bool, with revoked_at and reason

There is one ledger per issuing CA (see repo.issued_certs_ledger(ca)): a CRL
is built from the revocations of a single issuer's key, and mixing two
issuers in one file is how a CRL ends up signed by the wrong CA.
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


def serial_to_hex(serial: str | int) -> str:
    """The serial as lowercase hex, the spelling `pki revoke --serial` takes
    and the per-generation certificate file is named after."""
    return f"{int(serial):x}"


def load(path: Path) -> dict:
    if not path.exists():
        return {"certs": {}}
    return json.loads(path.read_text())


def save(path: Path, ledger: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n")


def generations(ledger: dict, name: str) -> list[dict]:
    """Every generation held under `name`, oldest first (empty if unknown)."""
    return ledger.get("certs", {}).get(name, [])


def newest(ledger: dict, name: str) -> dict | None:
    gens = generations(ledger, name)
    return gens[-1] if gens else None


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
    ous: list[str] | None = None,
) -> dict:
    """Append a generation under `name`, superseding the previous newest."""
    certs = ledger.setdefault("certs", {})
    gens = certs.setdefault(name, [])
    if gens:
        gens[-1]["superseded_by"] = serial
    gens.append(
        {
            "cn": cn,
            "sans": sans,
            "ous": list(ous or []),
            "profile": profile,
            "serial": serial,
            "authority_key_id": authority_key_id,
            "not_before": not_before,
            "not_after": not_after,
            "pem": pem,
            "revoked": False,
            "revoked_at": None,
            "reason": None,
            "superseded_by": None,
        }
    )
    return ledger


def mark_revoked(
    ledger: dict,
    name: str,
    reason: str = "unspecified",
    *,
    serial: str | None = None,
    all_generations: bool = False,
) -> dict:
    """Mark one generation of `name` revoked: the newest by default, one
    named by its hex `serial`, or every generation with `all_generations`."""
    if reason not in REVOCATION_REASONS:
        raise ValueError(f"unknown revocation reason {reason!r}, expected one of {sorted(REVOCATION_REASONS)}")
    certs = ledger.get("certs", {})
    if name not in certs:
        raise KeyError(f"{name!r} is not in the ledger -- nothing to revoke")
    gens = certs[name]
    if serial is not None and all_generations:
        raise ValueError("--serial and --all are mutually exclusive")
    if all_generations:
        targets = gens
    elif serial is not None:
        try:
            wanted = int(str(serial), 16)
        except ValueError:
            raise ValueError(f"invalid serial {serial!r} -- expected hex digits") from None
        targets = [gen for gen in gens if int(gen["serial"]) == wanted]
        if not targets:
            known = ", ".join(serial_to_hex(gen["serial"]) for gen in gens)
            raise KeyError(f"{name!r} has no certificate with serial {serial} -- known serials: {known}")
    else:
        targets = [gens[-1]]
    now = datetime.now(timezone.utc).strftime(_TIME_FORMAT)
    for gen in targets:
        gen["revoked"] = True
        gen["revoked_at"] = now
        gen["reason"] = reason
    return ledger


def _index_serial(serial: str) -> str:
    """The serial for index.txt as "AB12CD", zero-padded to an even number of
    hex digits: `openssl ca` refuses an odd-length one ("bad serial number
    length"), and 1 in 16 random serials has a leading zero nibble."""
    hex_serial = serial_to_hex(serial).upper()
    return hex_serial if len(hex_serial) % 2 == 0 else "0" + hex_serial


def _asn1_time(ledger_time: str) -> str:
    """RFC 5280 §4.1.2.5: UTCTime (YYMMDDHHMMSSZ) before 2050, else
    GeneralizedTime -- what openssl `ca` stores in index.txt."""
    dt = datetime.strptime(ledger_time, _TIME_FORMAT)
    return dt.strftime("%y%m%d%H%M%SZ" if dt.year < 2050 else "%Y%m%d%H%M%SZ")


def index_txt(ledger: dict, *, authority_key_id: str) -> str:
    """The openssl `ca` database for `gencrl`: one `R` line per revoked
    generation issued by the CA with `authority_key_id` (certs of an older
    root are left out -- that root's CRL is not ours to sign). Valid certs
    need no line, a CRL only lists revocations."""
    wanted = normalize_key_id(authority_key_id)
    lines = []
    for gens in ledger.get("certs", {}).values():
        for entry in gens:
            if not entry["revoked"] or normalize_key_id(entry["authority_key_id"]) != wanted:
                continue
            lines.append(
                "\t".join(
                    [
                        "R",
                        _asn1_time(entry["not_after"]),
                        f"{_asn1_time(entry['revoked_at'])},{_OPENSSL_REASONS[entry['reason']]}",
                        _index_serial(entry["serial"]),
                        "unknown",
                        "/CN=" + entry["cn"].replace("/", "\\/"),
                    ]
                )
            )
    return "".join(line + "\n" for line in lines)
