"""Well-known paths, resolved from the nixos repo's root.

The root is found by searching upward from the current directory for
`flake.nix` -- the one file that unambiguously marks it -- rather than
assuming cwd *is* the root. That assumption broke in practice: running
`pki` commands from inside `pki/` (a directory that itself contains real
content, easy to `cd` into by habit) silently wrote everything one level
too deep, with no error until a later command failed on a missing file
with no clear message pointing at the real cause.

Every function here is resolved lazily (called only when actually
needed), not at import time.

Every path helper takes the CA role it belongs to (see ca.py) and defaults
to the root, so all the pre-intermediate call sites keep their meaning. The
root keeps the *flat* private layout it has always had
(`issued-certs.json`, `root-ca-key.age`, `issued/`); every other role gets
its own subdirectory named after it, which is what keeps an old root ledger
readable instead of silently orphaning it.
"""

from __future__ import annotations

import functools
from pathlib import Path

from . import ca as ca_mod


class RepoRootNotFoundError(RuntimeError):
    pass


def find_repo_root(start: Path | None = None) -> Path:
    """Search upward from `start` (default: cwd) for flake.nix."""
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "flake.nix").is_file():
            return candidate
    raise RepoRootNotFoundError(
        f"no flake.nix found in {current} or any parent directory -- "
        "run this from inside the nixos repo checkout (or a subdirectory of it)"
    )


@functools.lru_cache(maxsize=1)
def root() -> Path:
    return find_repo_root()


def pki_dir() -> Path:
    return root() / "pki"


def ca_cert(ca: str = ca_mod.ROOT) -> Path:
    return pki_dir() / ca_mod.cert_name(ca)


def ca_config() -> Path:
    return pki_dir() / "ca-config.json"


def crl(ca: str = ca_mod.ROOT) -> Path:
    return pki_dir() / ca_mod.crl_name(ca)


# Outside noxa's host-rekey system entirely (see pki/README.md's key
# custody model) -- lives in the same private submodule as agenix
# secrets, but isn't one: nothing ever rekeys it to a host.
def external_private_pki() -> Path:
    return root() / "external" / "private" / "secrets" / "pki"


def ca_dir(ca: str = ca_mod.ROOT) -> Path:
    """The private directory holding one CA's key, ledger and issued certs.
    The root's is the flat directory itself (historical layout)."""
    ca_mod.check(ca)
    if ca == ca_mod.ROOT:
        return external_private_pki()
    return external_private_pki() / ca


def ca_key_ciphertext(ca: str = ca_mod.ROOT) -> Path:
    return ca_dir(ca) / f"{ca}-ca-key.age"


def issued_certs_ledger(ca: str = ca_mod.ROOT) -> Path:
    # Private, not public `pki/` -- CN/SANs/full cert PEMs for every
    # issued cert reveal internal hostnames/topology, so this lives next
    # to the CA key in the private submodule instead. One ledger per
    # issuer: which CA signed a cert is what a CRL has to be built from.
    return ca_dir(ca) / "issued-certs.json"


def issued_cert(name: str, ca: str = ca_mod.ROOT) -> Path:
    # Same reasoning as issued_certs_ledger() above -- the individual
    # cert PEMs are exactly as revealing as the ledger that already
    # duplicates their content, so they live in the same place.
    return ca_dir(ca) / "issued" / f"{name}.pem"


def issued_chain(name: str, ca: str = ca_mod.ROOT) -> Path:
    """The leaf followed by its issuer's certificate -- one file to hand to
    a TLS peer, which then needs no AIA fetch. For the root's leaves this is
    exactly the leaf + root-ca.pem pair pki/README.md already tells you to
    concatenate into a vhost's cert.pem."""
    return ca_dir(ca) / "issued" / f"{name}-chain.pem"


def issued_generation(name: str, serial_hex: str, ca: str = ca_mod.ROOT) -> Path:
    """The public certificate of one generation under `name`, named by its
    lowercase hex serial. Kept after a renewal, so the older certificate can
    still be inspected or installed without reading the JSON ledger. Private
    keys are never kept per generation."""
    return ca_dir(ca) / "issued" / name / f"{serial_hex}.pem"



def host_secrets(host: str) -> Path:
    """A host's agenix source secrets in the private submodule,
    `external/private/secrets/host/<host>/`. Each noxa module gets a
    subdirectory there, see host_secret()."""
    if not host or "/" in host or host.startswith("."):
        raise ValueError(f"invalid host name {host!r}")
    return root() / "external" / "private" / "secrets" / "host" / host


def host_secret(host: str, ident: str, module: str = "mine.tls") -> Path:
    """The age file of one host secret: `<host_secrets>/<module>/<ident>.age`,
    where noxa maps the module's dots to dashes in the directory name
    (`mine.tls` -> `mine-tls`). These files are encrypted to the master
    identity, not the host: `agenix rekey` re-encrypts them for the host
    into `secrets/rekeyed/`."""
    return host_secrets(host) / module.replace(".", "-") / f"{ident}.age"
