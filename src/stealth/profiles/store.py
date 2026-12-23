"""Profiles: one person each, one encrypted database each.

Keeping each person in their own database makes separation physical: one profile's code path
cannot read another's rows, and deleting a person means deleting a folder. `index.json` holds only
opaque ids, so nothing personal is readable without a key.
"""

from __future__ import annotations

import json
import logging
import shutil
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlcipher3

from stealth.core import clock, paths
from stealth.core.errors import DatabaseKeyError, ProfileError, StealthError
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


log = logging.getLogger("stealth.profiles")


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


def _opens(database: Path, key: bytes) -> bool:
    """Whether `key` really unlocks the database. SQLCipher answers "ok" to a change of key
    even when it couldn't re-encrypt anything (no room for its journal, say), so a new key is
    never trusted, and an old one never thrown away, until this says so."""
    try:
        open_db(database, key).close()
    except (DatabaseKeyError, sqlcipher3.Error):
        return False
    return True


def _reads_back(path: Path, code: str, key: bytes) -> bool:
    """Whether the recovery file at `path` really gives `key` back for `code`."""
    try:
        return keys.unwrap_key(code, path) == key
    except (StealthError, OSError, ValueError, KeyError):
        return False


RECOVERY_LOCK = "recovery.lock"
CHANGING = "Stealth is changing this profile's recovery code right now."
WAIT = "Wait for it to finish, then try again."
DIDNT_TAKE = "Make sure the disk isn't full and that nothing else, such as antivirus or a backup "
DIDNT_TAKE += "program, is holding Stealth's files. Then try again."


@contextmanager
def _recovery_lock(folder: Path) -> Iterator[bool]:
    """Hold the profile's "changing the recovery code" lock. Gives False if someone else has it.

    It is a lock on an open file, so the operating system lets go of it when the process ends,
    however it ends: a change that crashed never looks like one that is still running, and one
    that is still running in another process (the command line, while the app is open) is
    never mistaken for one that crashed.
    """
    with open(folder / RECOVERY_LOCK, "a+b") as handle:
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True  # closing the file lets go of it


