"""Command-line entry point for the `pki` tool.

Subcommands, all run by the same person (the admin), always off-host,
always offline -- there is no automated or self-service issuance path
anywhere in this tool:
  init     -- bootstrap the CA (once per root)
  issue    -- issue or renew a leaf cert directly under the CA
  revoke   -- mark a cert revoked in the ledger (no CA key)
  gencrl   -- sign a new CRL from the ledger
  status   -- list issued certs + days-to-expiry, and the CRL's next update

Revocation is CRL-only (no OCSP): `pki gencrl` signs a CRL offline, lux
serves it as a static file. Results get delivered to lux purely through the
normal Nix deploy path -- this tool never talks to lux over the network.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

from . import certinfo as certinfo_mod
from . import extensions
from . import ledger as ledger_mod
from . import nixeval
from . import openssl
from . import repo
from . import root as root_mod

_EXPIRY_UNITS_TO_DAYS = {"d": 1, "y": 365}

DEFAULT_ROOT_KEY_ALGO = "mldsa87"
# P-384: leaves are used by browsers/devices (FRITZ!Box) that may not take an
# ML-DSA key; the signature on the leaf is still the root's (ML-DSA).
DEFAULT_LEAF_KEY_ALGO = "p384"
DEFAULT_CRL_DAYS = 365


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


_IDENTITY_HELP = (
    "private key file (age or ssh format) to decrypt --ca-key with. Defaults to "
    "nixos/secrets.nix's master identity path (drawn live via `nix eval`) if omitted -- "
    "pass this explicitly if the CA key is encrypted to a different identity."
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pki")
    sub = parser.add_subparsers(dest="command", required=True)

    init_p = sub.add_parser("init", help="bootstrap the CA (offline, once)")
    init_p.add_argument("--cn", default="0xCCF4 CA")
    init_p.add_argument(
        "--key-algo", default=DEFAULT_ROOT_KEY_ALGO, choices=sorted(openssl.KEY_ALGOS),
        help=f"root key algorithm (default {DEFAULT_ROOT_KEY_ALGO}; p384 for clients that can't verify ML-DSA)",
    )
    init_p.add_argument(
        "--expire", type=parse_expiry, default=None, metavar="<N>d|<N>y",
        help="root validity, defaults to root.days in pki/ca-config.json",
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
        "--force",
        action="store_true",
        help="required if a CA already exists -- replacing it invalidates every cert issued under the old one",
    )

    issue_p = sub.add_parser("issue", help="issue/renew a leaf cert directly (offline)")
    issue_p.add_argument("name", help="a short local name for this cert, e.g. 'lux-matrix'")
    issue_p.add_argument("--cn", required=True)
    issue_p.add_argument(
        "--san", action="append", default=[], dest="sans", metavar="NAME[,NAME...]",
        help="a DNS name or IP this cert is also valid for -- repeatable (--san a --san b) and/or "
        "comma-separated (--san a,b) in a single flag; the CN itself is always included too",
    )
    issue_p.add_argument("--profile", default="server")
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
        help="domain the public pki.<domain> endpoints (CRL/root cert) are served on -- "
        "embedded into the cert's AIA/CRL Distribution Point extensions. Defaults to "
        "mine.info.domain (drawn live via `nix eval`) if omitted.",
    )

    revoke_p = sub.add_parser("revoke", help="mark a cert revoked in the ledger (no CA key needed)")
    revoke_p.add_argument("name")
    revoke_p.add_argument("--reason", default="unspecified", choices=sorted(ledger_mod.REVOCATION_REASONS))

    gencrl_p = sub.add_parser("gencrl", help="sign a new CRL from the ledger (offline)")
    _add_signing_args(gencrl_p)
    gencrl_p.add_argument(
        "--expire", type=parse_expiry, default=DEFAULT_CRL_DAYS, metavar="<N>d|<N>y",
        help=f"CRL validity (nextUpdate), default {DEFAULT_CRL_DAYS}d -- re-run before it runs out",
    )

    sub.add_parser("status", help="list issued certs + days-to-expiry from the ledger")

    return parser


def _add_signing_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--identity", type=Path, default=None, help=_IDENTITY_HELP)
    parser.add_argument("--ca", type=Path, default=None, help="defaults to the repo's own pki/root-ca.pem")
    parser.add_argument(
        "--ca-key", type=Path, default=None,
        help="the age-encrypted CA key -- defaults to external/private/secrets/pki/root-ca-key.age",
    )


def _resolve_identity(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    identity, _pubkey = nixeval.master_identity()
    return identity


def cmd_init(args: argparse.Namespace) -> int:
    """Writes the CA cert straight to pki/root-ca.pem and the
    age-encrypted key straight to external/private/secrets/pki/
    root-ca-key.age -- both real repo locations, resolved from wherever
    this checkout actually is (see repo.py).
    """
    ca_cert = repo.ca_cert()
    ca_key_ciphertext = repo.ca_key_ciphertext()
    existing = [p for p in (ca_cert, ca_key_ciphertext) if p.exists()]
    if existing and not args.force:
        existing_list = ", ".join(str(p) for p in existing)
        print(f"error: CA already exists ({existing_list}) -- pass --force to replace it", file=sys.stderr)
        return 1

    days = args.expire
    if days is None:
        days = extensions.root_days(extensions.load_profiles(args.config or repo.ca_config()))

    recipients = args.recipients
    if recipients is None:
        _identity, pubkey = nixeval.master_identity()
        recipients = [pubkey]

    result = root_mod.init(cn=args.cn, key_algo=args.key_algo, days=days, recipients=recipients)

    ca_key_ciphertext.parent.mkdir(parents=True, exist_ok=True)
    ca_key_ciphertext.write_bytes(result.ca_key_ciphertext)

    ca_cert.parent.mkdir(parents=True, exist_ok=True)
    ca_cert.write_text(result.ca_cert_pem)

    print(f"wrote {ca_key_ciphertext} (age-encrypted) and {ca_cert} ({args.key_algo}, {days}d)")
    return 0


def cmd_issue(args: argparse.Namespace) -> int:
    config = extensions.load_profiles(args.config or repo.ca_config())
    prof = extensions.profile(config, args.profile)
    days = args.expire if args.expire is not None else int(prof["days"])
    sans = extensions.leaf_sans(args.cn, parse_sans(args.sans))
    domain = args.domain if args.domain is not None else nixeval.domain()
    ext_config = extensions.leaf_config(prof=prof, sans=sans, domain=domain, key_algo=args.key_algo)

    key_pem, cert_pem = root_mod.issue(
        cn=args.cn,
        key_algo=args.key_algo,
        days=days,
        config=ext_config,
        ca=args.ca or repo.ca_cert(),
        ca_key_ciphertext=args.ca_key or repo.ca_key_ciphertext(),
        identity=_resolve_identity(args.identity),
    )

    info = openssl.certinfo(cert_pem)
    data = ledger_mod.load(repo.issued_certs_ledger())
    ledger_mod.record_issued(
        data,
        name=args.name,
        cn=info.common_name,
        sans=sans,
        profile=args.profile,
        serial=str(info.serial),
        authority_key_id=info.authority_key_id or "",
        not_before=info.not_before,
        not_after=info.not_after,
        pem=cert_pem,
    )
    ledger_mod.save(repo.issued_certs_ledger(), data)

    cert_path = repo.issued_cert(args.name)
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_text(cert_pem)

    # Beside the cert, in the same private directory -- not the repo
    # root, which is the public, git-tracked tree the plaintext key must
    # never end up committed to.
    key_path = cert_path.parent / f"{args.name}-key.pem"
    key_path.touch(mode=0o600)
    key_path.write_text(key_pem)

    print(f"wrote {cert_path} and {key_path}")
    print(f"{key_path} is plaintext -- install it on the device or import it via `agenix edit`, "
          "then delete it here. Never commit it.")
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    data = ledger_mod.load(repo.issued_certs_ledger())
    ledger_mod.mark_revoked(data, args.name, reason=args.reason)
    ledger_mod.save(repo.issued_certs_ledger(), data)
    print(f"marked {args.name!r} revoked ({args.reason}) in {repo.issued_certs_ledger()}")
    print("run `pki gencrl` and deploy for it to take effect")
    return 0


def cmd_gencrl(args: argparse.Namespace) -> int:
    ca = args.ca or repo.ca_cert()
    ca_info = openssl.certinfo(ca.read_text())
    data = ledger_mod.load(repo.issued_certs_ledger())
    index = ledger_mod.index_txt(data, authority_key_id=ca_info.subject_key_id)

    crl_pem = root_mod.gencrl(
        ca=ca,
        ca_key_ciphertext=args.ca_key or repo.ca_key_ciphertext(),
        identity=_resolve_identity(args.identity),
        index=index,
        # CRL numbers must only grow (RFC 5280 §5.2.3); the time does that without state
        crl_number=int(time.time()),
        days=args.expire,
    )

    crl_path = repo.crl()
    crl_path.parent.mkdir(parents=True, exist_ok=True)
    crl_path.write_text(crl_pem)
    print(f"wrote {crl_path} ({index.count(chr(10))} revoked, valid {args.expire}d)")
    return 0


def cmd_status() -> int:
    if repo.crl().exists():
        try:
            next_update = openssl.crl_next_update(repo.crl())
            days = certinfo_mod.days_until_expiry({"not_after": next_update})
            print(f"CRL: next update due in {days}d" + ("  -- RUN `pki gencrl`" if days < 30 else ""))
        except (subprocess.CalledProcessError, ValueError):
            print("CRL: unreadable")
    data = ledger_mod.load(repo.issued_certs_ledger())
    certs = data.get("certs", {})
    if not certs:
        print("no certs in the ledger")
        return 0
    for name, entry in sorted(certs.items()):
        days = certinfo_mod.days_until_expiry({"not_after": entry["not_after"]})
        state = f"REVOKED ({entry['reason']})" if entry["revoked"] else f"expires in {days}d"
        print(f"{name}: {entry['cn']} [{entry['profile']}] -- {state}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "init":
            return cmd_init(args)
        if args.command == "issue":
            return cmd_issue(args)
        if args.command == "revoke":
            return cmd_revoke(args)
        if args.command == "gencrl":
            return cmd_gencrl(args)
        if args.command == "status":
            return cmd_status()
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
