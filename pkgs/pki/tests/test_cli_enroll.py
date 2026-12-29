"""Tests for `pki enroll` (one user's client certificate on a workstation,
straight into the host's agenix secrets) and `pki enroll-phone` (a phone's, handed over once on
the LAN). root.py, openssl, age, `nix eval`, `ip` and the HTTP server are
mocked, so these run with no key material, no network and no age."""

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
    common_name="ignis",
    serial=0x2A,
    subject_key_id="11:22",
    authority_key_id="AA:BB",
    not_before="2026-01-01T00:00:00Z",
    not_after="2027-01-01T00:00:00Z",
)


@pytest.fixture(autouse=True)
def _fake_repo(monkeypatch, tmp_path):
    (tmp_path / "flake.nix").write_text("")
    repo.root.cache_clear()
    monkeypatch.chdir(tmp_path)
    repo.ca_config().parent.mkdir(parents=True, exist_ok=True)
    repo.ca_config().write_text(json.dumps(PROFILES))
    repo.ca_cert("client").write_text("CLIENT-CA-CERT\n")
    repo.ca_key_ciphertext("client").parent.mkdir(parents=True, exist_ok=True)
    repo.ca_key_ciphertext("client").write_text("CLIENT-KEY-CIPHERTEXT")
    repo.host_secrets("ignis").mkdir(parents=True)
    monkeypatch.setattr(cli.nixeval, "master_identity", lambda **kw: (Path("id"), "age1master..."))
    monkeypatch.setattr(cli.nixeval, "domain", lambda **kw: "example.com")
    yield
    repo.root.cache_clear()


@pytest.fixture
def fakes(monkeypatch):
    """Records every issue/pkcs12/encrypt call; "encryption" tags the
    plaintext with its recipients so the written files can be checked."""
    calls: dict[str, list] = {"issue": [], "pkcs12": [], "encrypt": []}
    monkeypatch.setattr(
        root_mod, "issue", lambda **kw: calls["issue"].append(kw) or ("KEY-PEM\n", "CERT-PEM\n")
    )
    monkeypatch.setattr(cli.openssl, "certinfo", lambda cert_pem: FAKE_INFO)
    monkeypatch.setattr(cli.openssl, "pkcs12", lambda **kw: calls["pkcs12"].append(kw) or b"\x30\x82P12")

    def encrypt(*, recipients, plaintext):
        calls["encrypt"].append({"recipients": recipients, "plaintext": plaintext})
        body = plaintext if isinstance(plaintext, bytes) else plaintext.encode()
        return b"AGE[" + ",".join(recipients).encode() + b"]" + body

    monkeypatch.setattr(cli.age_mod, "encrypt", encrypt)
    return calls


def _enroll(*argv: str, user: str = "mx") -> int:
    return cli.main(["enroll", "ignis", user, *argv])


def _client_ledger() -> dict:
    return cli.ledger_mod.load(repo.issued_certs_ledger("client")).get("certs", {})


# --- pki enroll -----------------------------------------------------------


def test_enroll_writes_the_three_mine_tls_secrets_of_the_user(fakes):
    assert _enroll() == 0

    secret_dir = repo.root() / "external/private/secrets/host/ignis/mine-tls"
    assert repo.host_secret("ignis", "client-mx-key") == secret_dir / "client-mx-key.age"
    assert (secret_dir / "client-mx-chain.age").read_bytes() == b"AGE[age1master...]CERT-PEM\nCLIENT-CA-CERT\n"
    assert (secret_dir / "client-mx-key.age").read_bytes() == b"AGE[age1master...]KEY-PEM\n"
    assert (secret_dir / "client-mx-p12.age").read_bytes() == b"AGE[age1master...]\x30\x82P12"
    assert sorted(p.name for p in secret_dir.iterdir()) == [
        "client-mx-chain.age", "client-mx-key.age", "client-mx-p12.age"
    ]


