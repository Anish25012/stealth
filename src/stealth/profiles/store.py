"""Profiles: one person each, one encrypted database each.

Keeping each person in their own database makes separation physical: one profile's code path
cannot read another's rows, and deleting a person means deleting a folder. `index.json` holds only
opaque ids, so nothing personal is readable without a key.
"""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlcipher3

from stealth.core import clock, paths
from stealth.core.errors import DatabaseKeyError, ProfileError
from stealth.core.secrets import SecretStore
from stealth.db import events
from stealth.db.connection import Connection, migrate, open_db
from stealth.profiles import keys
from stealth.profiles.models import DEFAULT_SETTINGS, MailAccount, Person, Settings

CONSENT_WORDING_VERSION = "1"


@dataclass
class Profile:
    """An open profile. Use it through `ProfileStore.open` so the database gets closed."""

    id: str
    folder: Path
    conn: Connection
    secrets: SecretStore

    @property
    def outbox(self) -> Path:
        return paths.ensure_private_dir(self.folder / "outbox")

    @property
    def evidence(self) -> Path:
        return paths.ensure_private_dir(self.folder / "evidence")

    # Person ---------------------------------------------------------------------------------

    def person(self) -> Person:
        row = self.conn.execute("SELECT * FROM person").fetchone()
        if row is None:
            raise ProfileError("This profile has no personal details yet.")
        values: dict[str, list[str]] = {"name": [], "email": [], "address": [], "phone": []}
        for item in self.conn.execute("SELECT kind, value FROM identifier ORDER BY id"):
            values[item["kind"]].append(item["value"])
        return Person(
            display_name=row["display_name"],
            country=row["country"],
            names=values["name"],
            emails=values["email"],
            addresses=values["address"],
            phones=values["phone"],
            date_of_birth=row["date_of_birth"],
            dob_opt_in=bool(row["dob_opt_in"]),
        )

    def save_person(self, person: Person) -> None:
        """Replace the stored personal details."""
        self.conn.execute("BEGIN")
        try:
            self.conn.execute("DELETE FROM person")
            self.conn.execute(
                "INSERT INTO person (id, display_name, country, date_of_birth, dob_opt_in) "
                "VALUES (1, ?, ?, ?, ?)",
                (
                    person.display_name,
                    person.country,
                    person.date_of_birth,
                    int(person.dob_opt_in),
                ),
            )
            self.conn.execute("DELETE FROM identifier")
            for kind, items in (
                ("name", person.names),
                ("email", person.emails),
                ("address", person.addresses),
                ("phone", person.phones),
            ):
                for value in dict.fromkeys(items):
                    self.conn.execute(
                        "INSERT INTO identifier (kind, value) VALUES (?, ?)", (kind, value)
                    )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def record_consent(self, subject_name: str, given_by: str, method: str) -> None:
        self.conn.execute(
            "INSERT INTO consent (subject_name, given_by, method, wording_version, given_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (subject_name, given_by, method, CONSENT_WORDING_VERSION, clock.now().isoformat()),
        )
        events.append(self.conn, "consent_recorded", subject=subject_name, given_by=given_by)

    def consents(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM consent ORDER BY id")]

    # Settings -------------------------------------------------------------------------------

    def settings(self) -> Settings:
        stored = {
            r["key"]: json.loads(r["value"])
            for r in self.conn.execute("SELECT key, value FROM setting")
        }
        return Settings(**{**DEFAULT_SETTINGS, **stored})

    def save_settings(self, **changes: Any) -> None:
        for key, value in changes.items():
            if key not in DEFAULT_SETTINGS:
                raise ProfileError(f"Unknown setting: {key}")
            self.conn.execute(
                "INSERT INTO setting (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )

    # Mail account ---------------------------------------------------------------------------

    def mail_account(self) -> MailAccount | None:
        row = self.conn.execute("SELECT * FROM mail_account").fetchone()
        if row is None:
            return None
        return MailAccount(**{k: row[k] for k in row.keys() if k != "id"})  # noqa: SIM118

    def save_mail_account(self, account: MailAccount, password: str | None = None) -> None:
        """Store mail settings. The password goes to the keychain, never the database."""
        self.conn.execute("DELETE FROM mail_account")
        self.conn.execute(
            "INSERT INTO mail_account (id, provider, address, smtp_host, smtp_port, smtp_security,"
            " imap_host, imap_port, imap_security, username, is_own_mailbox)"
            " VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                account.provider,
                account.address,
                account.smtp_host,
                account.smtp_port,
                account.smtp_security,
                account.imap_host,
                account.imap_port,
                account.imap_security,
                account.username,
                int(account.is_own_mailbox),
            ),
        )
        if password is not None:
            self.secrets.set(self.mail_secret_name, password)

    @property
    def mail_secret_name(self) -> str:
        return f"mail-password:{self.id}"


def _rekey(conn: Connection, key: bytes) -> None:
    """Re-encrypt the whole database under `key`."""
    # SQLCipher re-encrypts every page. Leave WAL mode first, so no page stays in the
    # write-ahead log under the old key; `open_db` turns it back on next time.
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
    except sqlcipher3.OperationalError as exc:
        raise ProfileError(
            "Stealth is using this profile right now.",
            hint="Quit the Stealth app (right-click its icon by the clock, then Quit), "
            "then try again.",
        ) from exc
    conn.execute(f"""PRAGMA rekey = "x'{key.hex()}'" """)


class ProfileStore:
    """Creates, opens and deletes profiles under the app-data folder."""

    def __init__(self, secrets: SecretStore, home: Path | None = None) -> None:
        self.secrets = secrets
        self.home = home or paths.app_home()
        self.root = paths.profiles_dir(self.home)
        self.index_path = self.home / "index.json"

    def _read_index(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return {"profiles": [], "active": None}
        data: dict[str, Any] = json.loads(self.index_path.read_text("utf-8"))
        return data

    def _write_index(self, index: dict[str, Any]) -> None:
        paths.ensure_private_dir(self.home)
        temp = self.index_path.with_suffix(".tmp")
        temp.write_text(json.dumps(index, indent=2), encoding="utf-8")
        temp.replace(self.index_path)

    def list_ids(self) -> list[str]:
        return list(self._read_index()["profiles"])

    def active_id(self) -> str:
        index = self._read_index()
        if not index["active"]:
            raise ProfileError("There's no profile yet.", hint="Run `stealth init` to create one.")
        return str(index["active"])

    def set_active(self, profile_id: str) -> None:
        index = self._read_index()
        if profile_id not in index["profiles"]:
            raise ProfileError(f"No profile with id {profile_id}.")
        self._write_index({**index, "active": profile_id})

    def create(self) -> tuple[str, str]:
        """Create an empty profile. Returns (id, recovery code); the code is shown only once."""
        profile_id = uuid.uuid4().hex[:12]
        paths.ensure_private_dir(self.home)
        paths.ensure_private_dir(self.root)
        folder = paths.ensure_private_dir(self.root / profile_id)
        db_key = keys.new_db_key()
        code = keys.new_recovery_code()
        keys.save_db_key(self.secrets, profile_id, db_key)
        keys.wrap_key(db_key, code, folder / "key.wrapped")
        conn = open_db(folder / "stealth.db", db_key)
        migrate(conn)
        conn.close()
        index = self._read_index()
        index["profiles"].append(profile_id)
        index["active"] = index["active"] or profile_id
        self._write_index(index)
        return profile_id, code

    @contextmanager
    def open(self, profile_id: str | None = None) -> Iterator[Profile]:
        """Open a profile (the active one by default), applying any pending migrations."""
        pid = profile_id or self.active_id()
        folder = self.root / pid
        if pid not in self.list_ids() or not folder.exists():
            raise ProfileError(f"No profile with id {pid}.")
        conn = self._unlock(pid, folder)
        try:
            migrate(conn)
            yield Profile(id=pid, folder=folder, conn=conn, secrets=self.secrets)
        finally:
            conn.close()

    def _unlock(self, profile_id: str, folder: Path) -> Connection:
        """Open the database with the keychain's key, first undoing a change of recovery code
        that stopped half-way."""
        self._undo_unfinished_rotation(profile_id, folder)
        try:
            return open_db(folder / "stealth.db", keys.load_db_key(self.secrets, profile_id))
        except DatabaseKeyError:
            pending = self.secrets.get(keys.pending_key_name(profile_id))
            if pending is None:
                raise
            # Left by an earlier version, which kept no way back: the database took the new key
            # when Stealth stopped. Finish the switch, so the data at least opens here.
            conn = open_db(folder / "stealth.db", bytes.fromhex(pending))
            keys.save_db_key(self.secrets, profile_id, bytes.fromhex(pending))
            self.secrets.delete(keys.pending_key_name(profile_id))
            return conn

    def _undo_unfinished_rotation(self, profile_id: str, folder: Path) -> None:
        """Put things back as they were if a new recovery code never took effect.

        The new code is shown to the person only once everything is in place, and the last step
        is swapping in the new recovery file (`key.wrapped.new` becomes `key.wrapped`). So while
        `key.wrapped.new` is still there, the code the person holds is the old one, and the
        recovery file and every backup must keep matching it: the database goes back under the
        old key. Without this, no code the person knows would open the next backup.
        """
        waiting = folder / "key.wrapped.new"
        previous = self.secrets.get(keys.previous_key_name(profile_id))
        pending = self.secrets.get(keys.pending_key_name(profile_id))
        if not waiting.exists():
            if previous is not None:
                # The swap happened: the new code is the one. Only tidying was left.
                self.secrets.delete(keys.previous_key_name(profile_id))
                if pending is not None:
                    self.secrets.delete(keys.pending_key_name(profile_id))
            return
        if previous is None:
            return  # nothing to go back to (see `_unlock`)
        old_key = bytes.fromhex(previous)
        database = folder / "stealth.db"
        candidates = [old_key, keys.load_db_key(self.secrets, profile_id)]
        if pending is not None:
            candidates.append(bytes.fromhex(pending))
        for key in candidates:
            try:
                conn = open_db(database, key)
            except DatabaseKeyError:
                continue
            try:
                if key != old_key:
                    _rekey(conn, old_key)
            finally:
                conn.close()
            break
        else:
            raise DatabaseKeyError(
                "Stealth couldn't unlock this profile's data.",
                hint="If you moved to a new computer, restore it with your recovery code.",
            )
        keys.save_db_key(self.secrets, profile_id, old_key)
        waiting.unlink()
        if pending is not None:
            self.secrets.delete(keys.pending_key_name(profile_id))
        self.secrets.delete(keys.previous_key_name(profile_id))

    def rotate_recovery(self, profile_id: str) -> str:
        """A new recovery code, and a new database key under it. Returns the code, shown once.

        The old code stops working for this computer's recovery file. It still opens any backup
        made before now, which carries the old wrapped key, but such a backup holds the old
        database key: it doesn't open the database from now on, nor any later backup, which is
        sealed under the new key. Callers delete the old backups (`backup.replace_all`).

        If Stealth stops before the end, the next time the profile is opened everything goes
        back under the old key, so the old code keeps working (`_undo_unfinished_rotation`).
        """
        if profile_id not in self.list_ids():
            raise ProfileError(f"No profile with id {profile_id}.")
        folder = self.root / profile_id
        self._undo_unfinished_rotation(profile_id, folder)  # an earlier try that stopped
        old_key = keys.load_db_key(self.secrets, profile_id)
        new_key = keys.new_db_key()
        code = keys.new_recovery_code()
        pending = folder / "key.wrapped.new"
        conn = open_db(folder / "stealth.db", old_key)
        try:
            keys.wrap_key(new_key, code, pending)
            self.secrets.set(keys.previous_key_name(profile_id), old_key.hex())
            self.secrets.set(keys.pending_key_name(profile_id), new_key.hex())
            try:
                _rekey(conn, new_key)
            except ProfileError:
                # Something else has the profile open. Nothing has changed yet: undo and say so.
                self.secrets.delete(keys.pending_key_name(profile_id))
                self.secrets.delete(keys.previous_key_name(profile_id))
                pending.unlink()
                raise
        finally:
            conn.close()
        keys.save_db_key(self.secrets, profile_id, new_key)
        pending.replace(folder / "key.wrapped")  # from here on, the new code is the one
        self.secrets.delete(keys.pending_key_name(profile_id))
        self.secrets.delete(keys.previous_key_name(profile_id))
        return code

    def adopt(self, profile_id: str, db_key: bytes) -> None:
        """List a profile folder that was put back from a backup, and keep its key.

        The database is opened first, so a folder that doesn't match the key is never listed.
        """
        conn = open_db(self.root / profile_id / "stealth.db", db_key)
        try:
            migrate(conn)
        finally:
            conn.close()
        keys.save_db_key(self.secrets, profile_id, db_key)
        index = self._read_index()
        if profile_id not in index["profiles"]:
            index["profiles"].append(profile_id)
        index["active"] = profile_id
        self._write_index(index)

    def restore_key(self, profile_id: str, code: str) -> None:
        """Put a profile's key back in the keychain using its recovery code."""
        key = keys.unwrap_key(code, self.root / profile_id / "key.wrapped")
        keys.save_db_key(self.secrets, profile_id, key)

    def delete(self, profile_id: str) -> None:
        """Permanently remove a profile, its evidence and its keys."""
        if profile_id not in self.list_ids():
            raise ProfileError(f"No profile with id {profile_id}.")
        shutil.rmtree(self.root / profile_id)
        self.secrets.delete(keys.key_name(profile_id))
        self.secrets.delete(keys.pending_key_name(profile_id))
        self.secrets.delete(keys.previous_key_name(profile_id))
        self.secrets.delete(f"mail-password:{profile_id}")
        self.secrets.delete(f"hibp-api-key:{profile_id}")
        index = self._read_index()
        index["profiles"].remove(profile_id)
        if index["active"] == profile_id:
            index["active"] = index["profiles"][0] if index["profiles"] else None
        self._write_index(index)
