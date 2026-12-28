"""Command-line entry point for the `pki` tool.

Subcommands, all run by the same person (the admin), always off-host,
always offline -- there is no automated or self-service issuance path
anywhere in this tool:
  init     -- bootstrap a CA: the root (default), or an intermediate under it
  issue    -- issue or renew a leaf cert under one of the CAs
  enroll   -- issue/renew a workstation user's client cert into the host's agenix secrets
  enroll-phone -- issue a phone's client cert and hand it over once via the LAN
  revoke   -- mark a cert revoked in that CA's ledger (no CA key)
  gencrl   -- sign a new CRL for one CA from its ledger
  status   -- list issued certs + days-to-expiry, and each CRL's next update

Several CA roles share this one tool (see ca.py): the ML-DSA-87 root, and a
classical `client` intermediate that it signs. Server leaves keep coming
straight from the root; client (mutual-TLS) leaves come from the intermediate,
because an OpenSSL TLS 1.3 client refuses to send a certificate whose issuer
signature is ML-DSA-87. Every command that signs or lists takes `--ca` and
defaults to the root, so nothing that worked before changes.

Revocation is CRL-only (no OCSP): `pki gencrl` signs a CRL offline, lux
serves it as a static file. Results get delivered to lux purely through the
normal Nix deploy path -- this tool never talks to lux over the network.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import age as age_mod
from . import ca as ca_mod
from . import certinfo as certinfo_mod
from . import extensions
from . import handoff as handoff_mod
from . import ledger as ledger_mod
from . import nixeval
from . import openssl
from . import repo
from . import root as root_mod

_EXPIRY_UNITS_TO_DAYS = {"d": 1, "y": 365}

DEFAULT_ROOT_KEY_ALGO = "mldsa87"
# OpenSSL's TLS 1.3 client filters on signature_algorithms_cert, which has no
# ML-DSA codepoints, so it never sends a client certificate whose issuer
# signature is ML-DSA-87. The client intermediate is classical for that
# reason; rsa4096 as the broadest floor (`--key-algo p384` works too).
DEFAULT_INTERMEDIATE_KEY_ALGO = "rsa4096"
# P-384: leaves are used by browsers/devices (e.g. home routers) that may not take an
# ML-DSA key; the signature on the leaf is still the root's (ML-DSA).
DEFAULT_LEAF_KEY_ALGO = "p384"
DEFAULT_CRL_DAYS = 365
# Device certificates from `enroll`/`enroll-phone`: a browser or a phone holds
# them, and neither can script a re-issue (see pki/README.md's lifetimes).
DEFAULT_DEVICE_DAYS = 365
# The workstation firewall must accept it from the LAN; open it by hand.
DEFAULT_ENROLL_PORT = 47321
DEFAULT_ENROLL_TIMEOUT = 600

# Per-role defaults, so `pki init --ca client` makes a usable client CA
# without repeating every flag (and never silently makes it ML-DSA).
_DEFAULT_CN = {ca_mod.ROOT: "0xCCF4 CA", ca_mod.CLIENT: "0xCCF4 Client CA"}
_DEFAULT_KEY_ALGO = {
    ca_mod.ROOT: DEFAULT_ROOT_KEY_ALGO,
    ca_mod.CLIENT: DEFAULT_INTERMEDIATE_KEY_ALGO,
}
_DEFAULT_PROFILE = {ca_mod.ROOT: "server", ca_mod.CLIENT: "client"}


def parse_expiry(value: str) -> int:
    """Parses `--expire`'s value ("30d", "1y") into days (a year is 365)."""
    error = argparse.ArgumentTypeError(
        f"invalid expiry {value!r} -- expected a positive number followed by d or y (e.g. 30d, 1y)"
    )
    if len(value) < 2 or value[-1] not in _EXPIRY_UNITS_TO_DAYS:
        raise error
    try:
        amount = int(value[:-1])
    except ValueError:
        raise error from None
    if amount <= 0:
        raise error
    return amount * _EXPIRY_UNITS_TO_DAYS[value[-1]]


def parse_sans(raw: list[str]) -> list[str]:
    """Flattens `--san`'s repeated/comma-separated values ("--san a,b
    --san c" or any mix) into a single order-preserving, de-duplicated
    list, dropping empty entries (a stray trailing comma, etc.)."""
    seen: dict[str, None] = {}
    for item in raw:
        for name in item.split(","):
            name = name.strip()
            if name:
                seen[name] = None
    return list(seen)


# A Linux user name (useradd's default NAME_REGEX without the trailing `$`):
# it ends up in the secret file names and in the ledger name.
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def parse_user(value: str) -> str:
    """`pki enroll`'s user argument, checked to be a plain Linux user name."""
    if not _USER_RE.match(value):
        raise argparse.ArgumentTypeError(
            f"invalid user {value!r} -- expected a Linux user name: a lowercase letter or _, "
            "then lowercase letters, digits, _ or -, at most 32 characters"
        )
    return value