def test_enroll_idents_match_nixos_tls_nix():
    # nixos/tls.nix: chainFile = "client-${user}-chain"; keyFile = ...; p12File = ...
    assert [cli.enroll_ident("alice", part) for part in cli.ENROLL_PARTS] == [
        "client-alice-chain", "client-alice-key", "client-alice-p12"
    ]
    assert cli.ENROLL_MODULE == "mine.tls"


def test_enroll_never_writes_the_plaintext_key(fakes, tmp_path):
    assert _enroll() == 0
    key_secret = repo.host_secret("ignis", "client-mx-key")
    for path in tmp_path.rglob("*"):
        if path.is_file() and path != key_secret:
            assert b"KEY-PEM" not in path.read_bytes(), path
    assert not (repo.issued_cert("ignis-mx", "client").parent / "ignis-mx-key.pem").exists()


def test_enroll_issues_a_one_year_client_leaf_named_after_host_and_user(fakes):
    assert _enroll("--ou", "admins") == 0

    call = fakes["issue"][0]
    assert call["cn"] == "mx@ignis"
    assert call["ous"] == ("admins",)
    assert call["days"] == 365
    assert call["key_algo"] == "p384"
    assert call["ca"] == repo.ca_cert("client")
    assert call["ca_key_ciphertext"] == repo.ca_key_ciphertext("client")
    assert call["identity"] == Path("id")
    assert "extendedKeyUsage = clientAuth" in call["config"]
    assert "pki.example.com/client-crl.pem" in call["config"]
    # `mx@ignis` is no DNS name, so the leaf carries no SAN
    assert "subjectAltName" not in call["config"]

    certs = _client_ledger()
    assert list(certs) == ["ignis-mx"]
    entry = certs["ignis-mx"][-1]
    assert entry["profile"] == "client"
    assert entry["ous"] == ["admins"]
    assert repo.issued_chain("ignis-mx", "client").read_text() == "CERT-PEM\nCLIENT-CA-CERT\n"
    # the root's ledger is untouched
    assert cli.ledger_mod.load(repo.issued_certs_ledger()).get("certs", {}) == {}


def test_enroll_p12_has_an_empty_password_for_pk12util(fakes):
    assert _enroll("--cn", "ignis workstation", "--expire", "90d") == 0

    p12 = fakes["pkcs12"][0]
    assert p12["password"] == ""
    assert p12["key_pem"] == "KEY-PEM\n"
    assert p12["chain_pem"] == "CERT-PEM\nCLIENT-CA-CERT\n"
    assert p12["friendly_name"] == "ignis workstation"
    assert fakes["issue"][0]["cn"] == "ignis workstation"
    assert fakes["issue"][0]["days"] == 90


def test_enroll_default_p12_friendly_name_is_the_cn(fakes):
    assert _enroll() == 0
    assert fakes["pkcs12"][0]["friendly_name"] == "mx@ignis"


def test_enroll_explicit_recipients_skip_nix_eval(fakes, monkeypatch):
    def boom(**kwargs):
        raise AssertionError("nix eval must not run")

    monkeypatch.setattr(cli.nixeval, "master_identity", boom)
    monkeypatch.setattr(cli.nixeval, "domain", boom)
    assert _enroll("--recipient", "age1a", "--recipient", "age1b", "--identity", "k", "--domain", "d.example") == 0
    assert all(call["recipients"] == ["age1a", "age1b"] for call in fakes["encrypt"])
    assert len(fakes["encrypt"]) == 3


def test_enroll_prints_the_next_steps(fakes, capsys):
    assert _enroll() == 0
    out = capsys.readouterr().out
    assert "(ignis-mx, CN mx@ignis, serial 2a" in out
    assert "nix run .#agenix-rekey-sub -- rekey -a" in out
    assert "git -C external/private add secrets/host/ignis/mine-tls secrets/pki/client secrets/rekeyed" in out
    assert "deploy ignis" in out
    assert "on ignis, as mx: systemctl --user status nssdb.service" in out
    assert "note:" not in out


