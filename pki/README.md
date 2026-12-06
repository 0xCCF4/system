# pki/

Private CA: one root, no intermediate, signed and managed offline with
`pki` (pkgs/pki, plain OpenSSL >= 3.5). The root is **ML-DSA-87** by default;
leaves get a P-384 key by default (`--key-algo rsa4096` for devices without
ECDSA). Revocation is **CRL-only**, there is no OCSP.

| Command | Does |
|---|---|
| `pki init [--key-algo mldsa87\|p384] [--expire 10y]` | bootstrap the CA (once per root) |
| `pki issue <name> --cn ... [--san ...] [--key-algo ...] [--expire ...]` | issue/renew a leaf cert |
| `pki revoke <name> [--reason ...]` | mark revoked in the ledger (no CA key) |
| `pki gencrl [--expire 365d]` | sign a new CRL; re-run before its next update (`pki status` warns) |
| `pki status` | CRL next update, certs + days-to-expiry |

Files here are public: `root-ca.pem`, `crl.pem` (served at `pki.<domain>`,
see hosts/lux/pki.nix) and `ca-config.json` (profiles). The CA key, the
ledger and issued certs live in `external/private/secrets/pki/`.
