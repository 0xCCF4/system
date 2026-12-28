from pathlib import Path

import pytest

from pki import ledger


def test_normalize_key_id():
    assert ledger.normalize_key_id("65:56:EC:45:D3:CE") == "6556ec45d3ce"
    assert ledger.normalize_key_id("6556ec45d3ce") == "6556ec45d3ce"


def test_serial_to_hex():
    assert ledger.serial_to_hex("4096") == "1000"
    assert ledger.serial_to_hex(15) == "f"


def test_record_issued_and_load_roundtrip(tmp_path: Path):
    path = tmp_path / "issued-certs.json"
    data = ledger.load(path)
    ledger.record_issued(
        data,
        name="lux-ocsp",
        cn="lux OCSP Responder",
        sans=[],
        profile="ocsp",
        serial="12345",
        authority_key_id="AA:BB:CC",
        not_before="2026-01-01T00:00:00Z",
        not_after="2027-01-01T00:00:00Z",
        pem="-----BEGIN CERTIFICATE-----\n...\n-----END CERTIFICATE-----\n",
    )
    ledger.save(path, data)

    reloaded = ledger.load(path)
    gens = reloaded["certs"]["lux-ocsp"]
    assert len(gens) == 1
    entry = gens[0]
    assert entry["cn"] == "lux OCSP Responder"
    assert entry["serial"] == "12345"
    assert entry["revoked"] is False
    assert entry["revoked_at"] is None
    assert entry["superseded_by"] is None


def test_load_missing_file_returns_empty_ledger(tmp_path: Path):
    assert ledger.load(tmp_path / "nonexistent.json") == {"certs": {}}


def test_mark_revoked(tmp_path: Path):
    data = {"certs": {}}
    ledger.record_issued(
        data, name="x", cn="x", sans=[], profile="server", serial="1",
        authority_key_id="AA", not_before="2026-01-01T00:00:00Z",
        not_after="2027-01-01T00:00:00Z", pem="PEM",
    )
    ledger.mark_revoked(data, "x", reason="keycompromise")
    entry = data["certs"]["x"][-1]
    assert entry["revoked"] is True
    assert entry["reason"] == "keycompromise"
    assert entry["revoked_at"] is not None


def test_mark_revoked_unknown_name_raises(tmp_path: Path):
    with pytest.raises(KeyError):
        ledger.mark_revoked({"certs": {}}, "nonexistent")


def test_mark_revoked_unknown_reason_raises():
    data = {"certs": {"x": []}}
    with pytest.raises(ValueError):
        ledger.mark_revoked(data, "x", reason="not-a-real-reason")


def _two_generations(name: str = "alice") -> dict:
    data = {"certs": {}}
    for serial in ("10", "20"):
        ledger.record_issued(
            data, name=name, cn=f"{name}.example", sans=[], profile="client", serial=serial,
            authority_key_id="AA:BB", not_before="2026-01-01T00:00:00Z",
            not_after="2027-01-01T00:00:00Z", pem=f"PEM-{serial}",
        )
    return data


def test_a_second_issue_appends_a_generation():
    data = _two_generations()

    gens = data["certs"]["alice"]
    assert [gen["serial"] for gen in gens] == ["10", "20"]
    assert gens[0]["superseded_by"] == "20"
    assert gens[1]["superseded_by"] is None
    assert gens[0]["pem"] == "PEM-10"
    assert gens[1]["pem"] == "PEM-20"


def test_mark_revoked_defaults_to_the_newest_generation():
    data = _two_generations()

    ledger.mark_revoked(data, "alice", reason="superseded")

    first, newest = data["certs"]["alice"]
    assert first["revoked"] is False
    assert newest["revoked"] is True
    assert newest["reason"] == "superseded"


def test_mark_revoked_serial_targets_that_generation():
    data = _two_generations()

    ledger.mark_revoked(data, "alice", serial="a", reason="superseded")

    first, newest = data["certs"]["alice"]
    assert first["revoked"] is True
    assert newest["revoked"] is False


