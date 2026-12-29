# pki/

Private CA: one root, plus one `client` intermediate that it signs. Both are
managed offline with `pki` (pkgs/pki, plain OpenSSL >= 3.5). The root is
**ML-DSA-87** by default. Leaves get a P-384 key by default (`--key-algo
rsa4096` for devices without ECDSA). Revocation is **CRL-only**, there is no
OCSP.

Server certificates are signed by the root directly. Client certificates
(mutual TLS) are signed by the `client` intermediate.

**This intermediate is a temporary bridge.** Go 1.27.4 deliberately leaves
ML-DSA out of the `signature_algorithms_cert` extension it sends
(golang/go#82536). During client certificate selection, OpenSSL 3.5 honours
that list. So an OpenSSL client sends an empty certificate whenever the issuer
signature is ML-DSA-87. That breakage is golang/go#84037, with the backport
golang/go#84060 on the 1.27.6 milestone.

The fix is not merged yet. Go CL 873546 and its backport CL 874841, which
restore ML-DSA there, are still open, and the latest stable Go is 1.27.5. Go
1.28 drops the extension entirely, because RFC 9846 4.3.3
makes `signature_algorithms` govern certificates, and that list carries
ML-DSA. Once Caddy is built with such a Go, the root can sign client leaves
directly. Then re-issue them with `--ca root`, delete `client-ca.pem`, and point
`mine.services.caddyProxy.clientCaFiles` back at the root alone.

| Command | Does |
|---|---|
| `pki init [--ca root\|client] [--parent root] [--key-algo ...] [--expire ...]` | bootstrap a CA: the root once, then optionally the client intermediate under it |
| `pki issue <name> --cn ... [--ca root\|client] [--profile ...] [--ou ...] [--san ...] [--key-algo ...] [--expire ...]` | issue a leaf cert, or append a new generation under an existing name (renewal) |
| `pki enroll <host> <user> [--cn ...] [--ou ...] [--expire 365d] [--key-algo ...]` | issue/renew one user's client leaf on a workstation and write chain, key and p12 age-encrypted into the host's `mine-tls/client-<user>-*` secrets |
| `pki enroll-phone <name> [--cn ...] [--ou ...] [--legacy] [--address ...] [--port 47321] [--timeout 600]` | issue a phone's client leaf and serve it once over the LAN behind a QR code |
| `pki revoke <name> [--ca ...] [--serial <hex> \| --all] [--reason ...]` | mark a generation revoked in that CA's ledger (no CA key) |
| `pki gencrl [--ca ...] [--expire 365d]` | sign a new CRL for that CA, and re-run it before its next update (`pki status` warns) |
| `pki status [--all]` | each CRL's next update, every valid generation + days-to-expiry, or every generation with `--all` |

`--ca` defaults to `root` everywhere, so the server-certificate workflow is
unchanged. `--ou` is repeatable and goes into the subject as one `OU=` per
value (group names).

A certificate identity is a name plus a serial. A name can hold several
generations, newest last. `pki issue <name>` appends a generation instead of
replacing the previous one.

For a mutual-TLS client certificate, run these three commands in order:

```
pki init                                              # the ML-DSA-87 root
pki init --ca client --parent root                    # the intermediate
pki issue alice --ca client --profile client --cn alice --ou admins
```

The intermediate key is age-encrypted like the root's, with the same
`--recipient` handling.

## Rolling client certificates out

The order matters. Caddy picks up the new vhost policy at deploy time. From that
moment, a client without a certificate is locked out of a required vhost.
Install the material first, turn the route on second.

1. Create the intermediate, off-host, with the age identity that decrypts the
   CA key: `pki init --ca client --parent root`.
2. Deploy lux once. `hosts/lux/pki.nix` then serves `client-ca.pem` and
   `client-crl.pem`, and `mine.services.caddyProxy` publishes the root as the
   trust pool inside the caddy container, at `/etc/caddy/pki/root-ca.pem`.
3. Issue one certificate per device:

   ```
   pki issue <device> --ca client --profile client --cn <device> --ou <group>
   ```

   That writes `<device>.pem` (the leaf), `<device>-key.pem` (a plaintext key,
   delete it after installing) and `<device>-chain.pem` (the leaf followed by
   the intermediate). A client sends the chain, because the trust pool holds
   the root.

   To renew, run the same command again. It appends a generation under the
   same name and prints the old and the new serial with their end dates, for
   example `alice: 4f2a (valid until 2027-03-20) -> 91b0 (valid until
   2027-06-20)`. The stable paths above now hold the newest generation. The
   old public certificate stays at `issued/<device>/<old-serial>.pem`. Both
   certificates stay valid until the old one expires, so install the new one
   everywhere first. Then revoke the old one with `pki revoke <device> --ca
   client --serial <old-serial>` once the change is complete.
4. Install it on the device. Newsboat and vdirsyncer take the chain and the key
   as file paths (`home.mine.rss.clientCertFile` and `clientKeyFile`,
   `home.mine.todoman.clientCertFile` and `clientKeyFile`, both fed from
   `mine.tls.clientCert`). Browsers take a PKCS#12
   (`openssl pkcs12 -export -in <chain> -inkey <key> -out <device>.p12`), which
   `home.mine.clientCerts` imports on activation. Phones import it by hand.
   An expired certificate in a browser aborts the handshake for the whole
   vhost, not just the gated paths, so re-issue before that.
   For the workstations and phones, `pki enroll` and `pki enroll-phone` do
   steps 3 and 4 in one go, see below.
5. Turn the route on: `mine.services.caddyProxy.routes.<name>.clientCert.enable
   = true`, plus `optional = true` where a certificate is asked for but not
   demanded, or `onlyPaths` where only some paths need it.
6. To undo, set `enable = false` and deploy. Revocation is not wired up, so this
   is the only way back.

## Enrolling workstations and phones

`pki enroll <host> <user>` issues (or renews) the client leaf `<host>-<user>`
under the client CA, subject `CN=<user>@<host>` unless `--cn` says otherwise,
one year by default. nixos/tls.nix declares one certificate per user
(`mine.tls.clientCert.users`, `[ "mx" ]` on workstations), and enroll writes
exactly that user's three agenix secrets straight into
`external/private/secrets/host/<host>/mine-tls/`: `client-<user>-chain.age`,
`client-<user>-key.age` and `client-<user>-p12.age` (the idents
`client-<user>-chain`, `client-<user>-key` and `client-<user>-p12` of module
`mine.tls`). The user must be a Linux user name (`^[a-z_][a-z0-9_-]*$`, at
most 32 characters), since it goes into the file and ledger names. Each user
has its own ledger name, so enrolling a second user on a host issues a new
leaf instead of renewing the first user's. Every secret is age-encrypted to
the master pubkey, like `age -R external/private/secrets/master.pub`, and the
plaintext key only ever exists in memory and in the pipes to openssl and age.
The PKCS#12 has an empty password, because `home.mine.clientCerts` imports it
with `pk12util -W ""` when `p12PasswordFile` is null. Then:

```
nix run .#agenix-rekey-sub -- rekey -a
git -C external/private add secrets/host/<host>/mine-tls secrets/pki/client secrets/rekeyed
# deploy <host>; the switch reruns the import, check it on <host>, as <user>:
systemctl --user status nssdb.service
```

The import is the user unit `nssdb.service` (home/nssdb.nix, fed by
home/clientCerts.nix). The rekeyed secrets' file names are its restart triggers
(`mine.tls.clientCert.files.<user>.restartTriggers`), so the switch that deploys
a renewed bundle reruns it, and it replaces the old certificate and key in the
Firefox profiles and the shared `~/.pki/nssdb`. No manual restart is needed.

Leaves enrolled before enroll took a user sit in the client ledger under the
bare host name (`ignis`, `solis`). They stay valid until they expire, and
`pki status`, `pki revoke` and `pki gencrl` handle them as before. The next
`pki enroll <host> mx` records `<host>-mx` as a new name rather than a renewal,
and prints the `pki revoke <host> --serial ... --ca client` line for the old
entry. Run it, then `pki gencrl --ca client`, once the new certificate is
deployed and imported.

A phone bundle is about 7.3 KB, because the intermediate carries an ML-DSA-87
signature, so it does not fit into a QR code (about 2.9 KB at most). `pki
enroll-phone <name>` issues the leaf `<name>`, packs it with the key into a
PKCS#12 in memory under a random password (16 characters, grouped like
`k7mq-4tzp-x2rb-9hcw`, the dashes included), and serves it once over plain
HTTP at `http://<addr>:<port>/<random token>/<name>.p12`. It prints a QR code
of that URL, the password and the install steps. A wrong path gets 404 and
does not use up the download. The server exits after the first complete
download, or after `--timeout` seconds (600 by default). In that case the
certificate is recorded but its key is gone, so revoke it as printed and run
the command again. Nothing private is written to disk.

