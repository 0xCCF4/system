"""The only module that ever touches a CA key. Every function here runs
off-host, by whoever holds it -- never on lux, never automated.

A CA key is never written to disk in plaintext, not even transiently:
`init()`/`init_intermediate()` encrypt it with `age` the moment `openssl`
produces it and only ever return the ciphertext; `issue()`/`gencrl()` decrypt
it straight into this process's memory and hand it to `openssl` through a
pipe (see openssl.py), never a file.

There is at most one intermediate level: the root signs the client
intermediate, and leaves are signed either by the root (server certs) or by
that intermediate (client certs). init_intermediate() is the only place a CA
key is ever used as material without being the one being created.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from pathlib import Path

from . import age as age_mod
from . import extensions
from . import openssl


@dataclass(frozen=True)
class InitResult:
    ca_key_ciphertext: bytes  # age-encrypted -- the plaintext never leaves init()
    ca_cert_pem: str


def random_serial() -> int:
    """159 random bits: positive, below the 20-octet limit of RFC 5280, and
    more than the 64 bits of entropy the CA/B Forum asks for."""
    return secrets.randbits(159) | 1


def init(*, cn: str, key_algo: str, days: int, recipients: list[str]) -> InitResult:
    """Bootstrap: self-sign the CA, encrypt its key to `recipients`
    immediately."""
    ca_key_pem = openssl.genkey(key_algo)
    ca_cert_pem = openssl.make_cert(
        key_pem=ca_key_pem,
        cn=cn,
        days=days,
        serial=random_serial(),
        config=extensions.root_config(),
        section=extensions.ROOT_SECTION,
    )
    ca_key_ciphertext = age_mod.encrypt(recipients=recipients, plaintext=ca_key_pem)
    return InitResult(ca_key_ciphertext=ca_key_ciphertext, ca_cert_pem=ca_cert_pem)


def _decrypt_ca_key(*, ca_key_ciphertext: Path, identity: Path) -> str:
    """The plaintext only lives in this process's memory and the pipe to
    `openssl`."""
    return age_mod.decrypt(identity=identity, ciphertext_path=ca_key_ciphertext)


def init_intermediate(
    *,
    cn: str,
    key_algo: str,
    days: int,
    recipients: list[str],
    config: str,
    parent_cert: Path,
    parent_key_ciphertext: Path,
    identity: Path,
) -> InitResult:
    """Create an intermediate: a fresh key signed by the parent CA, then
    encrypted to `recipients` immediately. `config` comes from
    extensions.intermediate_config(). Returns only the ciphertext, like
    init()."""
    parent_key_pem = _decrypt_ca_key(ca_key_ciphertext=parent_key_ciphertext, identity=identity)
    key_pem = openssl.genkey(key_algo)
    ca_cert_pem = openssl.make_cert(
        key_pem=key_pem,
        cn=cn,
        days=days,
        serial=random_serial(),
        config=config,
        section=extensions.INTERMEDIATE_SECTION,
        ca=parent_cert,
        ca_key_pem=parent_key_pem,
    )
    ca_key_ciphertext = age_mod.encrypt(recipients=recipients, plaintext=key_pem)
    return InitResult(ca_key_ciphertext=ca_key_ciphertext, ca_cert_pem=ca_cert_pem)


def issue(
    *,
    cn: str,
    ous: tuple[str, ...] = (),
    key_algo: str,
    days: int,
    config: str,
    ca: Path,
    ca_key_ciphertext: Path,
    identity: Path,
) -> tuple[str, str]:
    """Generate a leaf key and sign its cert with the CA (the root, or the
    client intermediate). `config` comes from extensions.leaf_config().
    `ous` are the subject's OU values. Returns (key_pem, cert_pem)."""
    ca_key_pem = _decrypt_ca_key(ca_key_ciphertext=ca_key_ciphertext, identity=identity)
    key_pem = openssl.genkey(key_algo)
    cert_pem = openssl.make_cert(
        key_pem=key_pem,
        cn=cn,
        days=days,
        serial=random_serial(),
        config=config,
        section=extensions.LEAF_SECTION,
        ous=ous,
        ca=ca,
        ca_key_pem=ca_key_pem,
    )
    return key_pem, cert_pem


def gencrl(
    *, ca: Path, ca_key_ciphertext: Path, identity: Path, index: str, crl_number: int, days: int
) -> str:
    """Sign a CRL for the revoked entries in `index` (ledger.index_txt),
    with whichever CA's key is passed -- never with another issuer's.
    Needs the CA key: there is no delegated CRL signer."""
    ca_key_pem = _decrypt_ca_key(ca_key_ciphertext=ca_key_ciphertext, identity=identity)
    return openssl.gencrl(ca=ca, ca_key_pem=ca_key_pem, index=index, crl_number=crl_number, days=days)