def test_mark_revoked_serial_unknown_lists_the_known_ones():
    data = _two_generations()

    with pytest.raises(KeyError) as exc:
        ledger.mark_revoked(data, "alice", serial="beef")

    assert "known serials: a, 14" in str(exc.value)


def test_mark_revoked_all_generations():
    data = _two_generations()

    ledger.mark_revoked(data, "alice", reason="keycompromise", all_generations=True)

    assert all(gen["revoked"] for gen in data["certs"]["alice"])


def test_mark_revoked_serial_and_all_are_mutually_exclusive():
    data = _two_generations()

    with pytest.raises(ValueError):
        ledger.mark_revoked(data, "alice", serial="a", all_generations=True)


def test_renewal_after_revocation_does_not_resurrect_the_revoked_state():
    data = _two_generations()
    ledger.mark_revoked(data, "alice", reason="superseded")  # revokes serial 20

    ledger.record_issued(
        data, name="alice", cn="alice.example", sans=[], profile="client", serial="30",
        authority_key_id="AA:BB", not_before="2026-01-01T00:00:00Z",
        not_after="2027-01-01T00:00:00Z", pem="PEM-30",
    )

    first, revoked, renewed = data["certs"]["alice"]
    assert first["revoked"] is False
    assert revoked["revoked"] is True
    assert revoked["superseded_by"] == "30"
    assert renewed["revoked"] is False


def _entry(data, name, *, aki="AA:BB", serial="255", revoked_reason=None, not_after="2029-09-06T19:18:00Z"):
    ledger.record_issued(
        data, name=name, cn=f"{name}.example", sans=[], profile="server", serial=serial,
        authority_key_id=aki, not_before="2026-01-01T00:00:00Z", not_after=not_after, pem="PEM",
    )
    if revoked_reason:
        ledger.mark_revoked(data, name, reason=revoked_reason)
        data["certs"][name][-1]["revoked_at"] = "2026-12-03T12:00:00Z"


def test_index_txt_lists_only_revoked_certs_of_this_ca():
    data = {"certs": {}}
    _entry(data, "good")
    _entry(data, "revoked", serial="4096", revoked_reason="keycompromise")
    _entry(data, "other-root", aki="CC:DD", revoked_reason="superseded")

    index = ledger.index_txt(data, authority_key_id="aabb")

    assert index == "R\t290906191800Z\t261203120000Z,keyCompromise\t1000\tunknown\t/CN=revoked.example\n"


def test_index_txt_lists_every_revoked_generation():
    data = _two_generations()
    ledger.mark_revoked(data, "alice", serial="a", reason="superseded")

    index = ledger.index_txt(data, authority_key_id="AA:BB")

    assert index.count("\n") == 1
    assert "\t0A\t" in index
    assert "\t14\t" not in index


def test_index_txt_uses_generalized_time_from_2050():
    data = {"certs": {}}
    _entry(data, "long", not_after="2051-01-01T00:00:00Z", revoked_reason="superseded")
    assert "\t20510101000000Z\t" in ledger.index_txt(data, authority_key_id="AA:BB")


@pytest.mark.parametrize("reason", sorted(ledger.REVOCATION_REASONS))
def test_index_txt_maps_every_reason(reason):
    data = {"certs": {}}
    _entry(data, "x", revoked_reason=reason)
    assert ledger.index_txt(data, authority_key_id="AA:BB").count("\n") == 1


def test_index_txt_empty_ledger():
    assert ledger.index_txt({"certs": {}}, authority_key_id="AA") == ""


def test_index_txt_pads_an_odd_length_serial():
    # openssl ca rejects an odd number of serial hex digits outright
    data = {"certs": {}}
    _entry(data, "odd", serial="15", revoked_reason="superseded")  # 0xF
    assert "\t0F\t" in ledger.index_txt(data, authority_key_id="AA:BB")