The address is the one global RFC 1918 address outside `wg*`/`tun*`
interfaces. With none or several, the command lists them and asks for
`--address`. The phone must reach the port, so open it on the workstation first (the rule
is gone after a reboot or a firewall restart):
`sudo nft add rule inet nixos-fw input-allow ip saddr 192.168.0.0/16 tcp dport 47321 accept`.
`--legacy` encrypts the bundle with 3DES and a SHA-1 MAC, for Android releases
that reject OpenSSL 3's AES-256 default.

On the phone: Settings -> Security -> Encryption & credentials -> Install a
certificate -> VPN & app user certificate, pick the file and enter the
password. Then pick the certificate in the app that asks for it.

`pki status` lists each CRL's next update and the newest generation of every
name. It also lists each older generation that is still valid, so a renewal
overlap is visible, and marks the generation held by the stable paths. `--all`
adds revoked and expired generations. The intended lifetimes are 90 days for
certificates in systems that can script a re-issue, and one year for those a
browser holds.

Files here are public: `root-ca.pem`, `client-ca.pem`, `crl.pem`,
`client-crl.pem` (served at `pki.<domain>`, see hosts/lux/pki.nix) and
`ca-config.json` (profiles). The CA keys, one ledger per issuer, the issued
certs and their chains live in `external/private/secrets/pki/`. The root's key
and ledger keep the flat paths they always had (`root-ca-key.age`,
`issued-certs.json`). Every other CA gets a subdirectory named after it:
`client/client-ca-key.age` and `client/issued-certs.json`.

