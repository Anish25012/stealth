"""Database keys and recovery codes.

The database key lives in the OS keychain. If that is lost (reinstalled OS, new computer) the
evidence trail would go with it, so a copy is wrapped under a recovery code the person writes down.
The wrapped copy sits beside the database and is useless without the code.
"""

from __future__ import annotations

import base64
import json
import os
import secrets as pysecrets
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from stealth.core.errors import DatabaseKeyError, ProfileError
from stealth.core.secrets import SecretStore
from stealth.db.connection import KEY_BYTES

# Crockford-style alphabet: no I, L, O or U, so a code copied by hand can't be misread.
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CODE_LENGTH = 25  # 125 bits
_SCRYPT = {"length": 32, "n": 2**15, "r": 8, "p": 1}


def key_name(profile_id: str) -> str:
    return f"db-key:{profile_id}"


def pending_key_name(profile_id: str) -> str:
    """Where a new key waits while the database is being re-keyed, so a crash can't lose it."""
    return f"db-key-pending:{profile_id}"


def previous_key_name(profile_id: str) -> str:
    """Where the old key waits until a new recovery code is fully in place, so a change that
    stops half-way can be undone and the code the person holds keeps working."""
    return f"db-key-previous:{profile_id}"


def new_db_key() -> bytes:
    return os.urandom(KEY_BYTES)


def new_recovery_code() -> str:
    """A code like `7K2QF-...`, in five groups of five."""
    raw = "".join(pysecrets.choice(_ALPHABET) for _ in range(_CODE_LENGTH))
    return "-".join(raw[i : i + 5] for i in range(0, _CODE_LENGTH, 5))


def _normalise(code: str) -> str:
    return code.replace("-", "").replace(" ", "").upper()


def _derive(code: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, **_SCRYPT).derive(_normalise(code).encode())


def wrap_key(db_key: bytes, code: str, path: Path) -> None:
    """Save `db_key`, encrypted under the recovery code, to `path`."""
    salt, nonce = os.urandom(16), os.urandom(12)
    sealed = AESGCM(_derive(code, salt)).encrypt(nonce, db_key, None)
    body = {k: base64.b64encode(v).decode() for k, v in (("s", salt), ("n", nonce), ("c", sealed))}
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(body))
        handle.flush()
        os.fsync(handle.fileno())  # on the disk, not just on its way there, before it's relied on


def unwrap_key(code: str, path: Path) -> bytes:
    """Recover the database key from `path` using the recovery code."""
    if not path.exists():
        raise ProfileError("This profile has no recovery file.")
    return unwrap_text(code, path.read_text("utf-8"))


def unwrap_text(code: str, wrapped: str) -> bytes:
    """Recover the database key from the contents of a `key.wrapped` file."""
    try:
        body = {k: base64.b64decode(v) for k, v in json.loads(wrapped).items()}
    except (ValueError, AttributeError) as exc:
        raise ProfileError("This profile's recovery file is damaged.") from exc
    try:
        return AESGCM(_derive(code, body["s"])).decrypt(body["n"], body["c"], None)
    except InvalidTag as exc:
        raise DatabaseKeyError(
            "That recovery code doesn't match this profile.",
            hint="Check each character. Letters I, L, O and U are never used.",
        ) from exc


def load_db_key(store: SecretStore, profile_id: str) -> bytes:
    """Fetch a profile's database key from the keychain."""
    try:
        value = store.get(key_name(profile_id))
    except ValueError:  # an entry the password store can't even read back as text
        value = ""
    if value is None:
        raise DatabaseKeyError(
            "This profile's key isn't in your computer's password store.",
            hint="Restore it with the recovery code you saved during setup.",
        )
    try:
        key = bytes.fromhex(value)
    except ValueError:
        key = b""
    if len(key) != KEY_BYTES:
        raise DatabaseKeyError(
            "This profile's key in your computer's password store is damaged.",
            hint="Restore it with the recovery code you saved during setup.",
        )
    return key


def save_db_key(store: SecretStore, profile_id: str, key: bytes) -> None:
    store.set(key_name(profile_id), key.hex())
