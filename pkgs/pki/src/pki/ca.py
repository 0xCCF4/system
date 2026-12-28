"""The CA roles this tool knows about: the one self-signed root, plus the
intermediates under it.

Two roles so far:

  root   -- self-signed, ML-DSA-87 by default. Signs the server leaves and
            the root CRL.
  client -- an intermediate signed by the root, with a classical key
            (rsa4096 by default). Reason: an OpenSSL TLS 1.3 client filters
            the certificates it *sends* on `signature_algorithms_cert`, which
            has no ML-DSA codepoints, so it never sends a client certificate
            whose issuer signature is ML-DSA-87. A classical intermediate in
            between makes the chain acceptable.

The public file names live here rather than in repo.py because they double
as the URL path components `pki issue` embeds into a leaf: extensions.py
needs the same rule but must not resolve any repo path to get it.

Nothing here touches the filesystem.
"""

from __future__ import annotations

ROOT = "root"
CLIENT = "client"

# role -> the role that signs it (None: self-signed). Adding an intermediate
# is one line here, plus its sections in pki/ca-config.json.
PARENTS: dict[str, str | None] = {
    ROOT: None,
    CLIENT: ROOT,
}

# Stable order for --ca choices and for `pki status`.
ALL: tuple[str, ...] = tuple(PARENTS)

# Roles that can sign another role -- the only valid `--parent` values.
PARENT_ROLES: tuple[str, ...] = tuple(dict.fromkeys(p for p in PARENTS.values() if p))


def check(role: str) -> str:
    if role not in PARENTS:
        raise ValueError(f"unknown CA {role!r}, expected one of {list(ALL)}")
    return role


def parent(role: str) -> str | None:
    """The role that signs `role`, or None for the self-signed root."""
    return PARENTS[check(role)]


def cert_name(role: str) -> str:
    """The public certificate's file name, also its URL path under pki.<domain>."""
    return f"{check(role)}-ca.pem"


def crl_name(role: str) -> str:
    """The public CRL's file name, also its URL path under pki.<domain>.
    The root's stays `crl.pem`: that URL is already embedded in every issued
    leaf, so renaming it would break revocation for all of them."""
    return "crl.pem" if check(role) == ROOT else f"{role}-crl.pem"