The CRL and issuer URLs inside a leaf point at the CA that signed it. A
root-signed leaf gets `.../crl.pem` and `.../root-ca.pem`. A client leaf gets
`.../client-crl.pem` and `.../client-ca.pem`.

`pki issue` writes three stable files into that CA's `issued/` directory. The
first is `<name>.pem`, the newest leaf. The second is `<name>-key.pem`,
plaintext, so delete it after install. The third is `<name>-chain.pem`: the
newest leaf followed by the issuing CA's certificate. Hand the chain file and
the key to a mutual-TLS client.

It also writes `issued/<name>/<serial>.pem`, the public certificate of each
generation. A renewal adds a generation and leaves the older public certificate
there, so it can be inspected or installed without reading the ledger. Old
private keys are never kept. The ledger holds every generation under the name,
newest last, with its serial, validity and revocation state.

A Caddy vhost takes a leaf from here: set
`mine.services.caddyProxy.routes.<name>.cert = "self"`. On lux the vhost then
serves `/persist/data/caddy/pki/<hostname>/cert.pem` and `key.pem` from the same
directory. Put the leaf and `pki/root-ca.pem` into `cert.pem`, so a client needs
no AIA fetch. To renew, run `pki issue` again with the same name and reload
caddy. The stable path now holds the new generation. The old one stays valid
until it expires.