def _is_key(held: str | None) -> bool:
    """Whether what the password store holds could be a database key at all."""
    try:
        return held is not None and len(bytes.fromhex(held)) == 32
    except ValueError:
        return False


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
        database = folder / "stealth.db"
        key = keys.load_db_key(self.secrets, profile_id)
        try:
            return open_db(database, key)
        except DatabaseKeyError:
            # A change of recovery code may have begun in another program since the look above.
            waiting = (folder / "key.wrapped.new").exists()
            if waiting and self.secrets.get(keys.previous_key_name(profile_id)) is not None:
                # It is running: the database is under its new key until it finishes. Its keys
                # are its own. The next opening waits its turn and undoes it if need be. (Both
                # signs, because a change notes "previous" before it makes the file; the file
                # alone is what an earlier version left when it stopped.)
                raise ProfileError(CHANGING, hint=WAIT) from None
            current = keys.load_db_key(self.secrets, profile_id)
            if current != key:
                return open_db(database, current)  # it finished in between: this is the key now
            # In this order: a change that starts now notes "previous" before "pending".
            pending = self.secrets.get(keys.pending_key_name(profile_id))
            if pending is None or self.secrets.get(keys.previous_key_name(profile_id)) is not None:
                # Nothing spare, or spares a finished change couldn't tidy away (or one only
                # just begun): none of them is this database's key. The real reason stands.
                raise
            # Left by an earlier version, which kept no way back: the database took the new key
            # when Stealth stopped. Finish the switch, so the data at least opens here.
            conn = open_db(database, bytes.fromhex(pending))
            keys.save_db_key(self.secrets, profile_id, bytes.fromhex(pending))
            self.secrets.delete(keys.pending_key_name(profile_id))
            return conn

    def _undo_unfinished_rotation(self, profile_id: str, folder: Path) -> None:
        """Put things back as they were if a new recovery code never took effect. Waits its
        turn: a change that is still running somewhere else is left alone."""
        waiting = folder / "key.wrapped.new"
        if not waiting.exists() and self.secrets.get(keys.previous_key_name(profile_id)) is None:
            return  # the usual case: nothing was left half-way
        with _recovery_lock(folder) as mine:
            if not mine:
                raise ProfileError(CHANGING, hint=WAIT)
            self._undo(profile_id, folder)

    def _tidy(self, profile_id: str) -> None:
        """Throw away the spare keys of a change of code that is over, one way or the other.

        Only tidying: if the password store won't delete just now, the data must still open and
        a new code must still reach the person, so nothing here ever raises. A key left behind
        is found and removed the next time the profile is opened."""
        for name in (keys.pending_key_name(profile_id), keys.previous_key_name(profile_id)):
            try:  # in this order: a lone "pending" key would look like an old version's
                self.secrets.delete(name)
            except Exception:
                log.warning("Couldn't tidy a spare key away yet; it will be tried again")
                return

    def _undo(self, profile_id: str, folder: Path) -> None:
        """The undo itself. The caller holds the lock.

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
                self._tidy(profile_id)  # the swap happened: the new code is the one
            return
        if previous is None and pending is not None:
            # Left by an earlier version (0.3.3 to 0.4.0), which noted no way back. If it
            # stopped before saving its new key, the main key is still the old one, and that
            # is the way back.
            main = self.secrets.get(keys.key_name(profile_id))
            if main is not None and main != pending:
                previous = main
        if previous is None:
            if pending is None:
                waiting.unlink()  # it stopped before anything else changed: only this was left
            return  # else nothing to go back to: the old key is gone (see `_unlock`)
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
        if not _opens(database, old_key):
            # Still under the newer key, which stays in the keychain: try again next time.
            raise ProfileError(
                "Stealth couldn't finish undoing a change of recovery code that stopped "
                "half-way. Nothing is lost.",
                hint=DIDNT_TAKE,
            )
        keys.save_db_key(self.secrets, profile_id, old_key)
        waiting.unlink()
        self._tidy(profile_id)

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
        with _recovery_lock(folder) as mine:
            if not mine:
                raise ProfileError(CHANGING, hint=WAIT)
            return self._rotate(profile_id, folder)

    def _rotate(self, profile_id: str, folder: Path) -> str:
        self._undo(profile_id, folder)  # an earlier try that stopped
        old_key = keys.load_db_key(self.secrets, profile_id)
        new_key = keys.new_db_key()
        code = keys.new_recovery_code()
        pending = folder / "key.wrapped.new"
        database = folder / "stealth.db"

        nothing_changed = ProfileError(
            "Stealth couldn't change the recovery code. Nothing has changed: your current "
            "code still works.",
            hint=DIDNT_TAKE,
        )

        def forget() -> None:  # nothing has changed yet: leave no trace of the try
            self._tidy(profile_id)
            pending.unlink(missing_ok=True)

        conn = open_db(database, old_key)
        try:
            # The way back is noted before the new recovery file exists. An undo goes by that
            # file and this key together, so the file must never be found beside the spare key
            # of an earlier change that couldn't be tidied away: the database would go back
            # under a key from two codes ago.
            self.secrets.set(keys.previous_key_name(profile_id), old_key.hex())
            keys.wrap_key(new_key, code, pending)
            if not _reads_back(pending, code, new_key):
                forget()  # the file is what makes the new code work: it has to be right
                raise nothing_changed
            self.secrets.set(keys.pending_key_name(profile_id), new_key.hex())
            try:
                _rekey(conn, new_key)
            except ProfileError:
                forget()  # something else has the profile open
                raise
        finally:
            conn.close()
        if not _opens(database, new_key):
            if not _opens(database, old_key):
                # Neither seems to open it, so something is holding the database and this
                # check proves nothing. Every key stays where it is: the next time the profile
                # is opened, it goes back under the old key if it ever left it.
                raise ProfileError(
                    "Stealth couldn't finish changing the recovery code. Nothing is lost: "
                    "your current code still works.",
                    hint=DIDNT_TAKE,
                )
            forget()
            raise nothing_changed
        keys.save_db_key(self.secrets, profile_id, new_key)
        pending.replace(folder / "key.wrapped")  # from here on, the new code is the one
        self._tidy(profile_id)  # whatever happens to it, the code must be given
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
        """Put a profile's key back in the keychain using its recovery code.

        Never in place of a key that works. The recovery file can be older than the database:
        a change of code by an earlier version that stopped half-way leaves the database under
        a new key and the code on paper giving back the old one. Putting that one in the
        keychain would throw away the only key that opens the database.
        """
        folder = self.root / profile_id
        key = keys.unwrap_key(code, folder / "key.wrapped")
        with _recovery_lock(folder) as mine:
            if not mine:
                raise ProfileError(CHANGING, hint=WAIT)
            held = self.secrets.get(keys.key_name(profile_id))
            database = folder / "stealth.db"
            # Opening a database that is missing or empty makes a new one under whatever key
            # is tried: it would prove any key right, and the next opening would tidy a spare
            # key away as if a change of code had been put back. So no key is taken meanwhile.
            if not (database.exists() and database.stat().st_size > 0):
                raise ProfileError(
                    "This profile's information isn't in its folder, so that recovery code "
                    "can't be checked against it. Nothing was changed.",
                    hint=f"Put the profile's stealth.db file back in {folder}, then try again.",
                )
            if _is_key(held) and held != key.hex() and not _opens(database, key):
                spare = self.secrets.get(keys.pending_key_name(profile_id))
                on_its_way_back = spare == held and (folder / "key.wrapped.new").exists()
                if not on_its_way_back:
                    self._keep_the_key_that_is_there(database, str(held), profile_id)
            keys.save_db_key(self.secrets, profile_id, key)

    @staticmethod
    def _keep_the_key_that_is_there(database: Path, held: str, profile_id: str) -> None:
        if _opens(database, bytes.fromhex(held)):
            raise ProfileError(
                "This profile already opens on this computer, and that recovery code belongs "
                "to an earlier key, which no longer opens it. Nothing was changed.",
                hint="It still opens here, but that code couldn't recover it if this computer's "
                f"password store were lost. Run `stealth recovery rotate --profile-id "
                f"{profile_id}` to make a new code that can.",
            )
        raise ProfileError(
            "Stealth couldn't check that recovery code against this profile's information "
            "just now. Nothing was changed.",
            hint="Close anything else that's using Stealth, then try again. If this keeps "
            "happening, neither that code nor the key on this computer opens this profile's "
            "information.",
        )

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
