"""Thin wrappers around the `openssl` CLI (needs OpenSSL >= 3.5 for ML-DSA).

Only shells out; the X.509 profile logic lives in extensions.py and the
revocation bookkeeping in ledger.py, which carry the unit tests. This module
is covered by tests/test_openssl_integration.py against the real binary.

Private keys never touch disk: every key goes to `openssl` through an
anonymous pipe (`/dev/fd/N`), never a file and never argv. Non-secret inputs
(the extension config, the CRL index) go through a private temp directory.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

# `genpkey` arguments per key algorithm. ML-DSA keys are written seed-only:
# Go's crypto/x509 (Caddy, ...) rejects keys that carry seed and expanded key.
KEY_ALGOS: dict[str, list[str]] = {
    "mldsa87": ["-algorithm", "ML-DSA-87", "-provparam", "ml-dsa.output_formats=seed-only"],
    "mldsa65": ["-algorithm", "ML-DSA-65", "-provparam", "ml-dsa.output_formats=seed-only"],
    "p384": ["-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-384"],
    "rsa4096": ["-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:4096"],
}

# A pipe holds 64 KiB on Linux; everything is written before openssl starts.
_PIPE_LIMIT = 60_000


def _run(args: list[str], *, secrets: dict[str, str] | None = None) -> str:
    """Run `openssl <args>`. An argument that is exactly `{name}` is replaced
    by a `/dev/fd/N` path whose pipe carries `secrets[name]`."""
    readers: list[int] = []
    substitutions: dict[str, str] = {}
    try:
        for name, data in (secrets or {}).items():
            payload = data.encode()
            if len(payload) > _PIPE_LIMIT:
                raise ValueError(f"secret {name!r} is too large for a pipe")
            r, w = os.pipe()
            readers.append(r)
            with os.fdopen(w, "wb") as writer:
                writer.write(payload)
            substitutions["{" + name + "}"] = f"/dev/fd/{r}"
        # whole-argument match only, so a CN containing braces is left alone
        argv = ["openssl", *(substitutions.get(a, a) for a in args)]
        result = subprocess.run(
            argv,
            pass_fds=readers,
            capture_output=True,
            text=True,
            check=True,
            # never read a system/user openssl.cnf: only the config we pass counts
            env={**os.environ, "OPENSSL_CONF": "/dev/null"},
        )
        return result.stdout
    finally:
        for r in readers:
            os.close(r)


def genkey(algo: str) -> str:
    if algo not in KEY_ALGOS:
        raise ValueError(f"unknown key algorithm {algo!r}, expected one of {sorted(KEY_ALGOS)}")
    return _run(["genpkey", *KEY_ALGOS[algo]])


def make_cert(
    *,
    key_pem: str,
    cn: str,
    days: int,
    serial: int,
    config: str,
    section: str,
    ca: Path | None = None,
    ca_key_pem: str | None = None,
) -> str:
    """Create a certificate for `key_pem`: self-signed when `ca` is None,
    otherwise signed by `ca`/`ca_key_pem`. `config` is an openssl config
    whose `[section]` holds the X.509v3 extensions (see extensions.py)."""
    if (ca is None) != (ca_key_pem is None):
        raise ValueError("ca and ca_key_pem go together")
    secrets = {"key": key_pem}
    with tempfile.TemporaryDirectory() as tmp:
        config_path = Path(tmp) / "openssl.cnf"
        config_path.write_text(config)
        args = [
            "req", "-x509", "-new",
            "-config", str(config_path), "-extensions", section,
            "-key", "{key}",
            "-subj", "/CN=" + _escape_dn(cn),
            "-days", str(days),
            "-set_serial", hex(serial),
        ]
        if ca is not None:
            args += ["-CA", str(ca), "-CAkey", "{ca_key}"]
            secrets["ca_key"] = ca_key_pem
        return _run(args, secrets=secrets)


def gencrl(*, ca: Path, ca_key_pem: str, index: str, crl_number: int, days: int) -> str:
    """Sign a CRL listing the revoked entries of `index` (an openssl `ca`
    database, see ledger.index_txt)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "index.txt").write_text(index)
        (tmp_path / "crlnumber").write_text(f"{crl_number:02X}\n")
        config_path = tmp_path / "ca.cnf"
        config_path.write_text(
            "[ca]\ndefault_ca = pki\n"
            "[pki]\n"
            f"database = {tmp_path / 'index.txt'}\n"
            f"crlnumber = {tmp_path / 'crlnumber'}\n"
            # SHA-384 for a P-384/RSA CA (openssl's default is SHA-256);
            # ML-DSA has no separate digest and ignores it
            "default_md = sha384\n"
            "crl_extensions = crl_ext\n"
            "[crl_ext]\nauthorityKeyIdentifier = keyid:always\n"
        )
        return _run(
            [
                "ca", "-gencrl", "-batch",
                "-config", str(config_path),
                "-cert", str(ca),
                "-keyfile", "{ca_key}",
                "-crldays", str(days),
            ],
            secrets={"ca_key": ca_key_pem},
        )


def crl_next_update(crl: Path) -> str:
    """The CRL's nextUpdate as "2027-12-03T20:42:29Z"."""
    out = _run(["crl", "-in", str(crl), "-noout", "-nextupdate", "-dateopt", "iso_8601"])
    return _iso(out.strip().removeprefix("nextUpdate="))


@dataclass(frozen=True)
class CertInfo:
    common_name: str
    serial: int
    subject_key_id: str  # "AB:CD:..." as openssl prints it
    authority_key_id: str | None  # None for a root without the extension
    not_before: str  # "2026-12-03T20:42:28Z"
    not_after: str


def certinfo(cert_pem: str) -> CertInfo:
    out = _run(
        [
            "x509", "-in", "{cert}", "-noout",
            "-subject", "-nameopt", "sep_multiline,utf8",
            "-serial", "-dates", "-dateopt", "iso_8601",
            "-ext", "subjectKeyIdentifier,authorityKeyIdentifier",
        ],
        secrets={"cert": cert_pem},
    )
    return parse_certinfo(out)


def parse_certinfo(out: str) -> CertInfo:
    """Parse the output of the `openssl x509` call in certinfo()."""
    fields: dict[str, str] = {}
    lines = out.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("CN="):
            fields["cn"] = stripped.removeprefix("CN=")
        elif "=" in line and not line.startswith(" "):
            key, _, value = line.partition("=")
            fields[key] = value
        elif stripped.startswith("X509v3 Subject Key Identifier"):
            fields["ski"] = lines[i + 1].strip()
        elif stripped.startswith("X509v3 Authority Key Identifier"):
            fields["aki"] = lines[i + 1].strip().removeprefix("keyid:")
    return CertInfo(
        common_name=fields.get("cn", ""),
        serial=int(fields["serial"], 16),
        subject_key_id=fields["ski"],
        authority_key_id=fields.get("aki"),
        not_before=_iso(fields["notBefore"]),
        not_after=_iso(fields["notAfter"]),
    )


def _iso(openssl_date: str) -> str:
    """"2029-12-02 20:42:28Z" (`-dateopt iso_8601`) -> "2029-12-02T20:42:28Z"."""
    dt = datetime.strptime(openssl_date.strip(), "%Y-%m-%d %H:%M:%SZ").replace(tzinfo=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _escape_dn(value: str) -> str:
    """`-subj` treats `/`, `+`, `=` and `\\` as syntax."""
    for ch in "\\/+=":
        value = value.replace(ch, "\\" + ch)
    return value
