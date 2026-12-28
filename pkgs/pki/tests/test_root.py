"""Regression tests for root.py's handling of the CA key.

These monkeypatch age.py/openssl.py (no real binaries) to pin down the
security property this module exists for: init() only ever returns the CA
key as ciphertext, and issue()/gencrl() hand the decrypted key to openssl as
key material (piped by openssl.py), never as a path.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pki import root as root_mod


@pytest.fixture(autouse=True)
def _fake_age(monkeypatch):
    monkeypatch.setattr(
        root_mod.age_mod, "encrypt", lambda *, recipients, plaintext: f"AGE-CIPHERTEXT[{plaintext}]".encode()
    )
    monkeypatch.setattr(
        root_mod.age_mod, "decrypt", lambda *, identity, ciphertext_path: "DECRYPTED-CA-KEY-PEM"
    )


def test_random_serial_is_positive_and_fits_20_octets():
    for _ in range(100):
        serial = root_mod.random_serial()
        assert 0 < serial < 2**159


def test_init_never_returns_plaintext_ca_key(monkeypatch):
    captured = {}
    monkeypatch.setattr(root_mod.openssl, "genkey", lambda algo: captured.setdefault("algo", algo) and "KEY-PEM")
    monkeypatch.setattr(root_mod.openssl, "make_cert", lambda **kw: captured.update(cert=kw) or "CERT-PEM")

    result = root_mod.init(cn="0xCCF4 CA", key_algo="mldsa87", days=3650, recipients=["age1example"])

    assert not hasattr(result, "ca_key_pem")
    assert result.ca_key_ciphertext == b"AGE-CIPHERTEXT[KEY-PEM]"
    assert result.ca_cert_pem == "CERT-PEM"
    assert captured["algo"] == "mldsa87"
    assert captured["cert"].get("ca") is None  # self-signed
    assert captured["cert"]["days"] == 3650


def test_issue_passes_ca_key_as_material_not_a_path(monkeypatch, tmp_path: Path):
    captured = {}
    monkeypatch.setattr(root_mod.openssl, "genkey", lambda algo: f"LEAF-KEY[{algo}]")
    monkeypatch.setattr(root_mod.openssl, "make_cert", lambda **kw: captured.update(kw) or "LEAF-CERT-PEM")

    key_pem, cert_pem = root_mod.issue(
        cn="leaf.example",
        key_algo="p384",
        days=30,
        config="CONFIG",
        ca=tmp_path / "ca.pem",
        ca_key_ciphertext=tmp_path / "ca-key.age",
        identity=tmp_path / "identity",
    )

    assert (key_pem, cert_pem) == ("LEAF-KEY[p384]", "LEAF-CERT-PEM")
    assert captured["ca_key_pem"] == "DECRYPTED-CA-KEY-PEM"
    assert captured["key_pem"] == "LEAF-KEY[p384]"
    assert captured["config"] == "CONFIG"


def test_gencrl_passes_ca_key_as_material_not_a_path(monkeypatch, tmp_path: Path):
    captured = {}
    monkeypatch.setattr(root_mod.openssl, "gencrl", lambda **kw: captured.update(kw) or "CRL-PEM")

    crl_pem = root_mod.gencrl(
        ca=tmp_path / "ca.pem",
        ca_key_ciphertext=tmp_path / "ca-key.age",
        identity=tmp_path / "identity",
        index="INDEX",
        crl_number=7,
        days=365,
    )

    assert crl_pem == "CRL-PEM"
    assert captured["ca_key_pem"] == "DECRYPTED-CA-KEY-PEM"
    assert captured["index"] == "INDEX"


def test_init_intermediate_never_returns_plaintext_ca_key(monkeypatch, tmp_path: Path):
    captured = {}
    monkeypatch.setattr(root_mod.openssl, "genkey", lambda algo: "NEW-INTERMEDIATE-KEY-PEM")
    monkeypatch.setattr(root_mod.openssl, "make_cert", lambda **kw: captured.update(cert=kw) or "CERT-PEM")

    result = root_mod.init_intermediate(
        cn="0xCCF4 Client CA",
        key_algo="rsa4096",
        days=365,
        recipients=["age1example"],
        config="INTERMEDIATE-CONFIG",
        parent_cert=tmp_path / "root-ca.pem",
        parent_key_ciphertext=tmp_path / "root-ca-key.age",
        identity=tmp_path / "identity",
    )

    assert not hasattr(result, "ca_key_pem")
    # the ciphertext is the *new* key, never the decrypted parent's
    assert result.ca_key_ciphertext == b"AGE-CIPHERTEXT[NEW-INTERMEDIATE-KEY-PEM]"
    assert captured["cert"]["section"] == root_mod.extensions.INTERMEDIATE_SECTION
    assert captured["cert"]["config"] == "INTERMEDIATE-CONFIG"
    assert captured["cert"]["ca"] == tmp_path / "root-ca.pem"
    assert captured["cert"]["ca_key_pem"] == "DECRYPTED-CA-KEY-PEM"
    assert captured["cert"]["days"] == 365


def test_issue_passes_ous_into_the_subject(monkeypatch, tmp_path: Path):
    captured = {}
    monkeypatch.setattr(root_mod.openssl, "genkey", lambda algo: "LEAF-KEY")
    monkeypatch.setattr(root_mod.openssl, "make_cert", lambda **kw: captured.update(kw) or "LEAF-CERT-PEM")

    root_mod.issue(
        cn="alice",
        ous=("admins", "vpn"),
        key_algo="p384",
        days=90,
        config="CONFIG",
        ca=tmp_path / "client-ca.pem",
        ca_key_ciphertext=tmp_path / "client-ca-key.age",
        identity=tmp_path / "identity",
    )

    assert captured["ous"] == ("admins", "vpn")