def test_enroll_renewal_prints_the_old_and_new_serial(fakes, capsys):
    assert _enroll() == 0
    assert _enroll() == 0
    out = capsys.readouterr().out
    assert "ignis-mx: 2a (valid until 2027-01-01) -> 2a" in out
    assert "pki revoke ignis-mx --serial 2a --ca client" in out
    assert len(_client_ledger()["ignis-mx"]) == 2


def test_enroll_two_users_on_one_host_do_not_collide(fakes, capsys):
    assert _enroll(user="mx") == 0
    assert _enroll(user="alice") == 0
    out = capsys.readouterr().out
    # alice's leaf is a new name, not a renewal of mx's
    assert "->" not in out
    assert "pki revoke" not in out

    certs = _client_ledger()
    assert sorted(certs) == ["ignis-alice", "ignis-mx"]
    assert len(certs["ignis-mx"]) == 1 and len(certs["ignis-alice"]) == 1
    assert [call["cn"] for call in fakes["issue"]] == ["mx@ignis", "alice@ignis"]

    secret_dir = repo.host_secrets("ignis") / "mine-tls"
    assert sorted(p.name for p in secret_dir.iterdir()) == [
        "client-alice-chain.age", "client-alice-key.age", "client-alice-p12.age",
        "client-mx-chain.age", "client-mx-key.age", "client-mx-p12.age",
    ]
    assert repo.issued_chain("ignis-mx", "client").exists()
    assert repo.issued_chain("ignis-alice", "client").exists()


@pytest.mark.parametrize("bad", ["", "Mx", "1mx", "-mx", "m/x", "../mx", "mx.old", "m x", "a" * 33])
def test_enroll_rejects_an_invalid_user_before_issuing(fakes, capsys, bad):
    with pytest.raises(SystemExit) as exc:
        cli.main(["enroll", "ignis", "--", bad])  # `--`: so "-mx" reaches the check
    assert exc.value.code == 2
    assert "invalid user" in capsys.readouterr().err
    assert fakes["issue"] == []
    assert not (repo.host_secrets("ignis") / "mine-tls").exists()


@pytest.mark.parametrize("good", ["mx", "_svc", "a-b_c9", "a" * 32])
def test_parse_user_accepts_linux_user_names(good):
    assert cli.parse_user(good) == good


def test_enroll_requires_the_user(fakes, capsys):
    with pytest.raises(SystemExit):
        cli.main(["enroll", "ignis"])
    assert "user" in capsys.readouterr().err
    assert fakes["issue"] == []


def test_enroll_points_at_the_legacy_per_host_entry(fakes, capsys):
    # what `pki enroll ignis` recorded before it took a user
    ledger_path = repo.issued_certs_ledger("client")
    data = cli.ledger_mod.load(ledger_path)
    cli.ledger_mod.record_issued(
        data, name="ignis", cn="ignis", sans=["ignis"], ous=[], profile="client", serial="255",
        authority_key_id="AA:BB", not_before="2026-01-01T00:00:00Z",
        not_after="2028-12-27T00:00:00Z", pem="OLD-PEM\n",
    )
    cli.ledger_mod.save(ledger_path, data)

    assert _enroll() == 0
    out = capsys.readouterr().out
    # a new name, not a renewal of the old entry, which stays as it was
    assert "ignis-mx: " not in out
    assert "pki revoke ignis --serial ff --ca client" in out
    certs = _client_ledger()
    assert len(certs["ignis"]) == 1 and not certs["ignis"][0].get("revoked")
    assert len(certs["ignis-mx"]) == 1

    # once revoked, the note is gone, and `pki revoke`/`status` still take the old name
    assert cli.main(["revoke", "ignis", "--serial", "ff", "--ca", "client"]) == 0
    assert _client_ledger()["ignis"][0]["revoked"] is True
    capsys.readouterr()
    assert _enroll() == 0
    assert "note:" not in capsys.readouterr().out
    assert cli.main(["status", "--all"]) == 0
    status = capsys.readouterr().out
    assert "ignis" in status and "ignis-mx" in status


