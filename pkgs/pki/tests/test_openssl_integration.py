"""End-to-end through the real `openssl` binary (>= 3.5): init an ML-DSA-87
root, issue leaves, revoke one, sign a CRL and check the result with
`openssl verify`. Only `age` and `nix eval` are faked.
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
    "profiles": {"server": {"days": 1095, "key_usage": ["digitalSignature"], "ext_key_usage": ["serverAuth"]}},
}


@pytest.fixture
def pki_repo(monkeypatch, tmp_path):
    (tmp_path / "flake.nix").write_text("")
    repo.root.cache_clear()
    monkeypatch.chdir(tmp_path)
    repo.ca_config().parent.mkdir(parents=True)
    repo.ca_config().write_text(json.dumps(PROFILES))
    # "encryption" that keeps the plaintext, so decrypt can read it back
    monkeypatch.setattr(cli.root_mod.age_mod, "encrypt", lambda *, recipients, plaintext: plaintext.encode())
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

    assert cli.main(["issue", "box", "--cn", "fritz.box", "--san", "192.168.178.1", "--identity", "id"]) == 0
    assert cli.main(["issue", "old", "--cn", "old.example", "--key-algo", "mldsa65", "--identity", "id"]) == 0

    box = repo.issued_cert("box")
    box_text = _text("x509", "-in", str(box), "-noout", "-text")
    assert "Signature Algorithm: ML-DSA-87" in box_text  # signed by the root
    assert "NIST CURVE: P-384" in box_text  # but its own key is P-384
    assert "DNS:fritz.box, IP Address:192.168.178.1" in box_text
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
    assert ledger["box"]["authority_key_id"] == ca.subject_key_id
    assert int(ledger["box"]["serial"]) == openssl.certinfo(box.read_text()).serial


def test_p384_root_and_rsa_leaf(pki_repo):
    assert cli.main(["init", "--recipient", "age1test", "--key-algo", "p384", "--expire", "2y"]) == 0
    # SHA-384, not openssl's SHA-256 default
    assert "ecdsa-with-SHA384" in _text("x509", "-in", str(repo.ca_cert()), "-noout", "-text")

    assert cli.main(["issue", "4040", "--cn", "fritz.box", "--key-algo", "rsa4096", "--identity", "id"]) == 0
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
