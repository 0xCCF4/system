import pytest

from pki import extensions


def test_root_config_is_a_ca_that_only_signs_certs_and_crls():
    config = extensions.root_config()
    assert f"[{extensions.ROOT_SECTION}]" in config
    assert "basicConstraints = critical,CA:true" in config
    assert "keyUsage = critical,keyCertSign,cRLSign" in config


def test_leaf_config():
    config = extensions.leaf_config(
        prof={"key_usage": ["digitalSignature"], "ext_key_usage": ["serverAuth"]},
        sans=["router.example", "192.0.2.1", "fd00::1"],
        domain="example.com",
        key_algo="p384",
    )
    assert "basicConstraints = critical,CA:false" in config
    assert "keyUsage = critical,digitalSignature\n" in config
    assert "extendedKeyUsage = serverAuth" in config
    assert "subjectAltName = DNS:router.example,IP:192.0.2.1,IP:fd00::1" in config
    assert "authorityKeyIdentifier = keyid:always" in config
    assert "OCSP" not in config


@pytest.mark.parametrize("bad", ["a,b", "a\nb", "a b", "x=y", "a/b", ""])
def test_san_entry_rejects_config_syntax(bad):
    with pytest.raises(ValueError):
        extensions.san_entry(bad)


def test_leaf_config_rejects_bad_domain():
    with pytest.raises(ValueError):
        extensions.leaf_config(prof={}, sans=[], domain="example.com\nfoo = bar", key_algo="p384")


def test_leaf_sans_puts_a_hostname_cn_first_and_dedupes():
    assert extensions.leaf_sans("a.example", ["b.example", "a.example"]) == ["a.example", "b.example"]


def test_leaf_sans_skips_a_cn_that_is_not_a_hostname():
    assert extensions.leaf_sans("My Device", ["b.example"]) == ["b.example"]


def test_profile_lookup():
    config = {"root": {"days": 10}, "profiles": {"server": {"days": 1}}}
    assert extensions.root_days(config) == 10
    assert extensions.profile(config, "server") == {"days": 1}
    with pytest.raises(ValueError):
        extensions.profile(config, "client")


def test_intermediate_config_is_a_pathlen_zero_client_only_ca():
    config = extensions.intermediate_config(domain="example.com")
    assert f"[{extensions.INTERMEDIATE_SECTION}]" in config
    assert "basicConstraints = critical,CA:true,pathlen:0" in config
    assert "keyUsage = critical,keyCertSign,cRLSign" in config
    assert "extendedKeyUsage = clientAuth" in config
    assert "subjectKeyIdentifier = hash" in config
    assert "authorityKeyIdentifier = keyid:always" in config
    # a verifier that only has the leaf can find its parent through this
    assert "caIssuers;URI:https://pki.example.com/root-ca.pem" in config
    assert "OCSP" not in config


def test_intermediate_config_rejects_bad_domain():
    with pytest.raises(ValueError):
        extensions.intermediate_config(domain="example.com\nfoo = bar")


def test_leaf_config_points_at_the_root_by_default():
    config = extensions.leaf_config(prof={}, sans=[], domain="example.com", key_algo="p384")
    assert "crlDistributionPoints = URI:https://pki.example.com/crl.pem" in config
    assert "caIssuers;URI:https://pki.example.com/root-ca.pem" in config


def test_leaf_config_points_at_the_issuing_intermediate():
    config = extensions.leaf_config(
        prof={"ext_key_usage": ["clientAuth"]}, sans=[], domain="example.com",
        key_algo="p384", issuer="client",
    )
    # the root's CRL cannot list a leaf the intermediate signed
    assert "crlDistributionPoints = URI:https://pki.example.com/client-crl.pem" in config
    assert "caIssuers;URI:https://pki.example.com/client-ca.pem" in config
    assert "extendedKeyUsage = clientAuth" in config


def test_leaf_config_unknown_issuer_raises():
    with pytest.raises(ValueError):
        extensions.leaf_config(prof={}, sans=[], domain="example.com", key_algo="p384", issuer="ocsp")


def test_role_days_reads_the_matching_section():
    config = {"root": {"days": 3650}, "intermediate": {"days": 365}, "profiles": {}}
    assert extensions.role_days(config, "root") == 3650
    assert extensions.role_days(config, "client") == 365


def test_role_days_without_an_intermediate_section_raises():
    with pytest.raises(ValueError):
        extensions.role_days({"root": {"days": 3650}, "profiles": {}}, "client")


@pytest.mark.parametrize("bad", ["a,b", "a/b", "x=y", "a\nb", "", "a" * 65])
def test_ou_entry_rejects_dn_syntax(bad):
    with pytest.raises(ValueError):
        extensions.ou_entry(bad)


def test_ou_entry_accepts_a_group_name():
    assert extensions.ou_entry("Team Admins") == "Team Admins"
