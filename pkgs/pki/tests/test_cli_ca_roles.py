"""Tests for the multi-CA side of cli.py: `pki init --ca client`
(an intermediate under the root), client leaves, per-issuer ledgers, per-issuer
CRLs, `--ou`, and the chain file. root.py/openssl.py/`nix eval` are mocked, so
these run with no age, no nix and no key material.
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
        "server": {"days": 1095, "key_usage": ["digitalSignature"], "ext_key_usage": ["serverAuth"]},
        "client": {"days": 90, "key_usage": ["digitalSignature"], "ext_key_usage": ["clientAuth"]},
    },
}

FAKE_INFO = openssl.CertInfo(
    common_name="alice",
    serial=0x2A,
    subject_key_id="11:22",
    authority_key_id="AA:BB",
    not_before="2026-01-01T00:00:00Z",
    not_after="2027-01-01T00:00:00Z",
)


@pytest.fixture(autouse=True)
def _fake_repo_root(monkeypatch, tmp_path):
    (tmp_path / "flake.nix").write_text("")
    repo.root.cache_clear()
    monkeypatch.chdir(tmp_path)
    repo.ca_config().parent.mkdir(parents=True, exist_ok=True)
    repo.ca_config().write_text(json.dumps(PROFILES))
    monkeypatch.setattr(cli.nixeval, "master_identity", lambda **kw: (Path("id"), "age1fromnixeval..."))
    monkeypatch.setattr(cli.nixeval, "domain", lambda **kw: "example.com")
    yield
    repo.root.cache_clear()


def _write_root_ca() -> None:
    repo.ca_cert().write_text("ROOT-CERT")
    repo.ca_key_ciphertext().parent.mkdir(parents=True, exist_ok=True)
    repo.ca_key_ciphertext().write_text("ROOT-KEY-CIPHERTEXT")


def _write_client_ca() -> None:
    repo.ca_cert("client").write_text("CLIENT-CA-CERT")
    repo.ca_key_ciphertext("client").parent.mkdir(parents=True, exist_ok=True)
    repo.ca_key_ciphertext("client").write_text("CLIENT-KEY-CIPHERTEXT")


def _fake_init_intermediate(captured: dict | None = None):
    def fake(**kwargs):
        if captured is not None:
            captured.update(kwargs)
        return root_mod.InitResult(ca_key_ciphertext=b"CLIENT-CT", ca_cert_pem="CLIENT-CERT")

    return fake


@pytest.fixture
def issue_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(root_mod, "issue", lambda **kwargs: calls.append(kwargs) or ("KEY-PEM", "CERT-PEM"))
    monkeypatch.setattr(cli.openssl, "certinfo", lambda cert_pem: FAKE_INFO)
    return calls


@pytest.fixture
def gencrl_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(root_mod, "gencrl", lambda **kwargs: calls.append(kwargs) or "-----BEGIN X509 CRL-----\n")
    monkeypatch.setattr(cli.openssl, "certinfo", lambda cert_pem: FAKE_INFO)
    return calls


def _revoked_entry(data: dict, name: str, *, aki: str) -> None:
    cli.ledger_mod.record_issued(
        data, name=name, cn=name, sans=[], profile="client", serial="42",
        authority_key_id=aki, not_before="2026-01-01T00:00:00Z", not_after="2027-01-01T00:00:00Z", pem="",
    )
    cli.ledger_mod.mark_revoked(data, name, reason="superseded")


# --- pki init --ca client -------------------------------------------------


def test_init_client_writes_the_intermediate_beside_the_root(monkeypatch):
    _write_root_ca()
    captured = {}
    monkeypatch.setattr(root_mod, "init_intermediate", _fake_init_intermediate(captured))

    args = cli.build_parser().parse_args(["init", "--ca", "client", "--parent", "root"])
    assert cli.cmd_init(args) == 0

    assert repo.ca_cert("client").read_text() == "CLIENT-CERT"
    assert repo.ca_key_ciphertext("client").read_bytes() == b"CLIENT-CT"
    # the root's own material is not touched
    assert repo.ca_cert().read_text() == "ROOT-CERT"
    assert repo.ca_key_ciphertext().read_text() == "ROOT-KEY-CIPHERTEXT"


def test_init_client_defaults_are_classical_and_one_year(monkeypatch):
    _write_root_ca()
    captured = {}
    monkeypatch.setattr(root_mod, "init_intermediate", _fake_init_intermediate(captured))

    assert cli.cmd_init(cli.build_parser().parse_args(["init", "--ca", "client"])) == 0

    # an ML-DSA intermediate would defeat the whole point of having one
    assert captured["key_algo"] == "rsa4096"
    assert captured["days"] == 365
    assert captured["cn"] == "0xCCF4 Client CA"
    assert captured["recipients"] == ["age1fromnixeval..."]
    assert captured["parent_cert"] == repo.ca_cert()
    assert captured["parent_key_ciphertext"] == repo.ca_key_ciphertext()
    assert captured["identity"] == Path("id")


def test_init_client_extends_as_required(monkeypatch):
    _write_root_ca()
    captured = {}
    monkeypatch.setattr(root_mod, "init_intermediate", _fake_init_intermediate(captured))

    assert cli.cmd_init(cli.build_parser().parse_args(["init", "--ca", "client"])) == 0

    config = captured["config"]
    assert "basicConstraints = critical,CA:true,pathlen:0" in config
    assert "keyUsage = critical,keyCertSign,cRLSign" in config
    assert "extendedKeyUsage = clientAuth" in config
    assert "subjectKeyIdentifier = hash" in config
    assert "authorityKeyIdentifier = keyid:always" in config
    assert "caIssuers;URI:https://pki.example.com/root-ca.pem" in config


def test_init_client_needs_the_root_first(monkeypatch):
    def boom(**kwargs):
        raise AssertionError("must not sign an intermediate without a root key")

    monkeypatch.setattr(root_mod, "init_intermediate", boom)
    assert cli.main(["init", "--ca", "client"]) == 1
    assert not repo.ca_cert("client").exists()
    assert not repo.ca_key_ciphertext("client").exists()


def test_init_client_needs_the_root_key_too(monkeypatch):
    repo.ca_cert().write_text("ROOT-CERT")  # cert but no encrypted key
    assert cli.main(["init", "--ca", "client"]) == 1
    assert not repo.ca_cert("client").exists()


def test_init_client_reports_the_missing_root_on_stderr(capsys):
    assert cli.main(["init", "--ca", "client"]) == 1
    err = capsys.readouterr().err
    assert "root CA is incomplete" in err
    assert "pki init" in err


def test_init_root_rejects_a_parent():
    with pytest.raises(ValueError):
        cli.cmd_init(cli.build_parser().parse_args(["init", "--parent", "root"]))


def test_init_client_refuses_to_overwrite(monkeypatch):
    def boom(**kwargs):
        raise AssertionError("must bail out before signing")

    monkeypatch.setattr(root_mod, "init_intermediate", boom)
    _write_client_ca()

    assert cli.cmd_init(cli.build_parser().parse_args(["init", "--ca", "client"])) == 1
    assert repo.ca_cert("client").read_text() == "CLIENT-CA-CERT"


def test_init_client_force_overwrites(monkeypatch):
    _write_root_ca()
    _write_client_ca()
    monkeypatch.setattr(root_mod, "init_intermediate", _fake_init_intermediate())

    assert cli.cmd_init(cli.build_parser().parse_args(["init", "--ca", "client", "--force"])) == 0
    assert repo.ca_cert("client").read_text() == "CLIENT-CERT"
    assert repo.ca_key_ciphertext("client").read_bytes() == b"CLIENT-CT"


def test_init_client_skips_nix_eval_for_domain_and_recipient_when_given(monkeypatch):
    _write_root_ca()

    def boom(**kwargs):
        raise AssertionError("nix eval must not run when --domain and --recipient are given")

    monkeypatch.setattr(cli.nixeval, "master_identity", boom)
    monkeypatch.setattr(cli.nixeval, "domain", boom)
    captured = {}
    monkeypatch.setattr(root_mod, "init_intermediate", _fake_init_intermediate(captured))

    args = cli.build_parser().parse_args(
        ["init", "--ca", "client", "--domain", "other.example", "--recipient", "age1explicit...",
         "--identity", "my-identity.txt"]
    )
    assert cli.cmd_init(args) == 0
    assert captured["recipients"] == ["age1explicit..."]
    assert captured["identity"] == Path("my-identity.txt")
    assert "pki.other.example/root-ca.pem" in captured["config"]


def test_init_client_warns_about_an_mldsa_key(monkeypatch, capsys):
    _write_root_ca()
    captured = {}
    monkeypatch.setattr(root_mod, "init_intermediate", _fake_init_intermediate(captured))

    args = cli.build_parser().parse_args(["init", "--ca", "client", "--key-algo", "mldsa87"])
    assert cli.cmd_init(args) == 0
    assert captured["key_algo"] == "mldsa87"  # allowed, but never silently
    assert "signature_algorithms_cert" in capsys.readouterr().err


def test_init_root_does_not_warn_or_need_a_domain(monkeypatch, capsys):
    monkeypatch.setattr(root_mod, "init", lambda **kw: root_mod.InitResult(b"CT", "CERT"))

    def boom(**kwargs):
        raise AssertionError("the root's extensions embed no URL")

    monkeypatch.setattr(cli.nixeval, "domain", boom)
    assert cli.cmd_init(cli.build_parser().parse_args(["init"])) == 0
    assert capsys.readouterr().err == ""


# --- pki issue --ca client ------------------------------------------------


def _issue(*argv: str) -> int:
    return cli.cmd_issue(cli.build_parser().parse_args(["issue", "alice", "--cn", "alice", *argv]))


def test_issue_client_signs_with_the_intermediate(issue_calls):
    _write_root_ca()
    _write_client_ca()

    assert _issue("--ca", "client") == 0

    call = issue_calls[0]
    assert call["ca"] == repo.ca_cert("client")
    assert call["ca_key_ciphertext"] == repo.ca_key_ciphertext("client")
    assert call["days"] == 90  # the client profile, by default
    assert "crlDistributionPoints = URI:https://pki.example.com/client-crl.pem" in call["config"]
    assert "caIssuers;URI:https://pki.example.com/client-ca.pem" in call["config"]
    assert "extendedKeyUsage = clientAuth" in call["config"]


def test_issue_client_keeps_the_root_ledger_untouched(issue_calls):
    _write_root_ca()
    _write_client_ca()

    assert _issue("--ca", "client") == 0

    client_certs = cli.ledger_mod.load(repo.issued_certs_ledger("client"))["certs"]
    assert client_certs["alice"][-1]["cn"] == "alice"
    assert client_certs["alice"][-1]["serial"] == "42"
    assert cli.ledger_mod.load(repo.issued_certs_ledger()).get("certs", {}) == {}


def test_issue_client_writes_the_chain_a_client_presents(issue_calls):
    _write_root_ca()
    _write_client_ca()

    assert _issue("--ca", "client") == 0

    chain = repo.issued_chain("alice", "client")
    assert chain.read_text() == "CERT-PEM\nCLIENT-CA-CERT"
    assert chain.parent == repo.issued_cert("alice", "client").parent
    assert repo.issued_cert("alice", "client").read_text() == "CERT-PEM"
    # never in the public pki/ tree
    assert not (repo.pki_dir() / "issued").exists()


def test_issue_root_also_writes_a_chain_of_leaf_and_root(issue_calls):
    _write_root_ca()

    assert _issue() == 0

    assert repo.issued_chain("alice").read_text() == "CERT-PEM\nROOT-CERT"


def test_issue_client_defaults_to_the_client_profile_but_server_stays_the_root_default(issue_calls):
    _write_root_ca()
    _write_client_ca()

    assert _issue("--ca", "client") == 0
    assert _issue("--profile", "server") == 0  # explicit still wins
    assert [call["days"] for call in issue_calls] == [90, 1095]


def test_issue_client_without_the_intermediate_fails(issue_calls):
    _write_root_ca()
    with pytest.raises(ValueError) as exc:
        _issue("--ca", "client")
    assert "pki init --ca client" in str(exc.value)
    assert issue_calls == []


def test_issue_records_ous(issue_calls):
    _write_root_ca()

    assert _issue("--ou", "admins", "--ou", "vpn Team") == 0

    entry = cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]["alice"][-1]
    assert entry["ous"] == ["admins", "vpn Team"]
    assert issue_calls[0]["ous"] == ("admins", "vpn Team")


def test_issue_rejects_an_ou_with_dn_syntax(issue_calls):
    _write_root_ca()
    with pytest.raises(ValueError):
        _issue("--ou", "a,b")


# --- pki gencrl --ca client ----------------------------------------------


def test_gencrl_client_uses_its_own_ca_and_ledger(gencrl_calls):
    _write_client_ca()
    data = {"certs": {}}
    _revoked_entry(data, "alice", aki="11:22")
    cli.ledger_mod.save(repo.issued_certs_ledger("client"), data)

    args = cli.build_parser().parse_args(["gencrl", "--ca", "client", "--identity", "id"])
    assert cli.cmd_gencrl(args) == 0

    call = gencrl_calls[0]
    assert call["ca"] == repo.ca_cert("client")
    assert call["ca_key_ciphertext"] == repo.ca_key_ciphertext("client")
    assert "/CN=alice" in call["index"]
    assert repo.crl("client").read_text().startswith("-----BEGIN X509 CRL-----")
    # the root's CRL file is not created or overwritten by this
    assert not repo.crl().exists()


def test_gencrl_client_never_falls_back_to_the_root(gencrl_calls):
    _write_root_ca()  # only the root exists
    with pytest.raises(ValueError):
        cli.cmd_gencrl(cli.build_parser().parse_args(["gencrl", "--ca", "client"]))
    assert gencrl_calls == []
    assert not repo.crl("client").exists()


def test_gencrl_client_ignores_root_issued_revocations(gencrl_calls):
    _write_client_ca()
    # a revoked cert that the *root* signed must not land in the client's CRL
    root_data = {"certs": {}}
    _revoked_entry(root_data, "server", aki="11:22")
    cli.ledger_mod.save(repo.issued_certs_ledger(), root_data)
    cli.ledger_mod.save(repo.issued_certs_ledger("client"), {"certs": {}})

    args = cli.build_parser().parse_args(["gencrl", "--ca", "client", "--identity", "id"])
    assert cli.cmd_gencrl(args) == 0
    assert gencrl_calls[0]["index"] == ""


# --- pki revoke / status --------------------------------------------------


def test_revoke_points_at_the_ledger_that_holds_the_cert():
    data = {"certs": {}}
    _revoked_entry(data, "alice", aki="11:22")
    cli.ledger_mod.save(repo.issued_certs_ledger("client"), data)

    with pytest.raises(ValueError) as exc:
        cli.cmd_revoke(cli.build_parser().parse_args(["revoke", "alice"]))
    assert "--ca client" in str(exc.value)


def test_revoke_client_marks_the_client_ledger():
    _write_client_ca()
    data = {"certs": {}}
    cli.ledger_mod.record_issued(
        data, name="alice", cn="alice", sans=[], profile="client", serial="42",
        authority_key_id="AA:BB", not_before="2026-01-01T00:00:00Z",
        not_after="2027-01-01T00:00:00Z", pem="",
    )
    cli.ledger_mod.save(repo.issued_certs_ledger("client"), data)

    assert cli.cmd_revoke(cli.build_parser().parse_args(["revoke", "alice", "--ca", "client"])) == 0
    entry = cli.ledger_mod.load(repo.issued_certs_ledger("client"))["certs"]["alice"][-1]
    assert entry["revoked"] is True


def test_status_shows_ous_and_which_ca_issued_what(issue_calls, capsys):
    _write_root_ca()
    _write_client_ca()
    assert _issue("--ou", "admins") == 0
    assert _issue("--ca", "client") == 0

    assert cli.cmd_status(cli.build_parser().parse_args(["status"])) == 0
    out = capsys.readouterr().out
    assert "alice: alice [server] OU=admins" in out
    assert "client/alice: alice [client]" in out