def parse_ous(raw: list[str]) -> tuple[str, ...]:
    """`--ou` values in order, de-duplicated, each checked for DN syntax
    (a comma or slash there would change the subject)."""
    return tuple(dict.fromkeys(extensions.ou_entry(ou.strip()) for ou in raw))


_IDENTITY_HELP = (
    "private key file (age or ssh format) to decrypt the CA key with. Defaults to "
    "nixos/secrets.nix's master identity path (drawn live via `nix eval`) if omitted -- "
    "pass this explicitly if the CA key is encrypted to a different identity."
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pki")
    sub = parser.add_subparsers(dest="command", required=True)

    init_p = sub.add_parser("init", help="bootstrap a CA: the root (default) or an intermediate under it")
    _add_ca_choice(init_p, help_text="which CA to create (default root)")
    init_p.add_argument(
        "--parent", choices=ca_mod.PARENT_ROLES, default=None,
        help="the CA that signs this one -- defaults to the only choice (client -> root); "
        "must be omitted for --ca root, which is self-signed",
    )
    init_p.add_argument(
        "--cn", default=None,
        help="subject CN, defaults per CA (root: '0xCCF4 CA', client: '0xCCF4 Client CA')",
    )
    init_p.add_argument(
        "--key-algo", default=None, choices=sorted(openssl.KEY_ALGOS),
        help=f"CA key algorithm, defaults per CA (root: {DEFAULT_ROOT_KEY_ALGO}, "
        f"client: {DEFAULT_INTERMEDIATE_KEY_ALGO}); p384 for clients that can't verify ML-DSA",
    )
    init_p.add_argument(
        "--expire", type=parse_expiry, default=None, metavar="<N>d|<N>y",
        help="validity, defaults to root.days (root) or intermediate.days (intermediate) "
        "in pki/ca-config.json",
    )
    init_p.add_argument(
        "--recipient",
        action="append",
        default=None,
        dest="recipients",
        help="age or ssh public key to encrypt the CA key to -- repeatable. Defaults to "
        "nixos/secrets.nix's master identity pubkey (drawn live via `nix eval`) if omitted.",
    )
    init_p.add_argument(
        "--config", type=Path, default=None, help="defaults to the repo's own pki/ca-config.json"
    )
    init_p.add_argument(
        "--domain", default=None,
        help="domain the public pki.<domain> endpoints are served on -- only used for an "
        "intermediate, whose AIA caIssuers points at its parent's certificate there. "
        "Defaults to mine.info.domain (drawn live via `nix eval`) if omitted.",
    )
    init_p.add_argument("--identity", type=Path, default=None, help=_IDENTITY_HELP)
    init_p.add_argument(
        "--force",
        action="store_true",
        help="required if that CA already exists -- replacing it invalidates every cert issued under it",
    )

    issue_p = sub.add_parser("issue", help="issue/renew a leaf cert under a CA (offline)")
    issue_p.add_argument("name", help="a short local name for this cert, e.g. 'lux-matrix'")
    issue_p.add_argument("--cn", required=True)
    issue_p.add_argument(
        "--san", action="append", default=[], dest="sans", metavar="NAME[,NAME...]",
        help="a DNS name or IP this cert is also valid for -- repeatable (--san a --san b) and/or "
        "comma-separated (--san a,b) in a single flag; the CN itself is always included too",
    )
    issue_p.add_argument(
        "--ou", action="append", default=[], dest="ous", metavar="NAME",
        help="an organisational unit for the subject, e.g. a group name -- repeatable",
    )
    issue_p.add_argument(
        "--profile", default=None,
        help="which pki/ca-config.json profile to use, defaults per CA (root: server, client: client)",
    )
    issue_p.add_argument(
        "--expire", type=parse_expiry, default=None, metavar="<N>d|<N>y",
        help="override the profile's default validity, e.g. 30d, 1y",
    )
    issue_p.add_argument(
        "--key-algo", default=DEFAULT_LEAF_KEY_ALGO, choices=sorted(openssl.KEY_ALGOS),
        help=f"leaf key algorithm (default {DEFAULT_LEAF_KEY_ALGO}; rsa4096 for a device that doesn't "
        "support ECDSA keys)",
    )
    _add_signing_args(issue_p)
    issue_p.add_argument(
        "--config", type=Path, default=None, help="defaults to the repo's own pki/ca-config.json"
    )
    issue_p.add_argument(
        "--domain", default=None,
        help="domain the public pki.<domain> endpoints (CRL/issuer cert) are served on -- "
        "embedded into the cert's AIA/CRL Distribution Point extensions. Defaults to "
        "mine.info.domain (drawn live via `nix eval`) if omitted.",
    )

    enroll_p = sub.add_parser(
        "enroll",
        help="issue/renew one user's client cert on a workstation straight into the host's "
        "agenix secrets (mine-tls/client-<user>-*)",
    )
    enroll_p.add_argument("host", help="the host, e.g. 'ignis'")
    enroll_p.add_argument(
        "user", type=parse_user,
        help="the user on that host who holds the certificate, e.g. 'mx' (one of the host's "
        "mine.tls.clientCert.users) -- the ledger name is <host>-<user>",
    )
    _add_client_leaf_args(enroll_p, default_cn="<user>@<host>")
    enroll_p.add_argument(
        "--recipient",
        action="append",
        default=None,
        dest="recipients",
        help="age or ssh public key to encrypt the secrets to -- repeatable. Defaults to "
        "nixos/secrets.nix's master identity pubkey (drawn live via `nix eval`), which "
        "`agenix rekey` expects.",
    )
    _add_leaf_source_args(enroll_p)

    phone_p = sub.add_parser(
        "enroll-phone",
        help="issue a phone's client cert and serve it once over the LAN behind a QR code",
    )
    phone_p.add_argument("name", help="a short local name for the phone, e.g. 'pixel'")
    _add_client_leaf_args(phone_p, default_cn="the name")
    phone_p.add_argument(
        "--legacy", action="store_true",
        help="encrypt the PKCS#12 with 3DES/SHA-1 for Android releases that reject AES-256",
    )
    phone_p.add_argument(
        "--address", default=None,
        help="LAN address to serve on -- defaults to the one global RFC 1918 address "
        "outside wg*/tun* interfaces",
    )
    phone_p.add_argument(
        "--port", type=int, default=DEFAULT_ENROLL_PORT,
        help=f"TCP port to serve on (default {DEFAULT_ENROLL_PORT}); open it in the firewall first",
    )
    phone_p.add_argument(
        "--timeout", type=int, default=DEFAULT_ENROLL_TIMEOUT, metavar="SECONDS",
        help=f"give up after this many seconds without a download (default {DEFAULT_ENROLL_TIMEOUT})",
    )
    _add_leaf_source_args(phone_p)

    revoke_p = sub.add_parser("revoke", help="mark a cert revoked in a CA's ledger (no CA key needed)")
    revoke_p.add_argument("name")
    revoke_p.add_argument(
        "--serial", default=None, metavar="<hex>",
        help="revoke this generation (lowercase or uppercase hex, as `pki status` shows it) "
        "instead of the newest one",
    )
    revoke_p.add_argument(
        "--all", action="store_true", dest="all_generations",
        help="revoke every generation held under this name",
    )
    revoke_p.add_argument("--reason", default="unspecified", choices=sorted(ledger_mod.REVOCATION_REASONS))
    _add_ca_choice(revoke_p, help_text="whose ledger to mark it in (default root)")

    gencrl_p = sub.add_parser("gencrl", help="sign a new CRL for one CA from its ledger (offline)")
    _add_signing_args(gencrl_p)
    gencrl_p.add_argument(
        "--expire", type=parse_expiry, default=DEFAULT_CRL_DAYS, metavar="<N>d|<N>y",
        help=f"CRL validity (nextUpdate), default {DEFAULT_CRL_DAYS}d -- re-run before it runs out",
    )

    status_p = sub.add_parser("status", help="list issued certs + days-to-expiry from every ledger")
    status_p.add_argument(
        "--all", action="store_true", dest="all_generations",
        help="show every generation, including revoked and expired ones (default: the newest "
        "generation plus older ones that are still valid)",
    )

    return parser


def _add_client_leaf_args(parser: argparse.ArgumentParser, *, default_cn: str) -> None:
    """The subject and key flags shared by `enroll` and `enroll-phone`."""
    parser.add_argument("--cn", default=None, help=f"subject CN, defaults to {default_cn}")
    parser.add_argument(
        "--ou", action="append", default=[], dest="ous", metavar="NAME",
        help="an organisational unit for the subject, e.g. a group name -- repeatable",
    )
    parser.add_argument(
        "--expire", type=parse_expiry, default=DEFAULT_DEVICE_DAYS, metavar="<N>d|<N>y",
        help=f"validity (default {DEFAULT_DEVICE_DAYS}d: a browser or phone holds it)",
    )
    parser.add_argument(
        "--key-algo", default=DEFAULT_LEAF_KEY_ALGO, choices=sorted(openssl.KEY_ALGOS),
        help=f"leaf key algorithm (default {DEFAULT_LEAF_KEY_ALGO})",
    )


def _add_leaf_source_args(parser: argparse.ArgumentParser) -> None:
    """Where the client CA key, the domain and the profiles come from."""
    parser.add_argument("--identity", type=Path, default=None, help=_IDENTITY_HELP)
    parser.add_argument(
        "--domain", default=None,
        help="domain the public pki.<domain> endpoints are served on, embedded into the "
        "cert. Defaults to mine.info.domain (drawn live via `nix eval`) if omitted.",
    )
    parser.add_argument(
        "--config", type=Path, default=None, help="defaults to the repo's own pki/ca-config.json"
    )


def _add_ca_choice(parser: argparse.ArgumentParser, *, help_text: str) -> None:
    parser.add_argument("--ca", choices=ca_mod.ALL, default=ca_mod.ROOT, help=help_text)


def _add_signing_args(parser: argparse.ArgumentParser) -> None:
    _add_ca_choice(
        parser,
        help_text="which CA: root (default) signs server leaves and CRLs, "
        "client is the intermediate under it that signs client (mTLS) leaves",
    )
    parser.add_argument("--identity", type=Path, default=None, help=_IDENTITY_HELP)
    parser.add_argument(
        "--ca-cert", type=Path, default=None, dest="ca_cert",
        help="the CA certificate to sign with -- defaults to the one belonging to --ca",
    )
    parser.add_argument(
        "--ca-key", type=Path, default=None,
        help="the age-encrypted CA key -- defaults to the one belonging to --ca",
    )


def _resolve_identity(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    identity, _pubkey = nixeval.master_identity()
    return identity


def _resolve_recipients(explicit: list[str] | None) -> list[str]:
    if explicit is not None:
        return explicit
    _identity, pubkey = nixeval.master_identity()
    return [pubkey]


def _gencrl_command(role: str) -> str:
    """The exact `pki gencrl` line that re-signs one issuer's CRL."""
    return "pki gencrl" + ("" if role == ca_mod.ROOT else f" --ca {role}")


def _missing_ca_error(role: str, missing: list[Path]) -> ValueError:
    listed = ", ".join(str(p) for p in missing)
    return ValueError(
        f"the {role} CA is incomplete ({listed}) -- run `pki init"
        + (f" --ca {role}" if role != ca_mod.ROOT else "")
        + "` first"
    )


def cmd_init(args: argparse.Namespace) -> int:
    """Writes the CA cert straight to pki/<ca>-ca.pem and the age-encrypted
    key straight to external/private/secrets/pki/<ca>/ -- both real repo
    locations, resolved from wherever this checkout actually is (see
    repo.py). The root's paths are the flat historical ones.
    """
    role = args.ca
    parent = ca_mod.parent(role)
    if parent is None and args.parent is not None:
        raise ValueError(f"--ca {role} is self-signed -- drop --parent")
    if parent is not None and args.parent is not None and args.parent != parent:
        raise ValueError(
            f"--ca {role} is signed by {parent!r}, not {args.parent!r} -- only one intermediate level is supported"
        )

    ca_cert = repo.ca_cert(role)
    ca_key_ciphertext = repo.ca_key_ciphertext(role)
    existing = [p for p in (ca_cert, ca_key_ciphertext) if p.exists()]
    if existing and not args.force:
        existing_list = ", ".join(str(p) for p in existing)
        print(
            f"error: the {role} CA already exists ({existing_list}) -- pass --force to replace it",
            file=sys.stderr,
        )
        return 1

    # Check the parent before drawing anything from `nix eval`: an operator
    # who forgot the root should see that, not a nix error.
    parent_cert = parent_key = None
    if parent is not None:
        parent_cert = repo.ca_cert(parent)
        parent_key = repo.ca_key_ciphertext(parent)
        missing = [p for p in (parent_cert, parent_key) if not p.exists()]
        if missing:
            raise _missing_ca_error(parent, missing)

    config = extensions.load_profiles(args.config or repo.ca_config())
    days = args.expire if args.expire is not None else extensions.role_days(config, role)
    cn = args.cn or _DEFAULT_CN[role]
    key_algo = args.key_algo or _DEFAULT_KEY_ALGO[role]
    if parent is not None and key_algo.startswith("mldsa"):
        print(
            f"warning: an ML-DSA key on the {role} CA makes OpenSSL TLS 1.3 clients skip the "
            "client certificates it signs (signature_algorithms_cert has no ML-DSA codepoints)",
            file=sys.stderr,
        )

    recipients = _resolve_recipients(args.recipients)

    if parent is None:
        result = root_mod.init(cn=cn, key_algo=key_algo, days=days, recipients=recipients)
    else:
        domain = args.domain if args.domain is not None else nixeval.domain()
        result = root_mod.init_intermediate(
            cn=cn,
            key_algo=key_algo,
            days=days,
            recipients=recipients,
            config=extensions.intermediate_config(domain=domain, parent=parent),
            parent_cert=parent_cert,
            parent_key_ciphertext=parent_key,
            identity=_resolve_identity(args.identity),
        )

    ca_key_ciphertext.parent.mkdir(parents=True, exist_ok=True)
    ca_key_ciphertext.write_bytes(result.ca_key_ciphertext)

    ca_cert.parent.mkdir(parents=True, exist_ok=True)
    ca_cert.write_text(result.ca_cert_pem)

    signed_by = "itself" if parent is None else parent
    print(
        f"wrote {ca_key_ciphertext} (age-encrypted) and {ca_cert} "
        f"({role} CA, {key_algo}, {days}d, signed by {signed_by})"
    )
    return 0


@dataclass(frozen=True)
class IssuedLeaf:
    """What _issue_leaf() produced. The key exists only here, in memory: the
    caller decides whether it lands in a plaintext file (`pki issue`), in age
    files (`pki enroll`) or only in a PKCS#12 handed to a phone
    (`pki enroll-phone`)."""

    key_pem: str
    cert_pem: str
    chain_pem: str
    info: openssl.CertInfo
    cert_path: Path
    chain_path: Path


def _issue_leaf(
    *,
    name: str,
    role: str,
    cn: str,
    ous: tuple[str, ...],
    sans_raw: list[str],
    profile_name: str,
    days: int | None,
    key_algo: str,
    config_path: Path | None,
    domain: str | None,
    ca_cert: Path | None,
    ca_key: Path | None,
    identity: Path | None,
) -> IssuedLeaf:
    """Issue (or renew) the leaf `name` under `role` and record it: the
    ledger entry, the stable `<name>.pem` and `<name>-chain.pem`, one public
    PEM per generation, and the renewal message. Everything except the
    private key, which is returned and never written here. `days=None`
    takes the profile's validity, `domain=None` and `identity=None` draw
    the repo's own values via `nix eval`."""
    config = extensions.load_profiles(config_path or repo.ca_config())
    prof = extensions.profile(config, profile_name)
    days = days if days is not None else int(prof["days"])
    sans = extensions.leaf_sans(cn, parse_sans(sans_raw))
    domain = domain if domain is not None else nixeval.domain()
    ext_config = extensions.leaf_config(
        prof=prof, sans=sans, domain=domain, key_algo=key_algo, issuer=role
    )

    ca_cert = ca_cert or repo.ca_cert(role)
    ca_key_ciphertext = ca_key or repo.ca_key_ciphertext(role)
    missing = [p for p in (ca_cert, ca_key_ciphertext) if not p.exists()]
    if missing:
        raise _missing_ca_error(role, missing)

    key_pem, cert_pem = root_mod.issue(
        cn=cn,
        ous=ous,
        key_algo=key_algo,
        days=days,
        config=ext_config,
        ca=ca_cert,
        ca_key_ciphertext=ca_key_ciphertext,
        identity=_resolve_identity(identity),
    )

    info = openssl.certinfo(cert_pem)
    ledger_path = repo.issued_certs_ledger(role)
    data = ledger_mod.load(ledger_path)
    previous = ledger_mod.newest(data, name)
    ledger_mod.record_issued(
        data,
        name=name,
        cn=info.common_name,
        sans=sans,
        ous=list(ous),
        profile=profile_name,
        serial=str(info.serial),
        authority_key_id=info.authority_key_id or "",
        not_before=info.not_before,
        not_after=info.not_after,
        pem=cert_pem,
    )
    ledger_mod.save(ledger_path, data)

    cert_path = repo.issued_cert(name, role)
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_text(cert_pem)

    # The leaf followed by its issuer's certificate: one file to hand to a
    # TLS peer, which then needs no AIA fetch. For the client intermediate
    # this is the pair a mutual-TLS client must present.
    chain_pem = cert_pem.rstrip("\n") + "\n" + ca_cert.read_text()
    chain_path = repo.issued_chain(name, role)
    chain_path.write_text(chain_pem)

    # The stable paths above always hold the newest generation. Keep one
    # public PEM per generation too, so an older certificate can still be
    # inspected or installed without digging through the ledger JSON. Older
    # private keys are deliberately not kept.
    for gen in ledger_mod.generations(data, name):
        generation_path = repo.issued_generation(
            name, ledger_mod.serial_to_hex(gen["serial"]), role
        )
        generation_path.parent.mkdir(parents=True, exist_ok=True)
        generation_path.write_text(gen["pem"])

    if previous is not None:
        old_serial = ledger_mod.serial_to_hex(previous["serial"])
        new_serial = ledger_mod.serial_to_hex(info.serial)
        old_until = previous["not_after"][:10]
        print(
            f"{name}: {old_serial} (valid until {old_until}) -> "
            f"{new_serial} (valid until {info.not_after[:10]})"
        )
        print(
            f"  {old_serial} stays valid until {old_until}; once the change is complete, "
            f"revoke it with `{_revoke_command(name, role, old_serial)}`"
        )

    return IssuedLeaf(
        key_pem=key_pem,
        cert_pem=cert_pem,
        chain_pem=chain_pem,
        info=info,
        cert_path=cert_path,
        chain_path=chain_path,
    )


def _revoke_command(name: str, role: str, serial_hex: str) -> str:
    """The exact `pki revoke` line for one generation."""
    return f"pki revoke {name} --serial {serial_hex}" + ("" if role == ca_mod.ROOT else f" --ca {role}")


def cmd_issue(args: argparse.Namespace) -> int:
    role = args.ca
    leaf = _issue_leaf(
        name=args.name,
        role=role,
        cn=args.cn,
        ous=parse_ous(args.ous),
        sans_raw=args.sans,
        profile_name=args.profile or _DEFAULT_PROFILE[role],
        days=args.expire,
        key_algo=args.key_algo,
        config_path=args.config,
        domain=args.domain,
        ca_cert=args.ca_cert,
        ca_key=args.ca_key,
        identity=args.identity,
    )

    # Beside the cert, in the same private directory -- not the repo
    # root, which is the public, git-tracked tree the plaintext key must
    # never end up committed to.
    key_path = leaf.cert_path.parent / f"{args.name}-key.pem"
    key_path.touch(mode=0o600)
    key_path.write_text(leaf.key_pem)

    print(f"wrote {leaf.cert_path}, {key_path} and {leaf.chain_path} (leaf + {role} CA)")
    print(f"{key_path} is plaintext -- install it on the device or import it via `agenix edit`, "
          "then delete it here. Never commit it.")
    return 0


# The agenix secrets of one user's client certificate on a workstation: the
# idents `client-<user>-{chain,key,p12}` of module `mine.tls`, which noxa keeps
# in `<host>/mine-tls/`. nixos/tls.nix declares exactly these for every user in
# the host's `mine.tls.clientCert.users`.
ENROLL_MODULE = "mine.tls"
ENROLL_PARTS = ("chain", "key", "p12")
REKEY_COMMAND = "nix run .#agenix-rekey-sub -- rekey -a"


def enroll_ident(user: str, part: str) -> str:
    """The secret ident of one file of `user`'s certificate, e.g. `client-mx-key`."""
    return f"client-{user}-{part}"


def enroll_name(host: str, user: str) -> str:
    """The ledger name of `user`'s certificate on `host`. Per user, so each
    user's certificate renews and revokes on its own."""
    return f"{host}-{user}"


def cmd_enroll(args: argparse.Namespace) -> int:
    """Issue or renew one user's client certificate on a workstation and
    write it, age encrypted to the master identity, straight into the host's
    agenix secrets: the chain, the key and an empty-password PKCS#12 for the
    browsers (`home.mine.clientCerts` imports it with `pk12util -W ""`).
    The plaintext key only exists in memory and in the pipes to openssl and
    age."""
    host, user = args.host, args.user
    host_dir = repo.host_secrets(host)
    if not host_dir.is_dir():
        raise ValueError(f"{host_dir} does not exist -- is {host!r} a host of this repo?")
    targets = {
        part: repo.host_secret(host, enroll_ident(user, part), ENROLL_MODULE) for part in ENROLL_PARTS
    }
    name = enroll_name(host, user)

    # Resolve the recipients first: a failing `nix eval` must not leave a
    # ledger entry behind whose key was never stored anywhere.
    recipients = _resolve_recipients(args.recipients)
    cn = args.cn or f"{user}@{host}"
    leaf = _issue_leaf(
        name=name,
        role=ca_mod.CLIENT,
        cn=cn,
        ous=parse_ous(args.ous),
        sans_raw=[],
        profile_name=_DEFAULT_PROFILE[ca_mod.CLIENT],
        days=args.expire,
        key_algo=args.key_algo,
        config_path=args.config,
        domain=args.domain,
        ca_cert=None,
        ca_key=None,
        identity=args.identity,
    )
    p12 = openssl.pkcs12(key_pem=leaf.key_pem, chain_pem=leaf.chain_pem, friendly_name=cn, password="")

    # Encrypt all three before writing any, so a failing `age` leaves the
    # previous, matching set in place.
    ciphertexts = {
        "chain": age_mod.encrypt(recipients=recipients, plaintext=leaf.chain_pem),
        "key": age_mod.encrypt(recipients=recipients, plaintext=leaf.key_pem),
        "p12": age_mod.encrypt(recipients=recipients, plaintext=p12),
    }
    for part, path in targets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(ciphertexts[part])

    private = repo.root() / "external" / "private"
    secret_dir = targets["chain"].parent.relative_to(private)
    pki_dir = repo.ca_dir(ca_mod.CLIENT).relative_to(private)
    serial = ledger_mod.serial_to_hex(leaf.info.serial)
    print(
        f"wrote {', '.join(str(p) for p in targets.values())} "
        f"({name}, CN {cn}, serial {serial}, valid until {leaf.info.not_after[:10]}, age-encrypted)"
    )
    print("next:")
    print(f"  1. {REKEY_COMMAND}")
    print(f"  2. git -C external/private add {secret_dir} {pki_dir} secrets/rekeyed")
    print(f"  3. deploy {host}")
    print(f"  4. on {host}, as {user}: systemctl --user restart client-certs.service")

    # Before enroll took a user, the leaf of a host was recorded under the bare
    # host name. Point at it once the per-user one exists, so it gets revoked
    # instead of lingering until it expires.
    legacy = ledger_mod.newest(ledger_mod.load(repo.issued_certs_ledger(ca_mod.CLIENT)), host)
    if legacy is not None and not legacy.get("revoked"):
        legacy_serial = ledger_mod.serial_to_hex(legacy["serial"])
        print(
            f"note: the ledger still holds {host!r} (serial {legacy_serial}, valid until "
            f"{legacy['not_after'][:10]}) from before the per-user names. Once every user's "
            f"certificate on {host} is enrolled and deployed, revoke it with "
            f"`{_revoke_command(host, ca_mod.CLIENT, legacy_serial)}` and run `pki gencrl --ca client`"
        )
    return 0


def cmd_enroll_phone(args: argparse.Namespace) -> int:
    """Issue a phone's client certificate and hand it over once, over the
    LAN (see handoff.py): a PKCS#12 with a random password, served at an
    unguessable URL that a QR code on this screen carries. Nothing private
    touches disk; once the phone has downloaded the bundle, the key exists
    only there."""
    name = args.name
    if args.address is not None:
        address = args.address
    else:
        address = handoff_mod.pick_address(handoff_mod.read_ip_addrs())
    filename = f"{name}.p12"
    path = f"/{handoff_mod.url_token()}/{filename}"
    # Bind before issuing, so a busy port fails before the ledger changes.
    try:
        server = handoff_mod.OneShotServer(address=address, port=args.port, path=path, filename=filename)
    except OSError as exc:
        raise ValueError(f"cannot listen on {address}:{args.port}: {exc.strerror or exc}") from None

    try:
        cn = args.cn or name
        leaf = _issue_leaf(
            name=name,
            role=ca_mod.CLIENT,
            cn=cn,
            ous=parse_ous(args.ous),
            sans_raw=[],
            profile_name=_DEFAULT_PROFILE[ca_mod.CLIENT],
            days=args.expire,
            key_algo=args.key_algo,
            config_path=args.config,
            domain=args.domain,
            ca_cert=None,
            ca_key=None,
            identity=args.identity,
        )
        password = handoff_mod.phone_password()
        p12 = openssl.pkcs12(
            key_pem=leaf.key_pem,
            chain_pem=leaf.chain_pem,
            friendly_name=cn,
            password=password,
            legacy=args.legacy,
        )
    except BaseException:
        server.close()
        raise

    url = f"http://{address}:{server.port}{path}"
    serial = ledger_mod.serial_to_hex(leaf.info.serial)
    qr = handoff_mod.qr_ansi(url)
    print(f"{name}: serial {serial}, valid until {leaf.info.not_after[:10]}")
    print()
    if qr is not None:
        print(qr, end="" if qr.endswith("\n") else "\n")
    else:
        print("(qrencode not found, open the URL by hand)")
    print(f"URL:      {url}")
    print(f"password: {password}")
    print()
    print("On the phone (same Wi-Fi):")
    print("  1. scan the code and download the file")
    print("  2. Settings -> Security -> Encryption & credentials -> Install a certificate")
    print(f"     -> VPN & app user certificate, pick {filename}, enter the password above")
    print("  3. in DAVx5, pick the certificate in the account's client certificate setting")
    print(
        f"The phone must reach port {server.port} here: open it in the firewall first, e.g. "
        f"`sudo nft add rule inet nixos-fw input-allow ip saddr 192.168.0.0/16 tcp dport {server.port} accept`."
    )
    print(f"waiting up to {args.timeout}s for one download ...", flush=True)

    if server.serve(p12, timeout=args.timeout):
        print(f"downloaded by {server.downloaded_by}; the key now exists only on the phone")
        return 0
    print(
        f"error: nobody downloaded {filename} within {args.timeout}s. The key is gone, "
        f"so revoke the unused certificate with `{_revoke_command(name, ca_mod.CLIENT, serial)}` "
        "and run this again.",
        file=sys.stderr,
    )
    return 1


def cmd_revoke(args: argparse.Namespace) -> int:
    role = args.ca
    ledger_path = repo.issued_certs_ledger(role)
    data = ledger_mod.load(ledger_path)
    certs = data.get("certs", {})
    if args.name not in certs:
        others = [
            other
            for other in ca_mod.ALL
            if other != role and args.name in ledger_mod.load(repo.issued_certs_ledger(other)).get("certs", {})
        ]
        if others:
            raise ValueError(
                f"{args.name!r} is in the {', '.join(others)} ledger, not the {role} one -- "
                f"pass --ca {others[0]}"
            )
        raise KeyError(f"{args.name!r} is not in the ledger -- nothing to revoke")
    gens = certs[args.name]
    ledger_mod.mark_revoked(
        data,
        args.name,
        reason=args.reason,
        serial=args.serial,
        all_generations=args.all_generations,
    )
    ledger_mod.save(ledger_path, data)
    if args.all_generations:
        what = f"all {len(gens)} generations of {args.name!r}"
    elif args.serial is not None:
        what = f"{args.name!r} serial {args.serial}"
    else:
        what = f"{args.name!r} (serial {ledger_mod.serial_to_hex(gens[-1]['serial'])})"
    print(f"marked {what} revoked ({args.reason}) in {ledger_path} ({role} CA)")
    print(f"run `{_gencrl_command(role)}` and deploy for it to take effect")
    return 0


def cmd_gencrl(args: argparse.Namespace) -> int:
    role = args.ca
    ca = args.ca_cert or repo.ca_cert(role)
    ca_key_ciphertext = args.ca_key or repo.ca_key_ciphertext(role)
    missing = [p for p in (ca, ca_key_ciphertext) if not p.exists()]
    if missing:
        raise _missing_ca_error(role, missing)

    # The CRL is always signed with the key of the CA whose certificate is
    # named here, and built from that CA's own ledger: a client CRL can never
    # come out signed by the root key (and vice versa).
    ca_info = openssl.certinfo(ca.read_text())
    data = ledger_mod.load(repo.issued_certs_ledger(role))
    index = ledger_mod.index_txt(data, authority_key_id=ca_info.subject_key_id)

    crl_pem = root_mod.gencrl(
        ca=ca,
        ca_key_ciphertext=ca_key_ciphertext,
        identity=_resolve_identity(args.identity),
        index=index,
        # CRL numbers must only grow (RFC 5280 §5.2.3); the time does that without state
        crl_number=int(time.time()),
        days=args.expire,
    )

    crl_path = repo.crl(role)
    crl_path.parent.mkdir(parents=True, exist_ok=True)
    crl_path.write_text(crl_pem)
    print(f"wrote {crl_path} ({role} CA, {index.count(chr(10))} revoked, valid {args.expire}d)")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    any_entries = False
    for role in ca_mod.ALL:
        # The root's lines keep their old, unprefixed shape.
        label = "" if role == ca_mod.ROOT else f" ({role})"
        if repo.crl(role).exists():
            try:
                next_update = openssl.crl_next_update(repo.crl(role))
                days = certinfo_mod.days_until_expiry({"not_after": next_update})
                fix = f"`{_gencrl_command(role)}`"
                print(f"CRL{label}: next update due in {days}d" + (f"  -- RUN {fix}" if days < 30 else ""))
            except (subprocess.CalledProcessError, ValueError):
                print(f"CRL{label}: unreadable")
        certs = ledger_mod.load(repo.issued_certs_ledger(role)).get("certs", {})
        for name, gens in sorted(certs.items()):
            any_entries = True
            shown = name if role == ca_mod.ROOT else f"{role}/{name}"
            newest_index = len(gens) - 1
            # Newest first. By default, also show each older generation that
            # is still valid: that overlap is the point of a renewal, and it
            # is what makes a smooth roll-out possible.
            for index in range(newest_index, -1, -1):
                entry = gens[index]
                is_newest = index == newest_index
                days = certinfo_mod.days_until_expiry({"not_after": entry["not_after"]})
                if not args.all_generations and not is_newest and (entry["revoked"] or days < 0):
                    continue
                if entry["revoked"]:
                    state = f"REVOKED ({entry['reason']})"
                else:
                    state = f"expires in {days}d"
                    if days < 30:
                        state += "  -- RENEW"
                ous = entry.get("ous") or []
                ou_text = " OU=" + ",".join(ous) if ous else ""
                serial = ledger_mod.serial_to_hex(entry["serial"])
                marker = (
                    f"serial {serial}, stable issued/{name}.pem"
                    if is_newest
                    else f"serial {serial}, older generation"
                )
                print(f"{shown}: {entry['cn']} [{entry['profile']}]{ou_text} -- {state} ({marker})")
    if not any_entries:
        print("no certs in the ledger")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "init":
            return cmd_init(args)
        if args.command == "issue":
            return cmd_issue(args)
        if args.command == "enroll":
            return cmd_enroll(args)
        if args.command == "enroll-phone":
            return cmd_enroll_phone(args)
        if args.command == "revoke":
            return cmd_revoke(args)
        if args.command == "gencrl":
            return cmd_gencrl(args)
        if args.command == "status":
            return cmd_status(args)
    except (repo.RepoRootNotFoundError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        # capture_output=True: the actual reason is in .stderr, print it
        print(f"error: {' '.join(str(a) for a in exc.cmd)} failed:", file=sys.stderr)
        if exc.stderr:
            stderr_text = exc.stderr if isinstance(exc.stderr, str) else exc.stderr.decode(errors="replace")
            print(stderr_text.strip(), file=sys.stderr)
        return 1

    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
