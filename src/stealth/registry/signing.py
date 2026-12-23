"""Signatures on what Stealth downloads and trusts: the broker list and its own updates.

A checksum published next to a file proves nothing: anyone who can change one can change the
other. So both are signed with ed25519, each with a key of its own that does nothing else:

- the broker list, checked by `updater.py` before a downloaded list is used;
- each release's `SHA256SUMS`, checked by `stealth_app/app_update.py` before an update is installed.

The public keys below ship inside the app. Each private key lives only in a GitHub Actions
environment that one workflow can use (`broker-list` and `release-signing`), with no other copy.
If one is ever lost, a new key goes into the next version, which is then installed by hand.
"""

from __future__ import annotations

import base64
import binascii

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

BROKER_LIST_PUBLIC_KEY = "rUcQfVdCD/BOmrxFZLSNyAl1XdRBMp0vpHegrJ/oC/k="
UPDATE_PUBLIC_KEY = "3dURz67XuRS5dqONqJpc/PTK+ORtyu7/j3lifPHuBT0="


def verify(data: bytes, signature: str | bytes, public_key: str) -> bool:
    """Whether `signature` (base64) is that key's signature of exactly these bytes."""
    try:
        raw = base64.b64decode(signature.strip(), validate=True)
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key))
        key.verify(raw, data)
    except (InvalidSignature, ValueError, binascii.Error):
        return False
    return True


def sign(data: bytes, private_key: str) -> str:
    """A base64 signature of these bytes. Used by the signing tools in CI."""
    # Windows PowerShell adds a byte order mark when it pipes text to another program, so a
    # secret set with `Get-Content key.txt | gh secret set` arrives with one in front.
    cleaned = private_key.replace("﻿", "").strip()
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(cleaned))
    return base64.b64encode(key.sign(data)).decode("ascii")
