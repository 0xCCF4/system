from pathlib import Path

import pytest

from pki import repo


@pytest.fixture(autouse=True)
def _clear_root_cache():
    # root() is lru_cache'd (real usage: found once per process, that's
    # the whole point) -- tests change cwd repeatedly, so the cache must
    # not leak between them.
    repo.root.cache_clear()
    yield
    repo.root.cache_clear()


def test_find_repo_root_at_cwd_itself(tmp_path: Path):
    (tmp_path / "flake.nix").write_text("")
    assert repo.find_repo_root(tmp_path) == tmp_path


def test_find_repo_root_searches_upward_from_a_subdir(tmp_path: Path):
    (tmp_path / "flake.nix").write_text("")
    subdir = tmp_path / "pki" / "deeper"
    subdir.mkdir(parents=True)
    assert repo.find_repo_root(subdir) == tmp_path


def test_find_repo_root_raises_when_none_found(tmp_path: Path):
    lonely = tmp_path / "nowhere"
    lonely.mkdir()
    with pytest.raises(repo.RepoRootNotFoundError):
        repo.find_repo_root(lonely)


def test_root_resolves_from_cwd_via_monkeypatch(tmp_path: Path, monkeypatch):
    (tmp_path / "flake.nix").write_text("")
    monkeypatch.chdir(tmp_path)
    assert repo.root() == tmp_path.resolve()


def test_root_resolves_when_invoked_from_a_subdirectory(tmp_path: Path, monkeypatch):
    # Regression test: running `pki` from inside pki/ (instead of the
    # repo root) previously wrote everything one directory too deep with
    # no error until a later step failed on a missing file.
    (tmp_path / "flake.nix").write_text("")
    subdir = tmp_path / "pki"
    subdir.mkdir()
    monkeypatch.chdir(subdir)
    assert repo.root() == tmp_path.resolve()


def test_derived_paths_are_all_under_the_resolved_root(tmp_path: Path, monkeypatch):
    (tmp_path / "flake.nix").write_text("")
    monkeypatch.chdir(tmp_path)

    resolved = tmp_path.resolve()
    assert repo.ca_cert() == resolved / "pki" / "root-ca.pem"
    assert repo.ca_config() == resolved / "pki" / "ca-config.json"
    assert repo.crl() == resolved / "pki" / "crl.pem"
    assert repo.ca_key_ciphertext() == (
        resolved / "external" / "private" / "secrets" / "pki" / "root-ca-key.age"
    )
    assert repo.issued_certs_ledger() == (
        resolved / "external" / "private" / "secrets" / "pki" / "issued-certs.json"
    )
    assert repo.issued_cert("lux-matrix") == (
        resolved / "external" / "private" / "secrets" / "pki" / "issued" / "lux-matrix.pem"
    )
    assert repo.issued_generation("lux-matrix", "4f2a") == (
        resolved / "external" / "private" / "secrets" / "pki" / "issued" / "lux-matrix" / "4f2a.pem"
    )


def test_client_ca_paths_are_their_own_subtree(tmp_path: Path, monkeypatch):
    (tmp_path / "flake.nix").write_text("")
    monkeypatch.chdir(tmp_path)

    resolved = tmp_path.resolve()
    private = resolved / "external" / "private" / "secrets" / "pki"
    # public, served by hosts/lux/pki.nix
    assert repo.ca_cert("client") == resolved / "pki" / "client-ca.pem"
    assert repo.crl("client") == resolved / "pki" / "client-crl.pem"
    # private, one directory per non-root issuer
    assert repo.ca_key_ciphertext("client") == private / "client" / "client-ca-key.age"
    assert repo.issued_certs_ledger("client") == private / "client" / "issued-certs.json"
    assert repo.issued_cert("alice", "client") == private / "client" / "issued" / "alice.pem"
    assert repo.issued_chain("alice", "client") == private / "client" / "issued" / "alice-chain.pem"
    assert repo.issued_generation("alice", "4f2a", "client") == (
        private / "client" / "issued" / "alice" / "4f2a.pem"
    )


def test_root_keeps_the_flat_legacy_paths(tmp_path: Path, monkeypatch):
    # An existing root-ca-key.age and issued-certs.json must stay where they
    # are: moving them would orphan every cert issued so far.
    (tmp_path / "flake.nix").write_text("")
    monkeypatch.chdir(tmp_path)

    resolved = tmp_path.resolve()
    private = resolved / "external" / "private" / "secrets" / "pki"
    assert repo.ca_dir("root") == private
    assert repo.ca_key_ciphertext("root") == private / "root-ca-key.age"
    assert repo.issued_certs_ledger("root") == private / "issued-certs.json"
    assert repo.issued_certs_ledger() == repo.issued_certs_ledger("root")


def test_unknown_ca_role_is_rejected(tmp_path: Path, monkeypatch):
    (tmp_path / "flake.nix").write_text("")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        repo.ca_cert("ocsp")
    with pytest.raises(ValueError):
        repo.crl("ocsp")