def test_enroll_unknown_host_fails_before_issuing(fakes, capsys):
    assert cli.main(["enroll", "ingis", "mx"]) == 1
    assert "ingis" in capsys.readouterr().err
    assert fakes["issue"] == []


def test_enroll_keeps_the_old_secrets_when_age_fails(fakes, monkeypatch):
    secret = repo.host_secret("ignis", "client-mx-chain")
    secret.parent.mkdir(parents=True)
    secret.write_bytes(b"OLD")
    seen = []

    def failing(*, recipients, plaintext):
        seen.append(plaintext)
        if len(seen) == 3:
            raise ValueError("age broke")
        return b"NEW"

    monkeypatch.setattr(cli.age_mod, "encrypt", failing)
    assert _enroll() == 1
    assert secret.read_bytes() == b"OLD"
    assert not repo.host_secret("ignis", "client-mx-key").exists()


def test_host_secret_rejects_path_tricks():
    for bad in ("", "../lux", "a/b", ".hidden"):
        with pytest.raises(ValueError):
            repo.host_secrets(bad)


# --- pki enroll-phone -----------------------------------------------------


class FakeServer:
    instances: list["FakeServer"] = []

    def __init__(self, *, address, port, path, filename, downloaded=True):
        self.address, self.requested_port, self.path, self.filename = address, port, path, filename
        self.port = port or 40000
        self.served = None
        self.closed = False
        self.downloaded = downloaded
        self.downloaded_by = None
        FakeServer.instances.append(self)

    def serve(self, payload, *, timeout):
        self.served = (payload, timeout)
        if self.downloaded:
            self.downloaded_by = "192.168.178.50"
        return self.downloaded

    def close(self):
        self.closed = True


@pytest.fixture
def phone(monkeypatch, fakes):
    FakeServer.instances = []
    monkeypatch.setattr(cli.handoff_mod, "OneShotServer", FakeServer)
    monkeypatch.setattr(
        cli.handoff_mod,
        "read_ip_addrs",
        lambda: [{"ifname": "wlp3s0", "addr_info": [{"family": "inet", "local": "192.168.178.23", "scope": "global"}]}],
    )
    monkeypatch.setattr(cli.handoff_mod, "phone_password", lambda: "abcd-efgh-jkmn-pqrs")
    monkeypatch.setattr(cli.handoff_mod, "url_token", lambda: "TOKEN")
    monkeypatch.setattr(cli.handoff_mod, "qr_ansi", lambda text: f"<QR {text}>\n")
    return fakes


def test_enroll_phone_serves_a_password_protected_p12_once(phone, capsys, tmp_path):
    before = {p for p in tmp_path.rglob("*")}
    assert cli.main(["enroll-phone", "pixel"]) == 0

    server = FakeServer.instances[0]
    assert server.address == "192.168.178.23"
    assert server.requested_port == 47321
    assert server.path == "/TOKEN/pixel.p12"
    assert server.filename == "pixel.p12"
    assert server.served == (b"\x30\x82P12", 600)

    p12 = phone["pkcs12"][0]
    assert p12["password"] == "abcd-efgh-jkmn-pqrs"
    assert p12["legacy"] is False
    assert p12["friendly_name"] == "pixel"
    assert phone["issue"][0]["days"] == 365
    assert phone["encrypt"] == []  # nothing goes to age, nothing to the host secrets

    out = capsys.readouterr().out
    assert "<QR http://192.168.178.23:47321/TOKEN/pixel.p12>" in out
    assert "abcd-efgh-jkmn-pqrs" in out
    assert "VPN & app user certificate" in out
    assert "pick the certificate in the app" in out
    assert "sudo nft add rule" in out and "tcp dport 47321 accept" in out

    # the only new files are the public ones under the client CA
    new = {p for p in tmp_path.rglob("*") if p.is_file()} - before
    assert all("KEY-PEM" not in p.read_text(errors="replace") for p in new)
    assert not any(p.name.endswith(".p12") or p.name.endswith("-key.pem") for p in new)


