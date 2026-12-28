"""Hand a PKCS#12 bundle to a phone once, over the LAN, for `pki enroll-phone`.

A phone bundle is about 7.3 KB, because the client intermediate inside it
carries an ML-DSA-87 signature. A QR code holds at most about 2.9 KB, so the
bundle itself can't be scanned. Instead this module serves it exactly once
over plain HTTP, and the QR code holds only the download URL.

Plain HTTP is acceptable here, for three reasons:

  - the bundle is encrypted with a random password that is shown on the
    admin's screen and typed into the phone, never sent over the network;
  - the URL carries a random token, so a guessed path gets 404;
  - the server binds to one private LAN address, answers one successful
    download and then exits, or exits at the timeout.

Nothing here writes to disk: the bundle lives in this process's memory
until the server hands it out.

The pure parts (address selection, password and token generation) carry the
unit tests in tests/test_handoff.py, together with a real serve-once run on
127.0.0.1.
"""

from __future__ import annotations

import ipaddress
import json
import secrets
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

# Lowercase letters and digits without the look-alikes (0/o, 1/l/i), so the
# password can be read off a screen and typed on a phone keyboard.
PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
PASSWORD_GROUPS = 4
PASSWORD_GROUP_LEN = 4

# RFC 1918. The CGNAT range and link-local addresses are left out on purpose:
# a phone on the same Wi-Fi reaches the workstation through one of these.
PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)

# Tunnel interfaces carry private addresses too, but a phone on the LAN
# can't reach them.
EXCLUDED_INTERFACE_PREFIXES = ("wg", "tun")

PKCS12_CONTENT_TYPE = "application/x-pkcs12"


def phone_password() -> str:
    """A random password grouped for typing, e.g. `k7mq-4tzp-x2rb-9hcw`.
    16 characters from a 31-character alphabet, about 79 bits. The dashes are
    part of the password."""
    return "-".join(
        "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(PASSWORD_GROUP_LEN))
        for _ in range(PASSWORD_GROUPS)
    )


def url_token() -> str:
    """The random path component that makes the download URL unguessable."""
    return secrets.token_urlsafe(16)


def lan_candidates(ip_addr_json: list[dict]) -> list[tuple[str, str]]:
    """(interface, address) for every global RFC 1918 IPv4 address in the
    output of `ip -j -4 addr`, skipping wg*/tun* interfaces and /32
    tunnel addresses."""
    found: list[tuple[str, str]] = []
    for link in ip_addr_json:
        ifname = link.get("ifname", "")
        if ifname.startswith(EXCLUDED_INTERFACE_PREFIXES):
            continue
        for info in link.get("addr_info", []):
            if info.get("family", "inet") != "inet" or info.get("scope") != "global":
                continue
            # A /32 is a point-to-point tunnel address (a WireGuard
            # interface under another name), never a LAN a phone joins.
            if info.get("prefixlen") == 32:
                continue
            local = info.get("local")
            if not local:
                continue
            address = ipaddress.ip_address(local)
            if any(address in net for net in PRIVATE_NETWORKS):
                found.append((ifname, local))
    return found


def pick_address(ip_addr_json: list[dict]) -> str:
    """The one LAN address to serve on. Zero or several candidates are an
    error that lists them, because guessing could put the URL on a network
    the phone isn't on."""
    candidates = lan_candidates(ip_addr_json)
    if len(candidates) == 1:
        return candidates[0][1]
    if not candidates:
        raise ValueError(
            "no global RFC 1918 IPv4 address found outside wg*/tun* interfaces -- "
            "connect to the LAN the phone is on, or pass --address"
        )
    listed = ", ".join(f"{address} ({ifname})" for ifname, address in candidates)
    raise ValueError(f"several LAN addresses to choose from: {listed} -- pass --address with one of them")


def read_ip_addrs() -> list[dict]:
    """`ip -j -4 addr`, decoded. Integration-shaped: unit tests feed
    pick_address() sample JSON instead."""
    result = subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def qr_ansi(text: str) -> str | None:
    """`text` as a terminal QR code (`qrencode -t ANSIUTF8`), or None when
    qrencode isn't installed. The text goes in on stdin, not argv."""
    try:
        result = subprocess.run(
            ["qrencode", "-t", "ANSIUTF8"], input=text.encode(), capture_output=True, check=True
        )
    except FileNotFoundError:
        return None
    return result.stdout.decode()


class OneShotServer:
    """Serves one payload at one path, once.

    The socket is bound in the constructor, before the caller generates any
    key material, so a busy port fails early. serve() then answers requests
    one at a time until the payload has been sent in full or the timeout
    runs out. A request for any other path gets 404 and doesn't count; nor
    does a HEAD request, or a download the client aborts half-way.
    """

    def __init__(self, *, address: str, port: int, path: str, filename: str,
                 content_type: str = PKCS12_CONTENT_TYPE) -> None:
        self.path = path
        self.filename = filename
        self.content_type = content_type
        self.payload: bytes | None = None
        self.downloaded_by: str | None = None
        self._httpd = HTTPServer((address, port), self._handler_class())

    @property
    def port(self) -> int:
        """The bound port; differs from the requested one when that was 0."""
        return self._httpd.server_address[1]

    def serve(self, payload: bytes, *, timeout: float) -> bool:
        """Serve `payload` until one client has fetched it, or `timeout`
        seconds have passed. True when it was downloaded. Closes the socket
        either way, and drops the payload."""
        self.payload = payload
        deadline = time.monotonic() + timeout
        try:
            while self.downloaded_by is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._httpd.timeout = remaining
                self._httpd.handle_request()
        finally:
            self._httpd.server_close()
            self.payload = None
        return self.downloaded_by is not None

    def close(self) -> None:
        self._httpd.server_close()

    def _handler_class(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            # a stalled client must not hold the single-threaded server past
            # the overall timeout for long
            timeout = 30
            server_version = "pki-enroll"
            sys_version = ""

            def _send_headers(self) -> bool:
                if self.path != server.path or server.payload is None:
                    self.send_error(404)
                    return False
                self.send_response(200)
                self.send_header("Content-Type", server.content_type)
                self.send_header("Content-Disposition", f'attachment; filename="{server.filename}"')
                self.send_header("Content-Length", str(len(server.payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return True

            def do_GET(self) -> None:  # noqa: N802 (http.server's naming)
                if not self._send_headers():
                    return
                try:
                    self.wfile.write(server.payload)
                    self.wfile.flush()
                except OSError:
                    return  # aborted: the payload stays available
                server.downloaded_by = self.client_address[0]

            def do_HEAD(self) -> None:  # noqa: N802
                self._send_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                print(f"  {self.client_address[0]}: {format % args}", file=sys.stderr)

        return Handler
