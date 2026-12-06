"""X.509v3 extensions for the root and leaf certs, as openssl config text.

The profiles (validity, key usages) come from pki/ca-config.json; the
domain-specific URLs (CRL, issuer) are added here, since mine.info.domain is
private and doesn't belong in that public file.
"""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path

ROOT_SECTION = "root_ext"
LEAF_SECTION = "leaf_ext"

# Everything that ends up inside the config text is checked against this, so
# a SAN or domain can't smuggle in a `,`, newline or other config syntax.
_NAME_RE = re.compile(r"^[A-Za-z0-9*._-]+$")

# default_md: openssl would sign with SHA-256 even for a P-384 or RSA-4096 CA;
# ML-DSA has no separate digest and ignores it.
_HEADER = "[req]\ndistinguished_name = dn\nprompt = no\ndefault_md = sha384\n[dn]\n"


def load_profiles(path: Path) -> dict:
    return json.loads(path.read_text())


def root_days(config: dict) -> int:
    return int(config["root"]["days"])


def profile(config: dict, name: str) -> dict:
    try:
        return config["profiles"][name]
    except KeyError:
        raise ValueError(f"profile {name!r} not found, expected one of {sorted(config.get('profiles', {}))}") from None


def root_config() -> str:
    return (
        _HEADER
        + f"[{ROOT_SECTION}]\n"
        + "basicConstraints = critical,CA:true\n"
        + "keyUsage = critical,keyCertSign,cRLSign\n"
        + "subjectKeyIdentifier = hash\n"
    )


def san_entry(name: str) -> str:
    try:
        return f"IP:{ipaddress.ip_address(name)}"
    except ValueError:
        pass
    if not _NAME_RE.match(name):
        raise ValueError(f"invalid SAN {name!r}: expected a DNS name or an IP address")
    return f"DNS:{name}"


def leaf_sans(cn: str, sans: list[str]) -> list[str]:
    """The CN first if it is a host name or IP (browsers ignore the CN, only
    SANs count), then `sans`, de-duplicated in order."""
    try:
        san_entry(cn)
        head = [cn]
    except ValueError:
        head = []
    return list(dict.fromkeys([*head, *sans]))


def leaf_config(*, prof: dict, sans: list[str], domain: str, key_algo: str) -> str:
    if not _NAME_RE.match(domain):
        raise ValueError(f"invalid domain {domain!r}")
    key_usage = list(prof.get("key_usage", ["digitalSignature"]))
    # TLS 1.2 RSA key exchange encrypts to the key; nothing else needs it
    if key_algo.startswith("rsa") and "keyEncipherment" not in key_usage:
        key_usage.append("keyEncipherment")
    lines = [
        f"[{LEAF_SECTION}]",
        "basicConstraints = critical,CA:false",
        "keyUsage = critical," + ",".join(key_usage),
        "subjectKeyIdentifier = hash",
        "authorityKeyIdentifier = keyid:always",
        f"crlDistributionPoints = URI:https://pki.{domain}/crl.pem",
        f"authorityInfoAccess = caIssuers;URI:https://pki.{domain}/root-ca.pem",
    ]
    if prof.get("ext_key_usage"):
        lines.append("extendedKeyUsage = " + ",".join(prof["ext_key_usage"]))
    if sans:
        lines.append("subjectAltName = " + ",".join(san_entry(s) for s in sans))
    return _HEADER + "\n".join(lines) + "\n"
