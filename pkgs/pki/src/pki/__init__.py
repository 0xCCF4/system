"""openssl-backed internal PKI tooling (ML-DSA capable, needs OpenSSL >= 3.5).

Architecture: one root CA, no intermediate. Its key lives fully offline
(age-encrypted to an operator identity, never resident on any running host,
see root.py) and signs leaf certs and the CRL in explicit, local `pki` runs
only -- never automatically or over the network. Revocation is CRL-only;
lux just serves the root cert and the CRL as static files.
"""

__version__ = "0.1.0"
