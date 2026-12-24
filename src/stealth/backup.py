"""Encrypted backups of a profile, kept in the person's Google Drive, and putting one back.

A backup is the whole profile folder (the database, the evidence emails and the recovery file),
zipped and then sealed with AES-256-GCM under a key derived from the profile's database key. Google
only ever holds ciphertext. To open one on a new computer you need the recovery code: it unlocks
the database key, which is carried inside the backup wrapped under that code (the same
`key.wrapped` that sits beside the database), and the database key unlocks the rest.

The Google sign-in itself (the refresh token) is never in a backup: it stays in the computer's
keychain. Restoring needs a fresh Google sign-in anyway, to fetch the backup.

On Google sign-in, the desktop app makes one a week (`due`), and keeps the newest `KEEP`.
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from stealth import __version__
from stealth.core import clock, paths
from stealth.core.errors import ProfileError, StealthError
from stealth.mail.google_drive import StoredFile
from stealth.profiles import keys
from stealth.profiles.models import GOOGLE_PROVIDER
from stealth.profiles.store import RECOVERY_LOCK, Profile, ProfileStore

MAGIC = b"STEALTH-BACKUP\n"
FORMAT = 1
PREFIX = "stealth-backup-"
SUFFIX = ".bin"
EVERY = timedelta(days=7)
RETRY = timedelta(days=1)
KEEP = 5
_SKIP_DIRS = {"outbox"}  # dry-run previews: remade whenever they're wanted
_SKIP_SUFFIXES = ("-shm",)


class BackupStore(Protocol):
    """Where backups live. In the app, the hidden app folder in Google Drive."""

    def upload(self, name: str, data: bytes) -> str: ...

    def files(self, prefix: str = "") -> list[StoredFile]: ...

    def download(self, file_id: str) -> bytes: ...

    def delete(self, file_id: str) -> None: ...


@dataclass(frozen=True)
class Found:
    """A backup on Google Drive, as listed for restoring."""

    file: StoredFile
    profile_id: str


# Sealing ------------------------------------------------------------------------------------


def _backup_key(db_key: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"stealth backup v1").derive(
        db_key
    )


def _zip_folder(folder: Path) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(folder.rglob("*")):
            relative = path.relative_to(folder)
            if not path.is_file() or relative.parts[0] in _SKIP_DIRS:
                continue
            if path.name.endswith(_SKIP_SUFFIXES) or path.name == RECOVERY_LOCK:
                continue  # the lock is no data, and can't be read while a change of code holds it
            archive.write(path, relative.as_posix())
    return buffer.getvalue()


def seal(profile: Profile) -> bytes:
    """The whole profile, encrypted. Call with nothing else writing to it (the app's lock)."""
    # Fold the write-ahead log into the database file, so the copy has everything.
    profile.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db_key = keys.load_db_key(profile.secrets, profile.id)
    wrapped = (profile.folder / "key.wrapped").read_text("utf-8")
    nonce = os.urandom(12)
    header = json.dumps(
        {
            "format": FORMAT,
            "profile": profile.id,
            "made_at": clock.now().isoformat(),
            "app": __version__,
            "wrapped": wrapped,
            "nonce": nonce.hex(),
        }
    ).encode()
    sealed = AESGCM(_backup_key(db_key)).encrypt(nonce, _zip_folder(profile.folder), header)
    return MAGIC + len(header).to_bytes(4, "big") + header + sealed


def _parse(data: bytes) -> tuple[dict[str, str | int], bytes, bytes]:
    if not data.startswith(MAGIC):
        raise ProfileError("That file isn't a Stealth backup.")
    rest = data[len(MAGIC) :]
    size = int.from_bytes(rest[:4], "big")
    header_bytes = rest[4 : 4 + size]
    try:
        header = json.loads(header_bytes)
    except ValueError as exc:
        raise ProfileError("That Stealth backup is damaged.") from exc
    if header.get("format") != FORMAT:
        raise ProfileError(
            "That backup was made by a newer Stealth.", hint="Update Stealth, then try again."
        )
    return header, header_bytes, rest[4 + size :]


def profile_of(data: bytes) -> str:
    """The profile id a backup belongs to, readable without the recovery code."""
    return str(_parse(data)[0]["profile"])


def _safe_members(archive: zipfile.ZipFile, folder: Path) -> list[zipfile.ZipInfo]:
    members = []
    for info in archive.infolist():
        name = PurePosixPath(info.filename)
        if name.is_absolute() or ".." in name.parts or ":" in info.filename:
            raise ProfileError("That Stealth backup is damaged.", hint="It has a file outside it.")
        if not (folder / Path(*name.parts)).resolve().is_relative_to(folder.resolve()):
            raise ProfileError("That Stealth backup is damaged.", hint="It has a file outside it.")
        members.append(info)
    return members


def open_backup(store: ProfileStore, data: bytes, code: str) -> str:
    """Put a backup back as a profile on this computer, and make it the active one.

    Returns the profile id. Refuses if that profile is already here, so nothing is overwritten.
    """
    header, header_bytes, sealed = _parse(data)
    profile_id = str(header["profile"])
    if not profile_id.isalnum():
        raise ProfileError("That Stealth backup is damaged.")
    db_key = keys.unwrap_text(code, str(header["wrapped"]))
    try:
        plain = AESGCM(_backup_key(db_key)).decrypt(
            bytes.fromhex(str(header["nonce"])), sealed, header_bytes
        )
    except (InvalidTag, ValueError) as exc:
        raise ProfileError("That Stealth backup is damaged or incomplete.") from exc

    folder = store.root / profile_id
    if profile_id in store.list_ids() or folder.exists():
        raise ProfileError(
            "That profile is already on this computer.",
            hint="Nothing was changed. To use the backup instead, delete it under People first.",
        )
    # Files an earlier delete of this profile couldn't clear would outlive it for ever beside
    # the folder put back; if they still won't go, the next start or delete clears them.
    store.clear_leftovers(profile_id)
    paths.ensure_private_dir(store.home)
    paths.ensure_private_dir(store.root)
    paths.ensure_private_dir(folder)
    try:
        with zipfile.ZipFile(io.BytesIO(plain)) as archive:
            archive.extractall(folder, members=_safe_members(archive, folder))
        store.adopt(profile_id, db_key)
    except Exception:
        paths.remove_folder(folder)  # never leave half a profile behind
        raise
    return profile_id


# Google Drive -------------------------------------------------------------------------------


def file_name(profile_id: str, when: datetime) -> str:
    return f"{PREFIX}{profile_id}-{when.strftime('%Y%m%dT%H%M%SZ')}{SUFFIX}"


def _profile_from_name(name: str) -> str | None:
    if not (name.startswith(PREFIX) and name.endswith(SUFFIX)):
        return None
    middle = name[len(PREFIX) : -len(SUFFIX)]
    profile_id, _, _stamp = middle.rpartition("-")
    return profile_id or None


def available(where: BackupStore) -> list[Found]:
    """Every backup on Drive, newest first."""
    found = []
    for item in where.files(PREFIX):
        profile_id = _profile_from_name(item.name)
        if profile_id:
            found.append(Found(item, profile_id))
    return found


def newest_per_profile(where: BackupStore) -> list[Found]:
    seen: dict[str, Found] = {}
    for item in available(where):
        seen.setdefault(item.profile_id, item)
    return list(seen.values())


def can_back_up(profile: Profile) -> bool:
    account = profile.mail_account()
    return account is not None and account.provider == GOOGLE_PROVIDER


def due(profile: Profile, now: datetime) -> bool:
    """A weekly backup is due: on, signed in with Google, and a week since the last one tried."""
    settings = profile.settings()
    if not settings.backup_drive or not can_back_up(profile):
        return False
    if settings.last_backup_try is None:
        return True
    tried = datetime.fromisoformat(settings.last_backup_try)
    failed = settings.last_backup is None or settings.last_backup < settings.last_backup_try
    # A week after the last one, or a day after one that didn't work (often just no internet).
    return now - tried >= (RETRY if failed else EVERY)


def back_up(profile: Profile, where: BackupStore) -> StoredFile:
    """Make a backup now, upload it, and trim old ones. Records the result in settings."""
    now = clock.now()
    profile.save_settings(last_backup_try=now.isoformat())
    try:
        data = seal(profile)
        name = file_name(profile.id, now)
        file_id = where.upload(name, data)
        mine = [f.file for f in available(where) if f.profile_id == profile.id]
        for old in mine[KEEP:]:
            where.delete(old.id)
    except StealthError as exc:
        profile.save_settings(last_backup_result=exc.message)
        raise
    profile.save_settings(
        last_backup=now.isoformat(),
        last_backup_result=f"Backed up to your Google Drive ({len(data) // 1024 + 1} KB).",
    )
    return StoredFile(file_id, name, now, len(data))


def replace_all(profile: Profile, where: BackupStore) -> int:
    """After a new recovery code: delete every backup of this profile, then make a fresh one.

    Old backups carry the old wrapped key, so the old code would still open them. Returns how
    many were deleted.
    """
    old = [f.file for f in available(where) if f.profile_id == profile.id]
    back_up(profile, where)  # first, so a failed upload never leaves no backup at all
    still_there = {f.file.id for f in available(where)}  # back_up may have trimmed some
    for item in old:
        if item.id in still_there:
            where.delete(item.id)
    return len(old)
