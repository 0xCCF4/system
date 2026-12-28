"""openssl-backed internal PKI tooling (ML-DSA capable, needs OpenSSL >= 3.5).

Architecture: one root CA, plus one `client` intermediate that it signs
(see ca.py -- the intermediate has a classical key because an OpenSSL TLS 1.3
client will not send a client certificate whose issuer signature is ML-DSA-87).
Every CA key lives fully offline (age-encrypted to an operator identity, never
resident on any running host, see root.py) and signs certs and its own CRL in
explicit, local `pki` runs only -- never automatically or over the network.
Revocation is CRL-only; lux just serves the public certificates and the CRLs as
static files.
"""

__version__ = "0.1.0"
