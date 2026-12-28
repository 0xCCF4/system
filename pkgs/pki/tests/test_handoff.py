"""Tests for handoff.py: address selection from sample `ip -j -4 addr` output,
the password and token format, and a real serve-once run on 127.0.0.1."""

from __future__ import annotations

import re
import threading
import urllib.error
import urllib.request

import pytest

from pki import handoff

# no proxy from the environment for these 127.0.0.1 requests
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _link(ifname: str, *addrs: tuple[str, str]) -> dict:
    return {
        "ifindex": 2,
        "ifname": ifname,
        "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"],
        "addr_info": [
            {"family": "inet", "local": local, "prefixlen": 24, "scope": scope, "label": ifname}
            for local, scope in addrs
        ],
    }


SAMPLE = [
    _link("lo", ("127.0.0.1", "host")),
    _link("wlp3s0", ("192.168.178.23", "global")),
    _link("wg0", ("10.100.0.2", "global")),
    _link("tun0", ("172.16.5.1", "global")),
    _link("docker0", ("172.17.0.1", "link")),
    _link("enp0s31f6", ("100.64.1.2", "global"), ("169.254.3.4", "global")),
]


# --- address selection ----------------------------------------------------


def test_lan_candidates_keeps_only_global_rfc1918_outside_tunnels():
    assert handoff.lan_candidates(SAMPLE) == [("wlp3s0", "192.168.178.23")]


def test_pick_address_returns_the_single_candidate():
    assert handoff.pick_address(SAMPLE) == "192.168.178.23"


def test_pick_address_covers_all_three_private_ranges():
    for address in ("10.1.2.3", "172.31.255.1", "192.168.0.9"):
        assert handoff.pick_address([_link("eth0", (address, "global"))]) == address
    # just outside 172.16.0.0/12
    with pytest.raises(ValueError):
        handoff.pick_address([_link("eth0", ("172.32.0.1", "global"))])


def test_pick_address_lists_several_candidates():
    sample = [*SAMPLE, _link("enp0s31f6", ("10.0.0.5", "global"))]
    with pytest.raises(ValueError) as exc:
        handoff.pick_address(sample)
    message = str(exc.value)
    assert "192.168.178.23 (wlp3s0)" in message
    assert "10.0.0.5 (enp0s31f6)" in message
    assert "--address" in message


def test_pick_address_without_a_candidate_asks_for_address():
    with pytest.raises(ValueError) as exc:
        handoff.pick_address([_link("lo", ("127.0.0.1", "host")), _link("wg0", ("10.0.0.1", "global"))])
    assert "--address" in str(exc.value)


def test_pick_address_tolerates_links_without_addresses():
    assert handoff.lan_candidates([{"ifindex": 3, "ifname": "enp1s0", "addr_info": []}, {}]) == []


# --- password and token ---------------------------------------------------


def test_phone_password_format():
    pattern = re.compile(r"^[%s]{4}(-[%s]{4}){3}$" % ((handoff.PASSWORD_ALPHABET,) * 2))
    passwords = {handoff.phone_password() for _ in range(50)}
    assert all(pattern.match(p) for p in passwords), passwords
    assert len(passwords) == 50  # random, not a constant


def test_password_alphabet_has_no_lookalikes():
    assert not set("0o1li") & set(handoff.PASSWORD_ALPHABET)
    assert handoff.PASSWORD_ALPHABET == handoff.PASSWORD_ALPHABET.lower()


def test_url_token_is_random_and_url_safe():
    tokens = {handoff.url_token() for _ in range(20)}
    assert len(tokens) == 20
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{20,}", t) for t in tokens)


# --- serve once -----------------------------------------------------------


def test_serve_once_404s_wrong_paths_then_serves_once_and_exits():
    server = handoff.OneShotServer(
        address="127.0.0.1", port=0, path="/tok3n/pixel.p12", filename="pixel.p12"
    )
    assert server.port != 0
    result: dict = {}
    thread = threading.Thread(target=lambda: result.update(ok=server.serve(b"P12-BYTES", timeout=20)))
    thread.start()
    base = f"http://127.0.0.1:{server.port}"
    try:
        # a wrong path, and a HEAD on the right one, don't consume the download
        with pytest.raises(urllib.error.HTTPError) as exc:
            _opener.open(f"{base}/wrong/pixel.p12", timeout=5)
        assert exc.value.code == 404
        head = _opener.open(urllib.request.Request(f"{base}/tok3n/pixel.p12", method="HEAD"), timeout=5)
        assert head.status == 200
        assert head.read() == b""

        with _opener.open(f"{base}/tok3n/pixel.p12", timeout=5) as response:
            assert response.status == 200
            assert response.read() == b"P12-BYTES"
            assert response.headers["Content-Type"] == "application/x-pkcs12"
            assert response.headers["Content-Disposition"] == 'attachment; filename="pixel.p12"'
    finally:
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert result["ok"] is True
    assert server.downloaded_by == "127.0.0.1"
    assert server.payload is None  # dropped after serving

    # the socket is closed: a second fetch can't be answered
    with pytest.raises(OSError):
        _opener.open(f"{base}/tok3n/pixel.p12", timeout=2)


def test_serve_once_times_out_without_a_download():
    server = handoff.OneShotServer(address="127.0.0.1", port=0, path="/t/x.p12", filename="x.p12")
    assert server.serve(b"X", timeout=0.2) is False
    assert server.downloaded_by is None


def test_lan_candidates_skips_point_to_point_addresses():
    tunnel = _link("cloud-admin", ("10.1.1.1", "global"))
    tunnel["addr_info"][0]["prefixlen"] = 32
    assert handoff.lan_candidates([*SAMPLE, tunnel]) == [("wlp3s0", "192.168.178.23")]
