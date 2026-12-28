"""Thin wrapper around the `age` CLI, used for the CA keys and for the
client material `pki enroll` writes into a host's agenix secrets.

The CA keys are the key material this tool keeps at rest. They're never
written in plaintext: `root.init()` encrypts each one the moment
it is generated, and `root.issue()`/`root.gencrl()` decrypt one only into
memory (and the pipe to `openssl`, see openssl.py) for the duration of a
single signing call.

Integration-shaped: no unit tests call the real
`age` binary; exercised end-to-end as part of manual verification
instead.
"""

from __future__ import annotations

import subprocess
from pathlib import Path


def encrypt(*, recipients: list[str], plaintext: str | bytes) -> bytes:
    """Encrypt `plaintext` to every recipient in `recipients` (each an age
    public key or an ssh public key, anything `age -r` accepts), returning
    the encrypted bytes. `plaintext` is text (a PEM) or raw bytes (a PKCS#12
    bundle); either way it goes to `age` on stdin, never through a file.

    Raises ValueError for an empty recipient list -- `age` invoked with no
    `-r` at all doesn't error the way you'd want here (it can read
    recipients from stdin instead), so this is caught explicitly rather
    than risk silently encrypting to nobody.
    """
    if not recipients:
        raise ValueError("encrypt() requires at least one recipient")
    args = ["age"]
    for recipient in recipients:
        args += ["-r", recipient]
    payload = plaintext if isinstance(plaintext, bytes) else plaintext.encode()
    result = subprocess.run(args, input=payload, capture_output=True, check=True)
    return result.stdout


def decrypt(*, identity: Path, ciphertext_path: Path) -> str:
    """Decrypt an age-encrypted file with `identity` (a private key file
    -- age or ssh format, anything `age -i` accepts), returning the
    plaintext as a string.

    Callers must not write the return value to disk -- pass it to
    whatever needs it (e.g. cfssl.sign's `extra_env`) directly instead.
    """
    result = subprocess.run(
        ["age", "-d", "-i", str(identity), str(ciphertext_path)],
        capture_output=True,
        check=True,
    )
    return result.stdout.decode()
