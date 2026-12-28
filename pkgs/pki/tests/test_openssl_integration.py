"""End-to-end through the real `openssl` binary (>= 3.5): init an ML-DSA-87
root, init the classical client intermediate under it, issue leaves on both,
revoke, sign a CRL per issuer and check every result with `openssl verify`.
Only `age` and `nix eval` are faked.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from pki import cli
from pki import openssl
from pki import repo

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl binary")

PROFILES = {
    "root": {"days": 3650},
    "intermediate": {"days": 365},
    "profiles": {
        "server": {"days": 1095, "key_usage": ["digitalSignature"], "ext_key_usage": ["serverAuth"]},
        "client": {"days": 90, "key_usage": ["digitalSignature"], "ext_key_usage": ["clientAuth"]},
    },
}


@pytest.fixture
def pki_repo(monkeypatch, tmp_path):
    (tmp_path / "flake.nix").write_text("")
    repo.root.cache_clear()
    monkeypatch.chdir(tmp_path)
    repo.ca_config().parent.mkdir(parents=True)
    repo.ca_config().write_text(json.dumps(PROFILES))
    # "encryption" that keeps the plaintext, so decrypt can read it back
    monkeypatch.setattr(
        cli.root_mod.age_mod,
        "encrypt",
        lambda *, recipients, plaintext: plaintext if isinstance(plaintext, bytes) else plaintext.encode(),
    )
    monkeypatch.setattr(
        cli.root_mod.age_mod, "decrypt", lambda *, identity, ciphertext_path: Path(ciphertext_path).read_text()
    )
    monkeypatch.setattr(cli.nixeval, "domain", lambda **kw: "example.com")
    yield tmp_path
    repo.root.cache_clear()


def _text(*args: str) -> str:
    return subprocess.run(["openssl", *args], capture_output=True, text=True, check=True).stdout


def _verify(cert: Path, *, crl: Path | None = None) -> subprocess.CompletedProcess:
    args = ["openssl", "verify", "-CAfile", str(repo.ca_cert())]
    if crl:
        args += ["-crl_check", "-CRLfile", str(crl)]
    return subprocess.run([*args, str(cert)], capture_output=True, text=True)


def test_mldsa_root_issue_revoke_crl(pki_repo):
    assert cli.main(["init", "--recipient", "age1test"]) == 0
    root_text = _text("x509", "-in", str(repo.ca_cert()), "-noout", "-text")
    assert "Signature Algorithm: ML-DSA-87" in root_text
    assert "CA:TRUE" in root_text

    assert cli.main(["issue", "box", "--cn", "router.example", "--san", "192.0.2.1", "--identity", "id"]) == 0
    assert cli.main(["issue", "old", "--cn", "old.example", "--key-algo", "mldsa65", "--identity", "id"]) == 0

    box = repo.issued_cert("box")
    box_text = _text("x509", "-in", str(box), "-noout", "-text")
    assert "Signature Algorithm: ML-DSA-87" in box_text  # signed by the root
    assert "NIST CURVE: P-384" in box_text  # but its own key is P-384
    assert "DNS:router.example, IP Address:192.0.2.1" in box_text
    assert "URI:https://pki.example.com/crl.pem" in box_text
    assert "OCSP" not in box_text
    # the key is seed-only (loadable by Go) and matches the cert
    old_key = box.parent / "old-key.pem"
    assert "ML-DSA-65" in _text("pkey", "-in", str(old_key), "-noout", "-text")
    assert _verify(box).returncode == 0

    assert cli.main(["revoke", "old", "--reason", "keycompromise"]) == 0
    assert cli.main(["gencrl", "--identity", "id"]) == 0

    crl_text = _text("crl", "-in", str(repo.crl()), "-noout", "-text")
    assert "Signature Algorithm: ML-DSA-87" in crl_text
    assert "Key Compromise" in crl_text
    assert _verify(box, crl=repo.crl()).returncode == 0
    revoked = _verify(repo.issued_cert("old"), crl=repo.crl())
    assert revoked.returncode != 0 and "certificate revoked" in revoked.stdout + revoked.stderr

    ledger = cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]
    ca = openssl.certinfo(repo.ca_cert().read_text())
    assert ledger["box"][-1]["authority_key_id"] == ca.subject_key_id
    assert int(ledger["box"][-1]["serial"]) == openssl.certinfo(box.read_text()).serial


def test_p384_root_and_rsa_leaf(pki_repo):
    assert cli.main(["init", "--recipient", "age1test", "--key-algo", "p384", "--expire", "2y"]) == 0
    # SHA-384, not openssl's SHA-256 default
    assert "ecdsa-with-SHA384" in _text("x509", "-in", str(repo.ca_cert()), "-noout", "-text")

    assert cli.main(["issue", "4040", "--cn", "router.example", "--key-algo", "rsa4096", "--identity", "id"]) == 0
    text = _text("x509", "-in", str(repo.issued_cert("4040")), "-noout", "-text")
    assert "Public-Key: (4096 bit)" in text
    assert "Key Encipherment" in text
    assert "ecdsa-with-SHA384" in text
    assert _verify(repo.issued_cert("4040")).returncode == 0


def test_crl_next_update_and_status(pki_repo, capsys):
    assert cli.main(["init", "--recipient", "age1test", "--key-algo", "p384"]) == 0
    assert cli.main(["gencrl", "--identity", "id", "--expire", "10d"]) == 0
    assert "ecdsa-with-SHA384" in _text("crl", "-in", str(repo.crl()), "-noout", "-text")
    assert openssl.crl_next_update(repo.crl()).endswith("Z")
    assert cli.main(["status"]) == 0
    assert "RUN `pki gencrl`" in capsys.readouterr().out  # < 30 days left


def test_certinfo_parses_a_cn_with_special_characters(pki_repo):
    assert cli.main(["init", "--recipient", "age1test", "--key-algo", "p384", "--cn", "A/B+C=D CA"]) == 0
    info = openssl.certinfo(repo.ca_cert().read_text())
    assert info.common_name == "A/B+C=D CA"
    assert info.authority_key_id in (None, info.subject_key_id)


def _init_both_cas() -> None:
    assert cli.main(["init", "--recipient", "age1test"]) == 0
    assert cli.main(
        ["init", "--ca", "client", "--parent", "root", "--recipient", "age1test", "--identity", "id"]
    ) == 0


def _verify_chain(cert: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "openssl", "verify",
            "-CAfile", str(repo.ca_cert()),
            "-untrusted", str(repo.ca_cert("client")),
            *extra,
            str(cert),
        ],
        capture_output=True,
        text=True,
    )


def test_client_intermediate_is_a_pathlen_zero_client_only_ca(pki_repo):
    _init_both_cas()

    intermediate = repo.ca_cert("client")
    text = _text("x509", "-in", str(intermediate), "-noout", "-text")
    assert "Signature Algorithm: ML-DSA-87" in text  # signed by the root
    assert "Public-Key: (4096 bit)" in text  # but a classical key of its own
    assert "CA:TRUE, pathlen:0" in text
    assert "X509v3 Key Usage: critical" in text
    assert "Certificate Sign, CRL Sign" in text
    assert "TLS Web Client Authentication" in text
    assert "URI:https://pki.example.com/root-ca.pem" in text
    assert "OCSP" not in text
    # validity comes from ca-config.json's `intermediate` section: one year
    info = openssl.certinfo(intermediate.read_text())
    assert info.not_after.startswith(str(int(info.not_before[:4]) + 1))

    root_info = openssl.certinfo(repo.ca_cert().read_text())
    assert info.authority_key_id == root_info.subject_key_id
    assert info.subject_key_id != root_info.subject_key_id
    # and openssl agrees the root signed it
    assert subprocess.run(
        ["openssl", "verify", "-CAfile", str(repo.ca_cert()), str(intermediate)],
        capture_output=True, text=True,
    ).returncode == 0


def test_client_leaf_chains_to_the_root_and_carries_the_client_urls(pki_repo):
    _init_both_cas()

    assert cli.main([
        "issue", "alice", "--ca", "client", "--profile", "client",
        "--cn", "alice.example", "--ou", "admins", "--ou", "vpn Team", "--identity", "id",
    ]) == 0

    leaf = repo.issued_cert("alice", "client")
    text = _text("x509", "-in", str(leaf), "-noout", "-text")
    assert "Issuer: CN=0xCCF4 Client CA" in text
    assert "Signature Algorithm: sha384WithRSAEncryption" in text
    assert "CA:FALSE" in text
    assert "TLS Web Client Authentication" in text
    assert "URI:https://pki.example.com/client-crl.pem" in text
    assert "URI:https://pki.example.com/client-ca.pem" in text
    assert "https://pki.example.com/crl.pem" not in text
    assert "Subject: CN=alice.example, OU=admins, OU=vpn Team" in text

    # the leaf alone verifies against root + intermediate, as an SSL client
    verified = _verify_chain(leaf, "-purpose", "sslclient")
    assert verified.returncode == 0, verified.stdout + verified.stderr

    # and the chain file handed to a TLS client is leaf + intermediate
    chain = repo.issued_chain("alice", "client").read_text()
    assert chain.count("-----BEGIN CERTIFICATE-----") == 2
    assert chain.startswith(leaf.read_text().rstrip("\n"))
    assert chain.strip().endswith(repo.ca_cert("client").read_text().strip())

    ledger = cli.ledger_mod.load(repo.issued_certs_ledger("client"))["certs"]
    intermediate = openssl.certinfo(repo.ca_cert("client").read_text())
    assert ledger["alice"][-1]["authority_key_id"] == intermediate.subject_key_id
    assert ledger["alice"][-1]["ous"] == ["admins", "vpn Team"]
    assert cli.ledger_mod.load(repo.issued_certs_ledger()).get("certs", {}) == {}


def test_root_still_signs_server_leaves_directly(pki_repo):
    _init_both_cas()

    assert cli.main(["issue", "box", "--cn", "router.example", "--identity", "id"]) == 0
    text = _text("x509", "-in", str(repo.issued_cert("box")), "-noout", "-text")
    assert "Issuer: CN=0xCCF4 CA" in text
    assert "Signature Algorithm: ML-DSA-87" in text
    assert "URI:https://pki.example.com/crl.pem" in text
    assert _verify(repo.issued_cert("box")).returncode == 0
    assert repo.issued_chain("box").read_text() == (
        repo.issued_cert("box").read_text().rstrip("\n") + "\n" + repo.ca_cert().read_text()
    )


def test_each_ca_signs_only_its_own_crl(pki_repo):
    _init_both_cas()
    assert cli.main(["issue", "box", "--cn", "box.example", "--identity", "id"]) == 0
    assert cli.main([
        "issue", "alice", "--ca", "client", "--cn", "alice.example", "--identity", "id",
    ]) == 0
    assert cli.main(["revoke", "box"]) == 0
    assert cli.main(["revoke", "alice", "--ca", "client"]) == 0
    assert cli.main(["gencrl", "--identity", "id"]) == 0
    assert cli.main(["gencrl", "--ca", "client", "--identity", "id"]) == 0

    root_crl = _text("crl", "-in", str(repo.crl()), "-noout", "-text")
    client_crl = _text("crl", "-in", str(repo.crl("client")), "-noout", "-text")
    assert "Signature Algorithm: ML-DSA-87" in root_crl
    assert "Signature Algorithm: sha384WithRSAEncryption" in client_crl  # the intermediate's key

    # each CRL lists exactly the certs its own issuer revoked
    box_serial = f"{int(cli.ledger_mod.load(repo.issued_certs_ledger())['certs']['box'][-1]['serial']):X}"
    alice_serial = f"{int(cli.ledger_mod.load(repo.issued_certs_ledger('client'))['certs']['alice'][-1]['serial']):X}"
    assert root_crl.count("Serial Number:") == 1 and box_serial in root_crl
    assert alice_serial not in root_crl
    assert client_crl.count("Serial Number:") == 1 and alice_serial in client_crl
    assert box_serial not in client_crl

    # the client CRL verifies against the intermediate, never the root
    assert subprocess.run(
        ["openssl", "crl", "-in", str(repo.crl("client")), "-noout", "-CAfile", str(repo.ca_cert("client"))],
        capture_output=True, text=True,
    ).returncode == 0
    assert subprocess.run(
        ["openssl", "crl", "-in", str(repo.crl("client")), "-noout", "-CAfile", str(repo.ca_cert())],
        capture_output=True, text=True,
    ).returncode != 0

    revoked = _verify_chain(
        repo.issued_cert("alice", "client"),
        "-crl_check", "-CRLfile", str(repo.crl("client")),
        "-purpose", "sslclient",
    )
    assert revoked.returncode != 0 and "certificate revoked" in revoked.stdout + revoked.stderr

    # and the root's CRL still applies to the root's leaves
    root_revoked = _verify(repo.issued_cert("box"), crl=repo.crl())
    assert root_revoked.returncode != 0 and "certificate revoked" in root_revoked.stdout + root_revoked.stderr


def test_issuing_twice_under_one_name_keeps_both_generations(pki_repo):
    assert cli.main(["init", "--recipient", "age1test", "--key-algo", "p384"]) == 0
    assert cli.main(["issue", "box", "--cn", "box.example", "--identity", "id"]) == 0
    first = openssl.certinfo(repo.issued_cert("box").read_text())
    first_pem = repo.issued_cert("box").read_text()

    assert cli.main(["issue", "box", "--cn", "box.example", "--identity", "id"]) == 0
    second = openssl.certinfo(repo.issued_cert("box").read_text())
    assert first.serial != second.serial

    gens = cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]["box"]
    assert [gen["serial"] for gen in gens] == [str(first.serial), str(second.serial)]
    assert gens[0]["superseded_by"] == str(second.serial)
    assert gens[1]["superseded_by"] is None
    assert gens[0]["pem"] == first_pem

    # the stable paths always hold the newest generation
    assert repo.issued_cert("box").read_text() == gens[1]["pem"]
    assert repo.issued_chain("box").read_text().startswith(gens[1]["pem"].rstrip("\n"))

    # the older public certificate survives, with no old private key
    old_path = repo.issued_generation("box", f"{first.serial:x}")
    new_path = repo.issued_generation("box", f"{second.serial:x}")
    assert old_path.read_text() == first_pem
    assert new_path.read_text() == gens[1]["pem"]
    assert not any(path.name.endswith("-key.pem") for path in old_path.parent.iterdir())
    assert _verify(old_path).returncode == 0
    assert _verify(new_path).returncode == 0


def test_revoke_serial_revokes_only_that_generation(pki_repo):
    assert cli.main(["init", "--recipient", "age1test", "--key-algo", "p384"]) == 0
    for _ in range(2):
        assert cli.main(["issue", "box", "--cn", "box.example", "--identity", "id"]) == 0

    old, newest = cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]["box"]
    old_hex = f"{int(old['serial']):x}"
    assert cli.main(["revoke", "box", "--serial", old_hex]) == 0

    old, newest = cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]["box"]
    assert old["revoked"] is True
    assert newest["revoked"] is False

    assert cli.main(["gencrl", "--identity", "id"]) == 0
    crl_text = _text("crl", "-in", str(repo.crl()), "-noout", "-text")
    assert crl_text.count("Serial Number:") == 1
    assert f"{int(old['serial']):X}" in crl_text

    old_path = repo.issued_generation("box", old_hex)
    new_path = repo.issued_generation("box", f"{int(newest['serial']):x}")
    assert _verify(old_path, crl=repo.crl()).returncode != 0
    assert _verify(new_path, crl=repo.crl()).returncode == 0


def test_renewal_after_revocation_keeps_the_revoked_generation(pki_repo):
    assert cli.main(["init", "--recipient", "age1test", "--key-algo", "p384"]) == 0
    assert cli.main(["issue", "box", "--cn", "box.example", "--identity", "id"]) == 0
    assert cli.main(["revoke", "box"]) == 0  # default: the newest generation
    assert cli.main(["issue", "box", "--cn", "box.example", "--identity", "id"]) == 0

    revoked, renewed = cli.ledger_mod.load(repo.issued_certs_ledger())["certs"]["box"]
    assert revoked["revoked"] is True
    assert renewed["revoked"] is False

    assert cli.main(["gencrl", "--identity", "id"]) == 0
    crl_text = _text("crl", "-in", str(repo.crl()), "-noout", "-text")
    assert f"{int(revoked['serial']):X}" in crl_text
    assert _verify(repo.issued_generation("box", f"{int(revoked['serial']):x}"), crl=repo.crl()).returncode != 0
    assert _verify(repo.issued_cert("box"), crl=repo.crl()).returncode == 0


# --- PKCS#12 --------------------------------------------------------------


def _issue_client_leaf(name: str = "alice") -> tuple[str, str]:
    """(key_pem, chain_pem) of a fresh client leaf under both real CAs."""
    _init_both_cas()
    assert cli.main([
        "issue", name, "--ca", "client", "--profile", "client", "--cn", name, "--identity", "id",
    ]) == 0
    key = (repo.issued_cert(name, "client").parent / f"{name}-key.pem").read_text()
    return key, repo.issued_chain(name, "client").read_text()


def _p12_info(p12: Path, password: str, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["openssl", "pkcs12", "-in", str(p12), "-passin", f"pass:{password}", *extra],
        capture_output=True, text=True,
    )


def _pubkey(pem_text: str, tmp: Path) -> str:
    path = tmp / "k.pem"
    path.write_text(pem_text)
    return _text("pkey", "-in", str(path), "-pubout")


@pytest.mark.parametrize("legacy", [False, True])
def test_pkcs12_round_trips_key_and_chain_with_a_password(pki_repo, tmp_path, legacy):
    key, chain = _issue_client_leaf()
    blob = openssl.pkcs12(
        key_pem=key, chain_pem=chain, friendly_name="alice phone", password="abcd-efgh-jkmn-pqrs", legacy=legacy
    )
    assert isinstance(blob, bytes)
    p12 = tmp_path / "alice.p12"
    p12.write_bytes(blob)

    info = _p12_info(p12, "abcd-efgh-jkmn-pqrs", "-info", "-nokeys")
    assert info.returncode == 0, info.stderr
    assert info.stdout.count("-----BEGIN CERTIFICATE-----") == 2  # leaf + intermediate
    assert "friendlyName: alice phone" in info.stdout
    assert "subject=CN=alice" in info.stdout
    assert "subject=CN=0xCCF4 Client CA" in info.stdout
    if legacy:
        assert "pbeWithSHA1And3-KeyTripleDES-CBC" in info.stderr
        assert "MAC: sha1" in info.stderr
    else:
        assert "PBES2" in info.stderr and "AES-256-CBC" in info.stderr

    # the key inside is the leaf's key
    keys = _p12_info(p12, "abcd-efgh-jkmn-pqrs", "-nocerts", "-noenc")
    assert keys.returncode == 0, keys.stderr
    assert _pubkey(keys.stdout, tmp_path) == _pubkey(key, tmp_path)

    # and the wrong password is refused
    assert _p12_info(p12, "wrong", "-info", "-nokeys").returncode != 0


def test_pkcs12_with_an_empty_password(pki_repo, tmp_path):
    key, chain = _issue_client_leaf()
    p12 = tmp_path / "ws.p12"
    p12.write_bytes(openssl.pkcs12(key_pem=key, chain_pem=chain, friendly_name="ws", password=""))
    info = _p12_info(p12, "", "-info", "-nokeys")
    assert info.returncode == 0, info.stderr
    assert info.stdout.count("-----BEGIN CERTIFICATE-----") == 2


def test_enroll_writes_working_chain_key_and_p12(pki_repo, tmp_path):
    _init_both_cas()
    repo.host_secrets("ignis").mkdir(parents=True)
    assert cli.main(["enroll", "ignis", "mx", "--recipient", "age1test", "--identity", "id"]) == 0

    # the fake age keeps the plaintext, so the "ciphertexts" are readable here
    chain = repo.host_secret("ignis", "client-mx-chain")
    key = repo.host_secret("ignis", "client-mx-key").read_text()
    assert _verify_chain(chain, "-purpose", "sslclient").returncode == 0
    assert openssl.certinfo(chain.read_text()).common_name == "mx@ignis"
    p12 = repo.host_secret("ignis", "client-mx-p12")
    keys = _p12_info(p12, "", "-nocerts", "-noenc")
    assert keys.returncode == 0, keys.stderr
    assert _pubkey(keys.stdout, tmp_path) == _pubkey(key, tmp_path)
    # no plaintext key file next to the issued cert
    assert not (repo.issued_cert("ignis-mx", "client").parent / "ignis-mx-key.pem").exists()
