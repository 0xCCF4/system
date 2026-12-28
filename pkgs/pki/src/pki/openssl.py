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


def _run(
    args: list[str],
    *,
    secrets: dict[str, str | bytes] | None = None,
    binary: bool = False,
) -> str | bytes:
    """Run `openssl <args>`. An argument that is exactly `{name}` is replaced
    by a `/dev/fd/N` path whose pipe carries `secrets[name]`; an argument that
    is exactly `file:{name}` becomes `file:/dev/fd/N`, which is how openssl's
    `-passin`/`-passout` read a password without it ever appearing in argv.

    Returns stdout as text, or as raw bytes with `binary=True` (a DER or
    PKCS#12 blob would not survive a text decode)."""
    readers: list[int] = []
    substitutions: dict[str, str] = {}
    try:
        for name, data in (secrets or {}).items():
            payload = data if isinstance(data, bytes) else data.encode()
            if len(payload) > _PIPE_LIMIT:
                raise ValueError(f"secret {name!r} is too large for a pipe")
            r, w = os.pipe()
            readers.append(r)
            with os.fdopen(w, "wb") as writer:
                writer.write(payload)
            substitutions["{" + name + "}"] = f"/dev/fd/{r}"
            substitutions["file:{" + name + "}"] = f"file:/dev/fd/{r}"
        # whole-argument match only, so a CN containing braces is left alone
        argv = ["openssl", *(substitutions.get(a, a) for a in args)]
        result = subprocess.run(
            argv,
            pass_fds=readers,
            capture_output=True,
            check=True,
            # never read a system/user openssl.cnf: only the config we pass counts
            env={**os.environ, "OPENSSL_CONF": "/dev/null"},
        )
        return result.stdout if binary else result.stdout.decode()
    except subprocess.CalledProcessError as exc:
        # keep error messages readable for cli.main, which prints .stderr
        exc.stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
        raise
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
    ous: tuple[str, ...] = (),
    ca: Path | None = None,
    ca_key_pem: str | None = None,
) -> str:
    """Create a certificate for `key_pem`: self-signed when `ca` is None,
    otherwise signed by `ca`/`ca_key_pem`. `config` is an openssl config
    whose `[section]` holds the X.509v3 extensions (see extensions.py).
    `ous` are the subject's OU values, in order (group names)."""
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
            "-subj", _subject(cn, ous),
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


# `-legacy` would need OpenSSL's legacy provider (RC2-40). 3DES with a SHA-1
# MAC is the older format every PKCS#12 importer still takes, and it lives in
# the default provider.
_PKCS12_LEGACY_ARGS = ["-certpbe", "PBE-SHA1-3DES", "-keypbe", "PBE-SHA1-3DES", "-macalg", "sha1"]


def pkcs12(*, key_pem: str, chain_pem: str, friendly_name: str, password: str, legacy: bool = False) -> bytes:
    """Bundle `key_pem` and `chain_pem` (the leaf first, then its issuer) into
    a PKCS#12 file and return its bytes.

    openssl pairs the certificate matching the key as the end entity and
    stores the others as its chain. The key and the chain go through two
    separate pipes (`-inkey`, `-in`): given one file holding both, `pkcs12`
    opens it twice, once for the key and once for the certificates, and a
    pipe can only be read once. A non-empty `password` goes through a third
    pipe (`-passout file:`), never argv; an empty one produces a bundle with
    an empty password, which `pk12util -W ""` imports.

    The default output is OpenSSL 3's AES-256-CBC with PBKDF2 and a
    SHA-256 MAC. `legacy=True` switches to 3DES with a SHA-1 MAC for
    importers that reject that, such as older Android releases."""
    args = ["pkcs12", "-export", "-inkey", "{key}", "-in", "{chain}", "-name", friendly_name]
    secrets: dict[str, str | bytes] = {"key": key_pem, "chain": chain_pem}
    if password:
        args += ["-passout", "file:{password}"]
        secrets["password"] = password + "\n"
    else:
        args += ["-passout", "pass:"]
    if legacy:
        args += _PKCS12_LEGACY_ARGS
    return _run(args, secrets=secrets, binary=True)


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


def _subject(cn: str, ous: tuple[str, ...]) -> str:
    """/CN=<cn>/OU=<g1>/OU=<g2>... -- openssl's `-subj` syntax, OUs in order."""
    return "".join(["/CN=" + _escape_dn(cn), *("/OU=" + _escape_dn(ou) for ou in ous)])


def _escape_dn(value: str) -> str:
    """`-subj` treats `/`, `+`, `=` and `\\` as syntax."""
    for ch in "\\/+=":
        value = value.replace(ch, "\\" + ch)
    return value
