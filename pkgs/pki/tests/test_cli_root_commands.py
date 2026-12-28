"""Tests for cli.py's commands with root.py/openssl.py mocked: what they
write where, and that `nix eval` only runs when the matching flag was
omitted.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pki import cli
from pki import openssl
from pki import repo
from pki import root as root_mod

PROFILES = {
    "root": {"days": 3650},
    "intermediate": {"days": 365},
    "profiles": {
        "server": {"days": 1095, "ext_key_usage": ["serverAuth"]},
        "client": {"days": 90, "key_usage": ["digitalSignature"], "ext_key_usage": ["clientAuth"]},
    },
}


@pytest.fixture(autouse=True)
def _fake_repo_root(monkeypatch, tmp_path):
    (tmp_path / "flake.nix").write_text("")
    repo.root.cache_clear()
    monkeypatch.chdir(tmp_path)
    repo.ca_config().parent.mkdir(parents=True, exist_ok=True)
    repo.ca_config().write_text(json.dumps(PROFILES))
    yield
    repo.root.cache_clear()


def _fake_init(captured=None):
    def fake(**kwargs):
        if captured is not None:
            captured.update(kwargs)
        return root_mod.InitResult(ca_key_ciphertext=b"CT", ca_cert_pem="CERT")

    return fake


def test_init_refuses_to_overwrite_existing_ca_cert(monkeypatch):
    def boom(**kwargs):
        raise AssertionError("cmd_init must bail out before ever touching root_mod.init")

    monkeypatch.setattr(root_mod, "init", boom)
    repo.ca_cert().write_text("EXISTING CERT")

    args = cli.build_parser().parse_args(["init"])
    assert cli.cmd_init(args) == 1
    assert repo.ca_cert().read_text() == "EXISTING CERT"  # untouched


def test_init_refuses_to_overwrite_existing_ca_key(monkeypatch):
    def boom(**kwargs):
        raise AssertionError("cmd_init must bail out before ever touching root_mod.init")

    monkeypatch.setattr(root_mod, "init", boom)
    repo.ca_key_ciphertext().parent.mkdir(parents=True, exist_ok=True)
    repo.ca_key_ciphertext().write_bytes(b"EXISTING CIPHERTEXT")

    args = cli.build_parser().parse_args(["init"])
    assert cli.cmd_init(args) == 1
    assert repo.ca_key_ciphertext().read_bytes() == b"EXISTING CIPHERTEXT"  # untouched


def test_init_force_overwrites_existing_ca(monkeypatch):
    monkeypatch.setattr(cli.nixeval, "master_identity", lambda **kw: (Path("id"), "age1..."))
    monkeypatch.setattr(
        root_mod, "init", lambda **kwargs: root_mod.InitResult(ca_key_ciphertext=b"NEW-CT", ca_cert_pem="NEW-CERT")
    )
    repo.ca_cert().write_text("OLD CERT")

    args = cli.build_parser().parse_args(["init", "--force"])
    assert cli.cmd_init(args) == 0
    assert repo.ca_cert().read_text() == "NEW-CERT"
    assert repo.ca_key_ciphertext().read_bytes() == b"NEW-CT"


def test_init_defaults_to_mldsa87_and_config_root_days(monkeypatch):
    monkeypatch.setattr(cli.nixeval, "master_identity", lambda **kw: (Path("id"), "age1..."))
    captured = {}
    monkeypatch.setattr(root_mod, "init", _fake_init(captured))

    assert cli.cmd_init(cli.build_parser().parse_args(["init"])) == 0
    assert captured["key_algo"] == "mldsa87"
    assert captured["days"] == 3650


def test_init_key_algo_and_expire_override(monkeypatch):
    monkeypatch.setattr(cli.nixeval, "master_identity", lambda **kw: (Path("id"), "age1..."))
    captured = {}
    monkeypatch.setattr(root_mod, "init", _fake_init(captured))

    args = cli.build_parser().parse_args(["init", "--key-algo", "p384", "--expire", "3y"])
    assert cli.cmd_init(args) == 0
    assert captured["key_algo"] == "p384"
    assert captured["days"] == 1095


def test_init_skips_nix_eval_when_recipient_given(monkeypatch):
    def boom(**kwargs):
        raise AssertionError("nixeval.master_identity() must not be called when --recipient is given")

    monkeypatch.setattr(cli.nixeval, "master_identity", boom)
    monkeypatch.setattr(root_mod, "init", _fake_init())

    args = cli.build_parser().parse_args(["init", "--recipient", "age1explicit..."])
    assert cli.cmd_init(args) == 0


def test_init_draws_recipient_via_nix_eval_when_omitted(monkeypatch):
    calls = []

    def fake_master_identity(**kwargs):
        calls.append(kwargs)
        return (Path("external/private/secrets/master.age"), "age1fromnixeval...")

    monkeypatch.setattr(cli.nixeval, "master_identity", fake_master_identity)
    captured = {}
    monkeypatch.setattr(root_mod, "init", _fake_init(captured))

    assert cli.cmd_init(cli.build_parser().parse_args(["init"])) == 0
    assert len(calls) == 1
    assert captured["recipients"] == ["age1fromnixeval..."]


FAKE_INFO = openssl.CertInfo(
    common_name="x.example",
    serial=0xFF,
    subject_key_id="11:22",
    authority_key_id="AA:BB",
    not_before="2026-01-01T00:00:00Z",
    not_after="2027-01-01T00:00:00Z",
)


@pytest.fixture
def issue_calls(monkeypatch):
    """Mocks root.issue/openssl.certinfo/nix eval domain; returns the list of
    root.issue kwargs."""
    calls = []
    monkeypatch.setattr(root_mod, "issue", lambda **kwargs: calls.append(kwargs) or ("KEY-PEM", "CERT-PEM"))
    monkeypatch.setattr(cli.openssl, "certinfo", lambda cert_pem: FAKE_INFO)
    monkeypatch.setattr(cli.nixeval, "domain", lambda **kw: "example.com")
    monkeypatch.setattr(cli.nixeval, "master_identity", lambda **kw: (Path("id"), "age1..."))
    # the CA that signs has to exist (cert + encrypted key); content is unused
    for path in (repo.ca_cert(), repo.ca_key_ciphertext()):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"CA-CERT[{path.name}]")
    return calls


def _issue(*extra: str) -> int:
    return cli.cmd_issue(cli.build_parser().parse_args(["issue", "x", "--cn", "x.example", *extra]))


def test_issue_skips_nix_eval_when_identity_given(monkeypatch, issue_calls):
    def boom(**kwargs):
        raise AssertionError("nixeval.master_identity() must not be called when --identity is given")

    monkeypatch.setattr(cli.nixeval, "master_identity", boom)
    assert _issue("--identity", "my-identity.txt") == 0
    assert issue_calls[0]["identity"] == Path("my-identity.txt")


def test_issue_draws_identity_via_nix_eval_when_omitted(issue_calls):
    assert _issue() == 0
    assert issue_calls[0]["identity"] == Path("id")


def test_issue_skips_nix_eval_for_domain_when_given(monkeypatch, issue_calls):
    def boom(**kwargs):
        raise AssertionError("nixeval.domain() must not be called when --domain is given")

    monkeypatch.setattr(cli.nixeval, "domain", boom)
    assert _issue("--domain", "other.example") == 0
    assert "https://pki.other.example/crl.pem" in issue_calls[0]["config"]


def test_issue_embeds_crldp_and_issuer_urls_but_no_ocsp(issue_calls):
    assert _issue() == 0
    config = issue_calls[0]["config"]
    assert "crlDistributionPoints = URI:https://pki.example.com/crl.pem" in config
    assert "caIssuers;URI:https://pki.example.com/root-ca.pem" in config
    assert "OCSP" not in config


def test_issue_uses_profile_days_and_expire_override(issue_calls):
    assert _issue() == 0
    assert _issue("--expire", "30d") == 0
    assert [c["days"] for c in issue_calls] == [1095, 30]


def test_issue_unknown_profile_raises(issue_calls):
    with pytest.raises(ValueError):
        _issue("--profile", "nonexistent")


def test_issue_defaults_to_p384_leaf_key(issue_calls):
    assert _issue() == 0
    assert issue_calls[0]["key_algo"] == "p384"


def test_issue_rsa4096_adds_key_encipherment(issue_calls):
    assert _issue("--key-algo", "rsa4096") == 0
    assert issue_calls[0]["key_algo"] == "rsa4096"
    assert "keyEncipherment" in issue_calls[0]["config"]


def test_issue_records_ledger_entry(issue_calls):
    assert _issue("--san", "a.example,b.example", "--san", "10.0.0.1") == 0

    entry = cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]["x"][-1]
    assert entry["cn"] == "x.example"
    assert entry["serial"] == "255"  # decimal, like the cfssl-era entries
    assert entry["authority_key_id"] == "AA:BB"
    assert entry["sans"] == ["x.example", "a.example", "b.example", "10.0.0.1"]
    assert entry["revoked"] is False
    assert "subjectAltName = DNS:x.example,DNS:a.example,DNS:b.example,IP:10.0.0.1" in issue_calls[0]["config"]


def _sequence_certinfo(monkeypatch, *serials: int) -> None:
    infos = iter(
        openssl.CertInfo(
            common_name="x.example", serial=serial, subject_key_id="11:22",
            authority_key_id="AA:BB", not_before="2026-01-01T00:00:00Z",
            not_after="2027-01-01T00:00:00Z",
        )
        for serial in serials
    )
    monkeypatch.setattr(cli.openssl, "certinfo", lambda cert_pem: next(infos))


def test_issuing_twice_under_one_name_appends_a_generation(issue_calls, monkeypatch, capsys):
    _sequence_certinfo(monkeypatch, 0xAAAA, 0xBBBB)

    assert _issue() == 0
    assert _issue() == 0

    gens = cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]["x"]
    assert [gen["serial"] for gen in gens] == ["43690", "48059"]
    assert gens[0]["superseded_by"] == "48059"
    assert gens[1]["superseded_by"] is None

    issued = repo.issued_cert("x").parent
    assert repo.issued_cert("x").read_text() == "CERT-PEM"  # stable path: newest
    assert (issued / "x" / "aaaa.pem").read_text() == "CERT-PEM"
    assert (issued / "x" / "bbbb.pem").read_text() == "CERT-PEM"
    assert not (issued / "x" / "aaaa-key.pem").exists()  # no old private keys

    out = capsys.readouterr().out
    assert "x: aaaa (valid until 2027-01-01) -> bbbb (valid until 2027-01-01)" in out
    assert "aaaa stays valid until 2027-01-01" in out
    assert "pki revoke x --serial aaaa" in out


def test_revoke_serial_hits_the_older_generation(issue_calls, monkeypatch):
    _sequence_certinfo(monkeypatch, 0xAAAA, 0xBBBB)
    assert _issue() == 0
    assert _issue() == 0

    args = cli.build_parser().parse_args(["revoke", "x", "--serial", "aaaa"])
    assert cli.cmd_revoke(args) == 0

    old, newest = cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]["x"]
    assert old["revoked"] is True
    assert newest["revoked"] is False


def test_revoke_all_revokes_every_generation(issue_calls, monkeypatch):
    _sequence_certinfo(monkeypatch, 0xAAAA, 0xBBBB)
    assert _issue() == 0
    assert _issue() == 0

    args = cli.build_parser().parse_args(["revoke", "x", "--all"])
    assert cli.cmd_revoke(args) == 0

    assert all(gen["revoked"] for gen in cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]["x"])


def test_status_shows_the_overlap_and_the_all_flag(issue_calls, monkeypatch, capsys):
    _sequence_certinfo(monkeypatch, 0xAAAA, 0xBBBB)
    assert _issue() == 0
    assert _issue() == 0

    assert cli.cmd_status(cli.build_parser().parse_args(["status"])) == 0
    out = capsys.readouterr().out
    assert out.count("x: x.example") == 2  # newest + the older one, still valid
    assert "serial bbbb, stable issued/x.pem" in out
    assert "serial aaaa, older generation" in out

    assert cli.cmd_revoke(cli.build_parser().parse_args(["revoke", "x", "--serial", "aaaa"])) == 0
    capsys.readouterr()  # discard the revoke message
    assert cli.cmd_status(cli.build_parser().parse_args(["status"])) == 0
    out = capsys.readouterr().out
    assert out.count("x: x.example") == 1  # a revoked older generation is hidden
    assert "serial aaaa" not in out

    assert cli.cmd_status(cli.build_parser().parse_args(["status", "--all"])) == 0
    out = capsys.readouterr().out
    assert out.count("x: x.example") == 2
    assert "REVOKED" in out
    assert "serial aaaa" in out


def test_issue_writes_cert_and_key_to_private_dir_only(issue_calls):
    assert _issue() == 0

    assert repo.issued_cert("x").read_text() == "CERT-PEM"
    key_path = repo.issued_cert("x").parent / "x-key.pem"
    assert key_path.read_text() == "KEY-PEM"
    assert key_path.stat().st_mode & 0o077 == 0
    assert not (repo.pki_dir() / "issued" / "x.pem").exists()
    assert not (repo.root() / "x-key.pem").exists()


def test_revoke_needs_no_ca_key_at_all(issue_calls):
    assert _issue() == 0
    revoke_args = cli.build_parser().parse_args(["revoke", "x", "--reason", "keycompromise"])
    assert cli.cmd_revoke(revoke_args) == 0

    entry = cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]["x"][-1]
    assert entry["revoked"] is True
    assert entry["reason"] == "keycompromise"


@pytest.fixture
def gencrl_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(root_mod, "gencrl", lambda **kwargs: calls.append(kwargs) or "-----BEGIN X509 CRL-----\n")
    # the CA cert's SKI is what the ledger entries' AKI is matched against
    monkeypatch.setattr(cli.openssl, "certinfo", lambda cert_pem: FAKE_INFO)
    repo.ca_cert().write_text("CA-CERT")
    repo.ca_key_ciphertext().parent.mkdir(parents=True, exist_ok=True)
    repo.ca_key_ciphertext().write_text("CA-KEY-CIPHERTEXT")
    return calls


def test_gencrl_skips_nix_eval_when_identity_given(monkeypatch, gencrl_calls):
    def boom(**kwargs):
        raise AssertionError("nixeval.master_identity() must not be called when --identity is given")

    monkeypatch.setattr(cli.nixeval, "master_identity", boom)
    args = cli.build_parser().parse_args(["gencrl", "--identity", "my-identity.txt"])
    assert cli.cmd_gencrl(args) == 0
    assert repo.crl().read_text().startswith("-----BEGIN X509 CRL-----")


def test_gencrl_draws_identity_via_nix_eval_when_omitted(monkeypatch, gencrl_calls):
    calls = []
    monkeypatch.setattr(cli.nixeval, "master_identity", lambda **kw: calls.append(kw) or (Path("id"), "age1"))
    assert cli.cmd_gencrl(cli.build_parser().parse_args(["gencrl"])) == 0
    assert len(calls) == 1


def test_gencrl_lists_revoked_certs_of_the_current_ca(monkeypatch, gencrl_calls):
    data = {"certs": {}}
    for name, aki in [("ours", "11:22"), ("old-root", "AA:BB")]:
        cli.ledger_mod.record_issued(
            data, name=name, cn=name, sans=[], profile="server", serial="16",
            authority_key_id=aki, not_before="2026-01-01T00:00:00Z", not_after="2027-01-01T00:00:00Z", pem="",
        )
        cli.ledger_mod.mark_revoked(data, name, reason="superseded")
    cli.ledger_mod.save(repo.issued_certs_ledger(), data)

    args = cli.build_parser().parse_args(["gencrl", "--identity", "id", "--expire", "90d"])
    assert cli.cmd_gencrl(args) == 0
    index = gencrl_calls[0]["index"]
    assert "/CN=ours" in index and "old-root" not in index
    assert gencrl_calls[0]["days"] == 90


def test_status_reports_from_the_ledger(issue_calls, capsys):
    assert _issue() == 0
    assert cli.cmd_status(cli.build_parser().parse_args(["status"])) == 0
    out = capsys.readouterr().out
    assert "x.example" in out
    assert "server" in out