def test_enroll_phone_options_reach_the_server_and_the_bundle(phone):
    argv = ["enroll-phone", "pixel", "--cn", "Pixel 9", "--ou", "family", "--legacy",
            "--address", "10.0.0.7", "--port", "8443", "--timeout", "30", "--expire", "2y"]
    assert cli.main(argv) == 0
    server = FakeServer.instances[0]
    assert (server.address, server.requested_port) == ("10.0.0.7", 8443)
    assert server.served[1] == 30
    assert phone["pkcs12"][0]["legacy"] is True
    assert phone["issue"][0]["cn"] == "Pixel 9"
    assert phone["issue"][0]["ous"] == ("family",)
    assert phone["issue"][0]["days"] == 730


def test_enroll_phone_with_explicit_address_does_not_run_ip(phone, monkeypatch):
    monkeypatch.setattr(cli.handoff_mod, "read_ip_addrs", lambda: pytest.fail("must not run `ip`"))
    assert cli.main(["enroll-phone", "pixel", "--address", "192.168.1.2"]) == 0


def test_enroll_phone_ambiguous_address_fails_before_issuing(phone, monkeypatch, capsys):
    addrs = [
        {"ifname": "wlp3s0", "addr_info": [{"family": "inet", "local": "192.168.178.23", "scope": "global"}]},
        {"ifname": "enp0s31f6", "addr_info": [{"family": "inet", "local": "10.0.0.5", "scope": "global"}]},
    ]
    monkeypatch.setattr(cli.handoff_mod, "read_ip_addrs", lambda: addrs)
    assert cli.main(["enroll-phone", "pixel"]) == 1
    err = capsys.readouterr().err
    assert "192.168.178.23 (wlp3s0)" in err and "10.0.0.5 (enp0s31f6)" in err
    assert phone["issue"] == []


def test_enroll_phone_busy_port_fails_before_issuing(phone, monkeypatch, capsys):
    def busy(**kwargs):
        raise OSError(98, "Address already in use")

    monkeypatch.setattr(cli.handoff_mod, "OneShotServer", busy)
    assert cli.main(["enroll-phone", "pixel"]) == 1
    assert "Address already in use" in capsys.readouterr().err
    assert phone["issue"] == []


def test_enroll_phone_timeout_suggests_revoking_the_unused_cert(phone, monkeypatch, capsys):
    monkeypatch.setattr(
        cli.handoff_mod, "OneShotServer", lambda **kw: FakeServer(**kw, downloaded=False)
    )
    assert cli.main(["enroll-phone", "pixel"]) == 1
    err = capsys.readouterr().err
    assert "pki revoke pixel --serial 2a --ca client" in err


def test_enroll_phone_closes_the_socket_when_issuing_fails(phone, monkeypatch):
    def broken(**kwargs):
        raise ValueError("decrypt failed")

    monkeypatch.setattr(root_mod, "issue", broken)
    assert cli.main(["enroll-phone", "pixel"]) == 1
    assert FakeServer.instances[0].closed is True
    assert FakeServer.instances[0].served is None


def test_enroll_phone_without_qrencode_still_prints_the_url(phone, monkeypatch, capsys):
    monkeypatch.setattr(cli.handoff_mod, "qr_ansi", lambda text: None)
    assert cli.main(["enroll-phone", "pixel"]) == 0
    assert "URL:      http://192.168.178.23:47321/TOKEN/pixel.p12" in capsys.readouterr().out
