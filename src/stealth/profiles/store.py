"""Profiles: one person each, one encrypted database each.

Keeping each person in their own database makes separation physical: one profile's code path
cannot read another's rows, and deleting a person means deleting a folder. `index.json` holds only
opaque ids, so nothing personal is readable without a key.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sqlcipher3

from stealth.core import clock, paths
from stealth.core.errors import DatabaseKeyError, NewerProfileError, ProfileError, StealthError
from stealth.core.logging_scrub import add_known_values
from stealth.core.secrets import SecretStore
from stealth.db import events
from stealth.db.connection import Connection, migrate, one_step, open_db
from stealth.profiles import keys
from stealth.profiles.models import DEFAULT_SETTINGS, MailAccount, Person, Settings

CONSENT_WORDING_VERSION = "1"

log = logging.getLogger("stealth.profiles")


def mailbox_list_name(profile_id: str) -> str:
    """Where the password store lists a profile's extra mailbox passwords (see
    `Profile.set_mailbox_password`)."""
    return f"mail-passwords:{profile_id}"


def listed_mailbox_secrets(secrets: SecretStore, profile_id: str) -> list[str]:
    """Where a profile's extra mailbox passwords are, going by the password store's own list.

    Only names of the right shape for this profile are given back, so a damaged list can never
    point a delete at anything else."""
    try:
        digests = json.loads(secrets.get(mailbox_list_name(profile_id)) or "[]")
    except ValueError:
        return []
    if not isinstance(digests, list):
        return []
    return [
        f"mail-password:{profile_id}:{digest}"
        for digest in digests
        if isinstance(digest, str) and len(digest) == 64 and digest.isalnum()
    ]


@dataclass
class Profile:
    """An open profile. Use it through `ProfileStore.open` so the database gets closed."""

    id: str
    folder: Path
    conn: Connection
    secrets: SecretStore
    # Whose it was when it was opened, for whoever opened it. `person()` is how it is now.
    person_at_opening: Person | None = field(default=None, repr=False, compare=False)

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

    def keep_out_of_logs(self) -> Person | None:
        """Tell the log scrubber this person's names, addresses and date of birth, so nothing
        that opens the profile (the app, the command line) can write them to the log. Gives
        back the person."""
        try:
            person = self.person()
        except ProfileError:
            return None  # no details yet: nothing to keep out
        add_known_values(
            [*person.names, *person.addresses, person.display_name, person.date_of_birth or ""]
        )
        return person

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
        self.keep_out_of_logs()  # new details are kept out of the log from now on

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
        if not stored.keys() <= DEFAULT_SETTINGS.keys():
            raise NewerProfileError  # it relies on a setting this version doesn't know
        if self.autopilot_held_off():
            stored["autopilot"] = False  # switched off, whatever has been saved so far
        return Settings(**{**DEFAULT_SETTINGS, **stored})

    # Switching Autopilot off has to work at once and for good, even while something else is
    # writing to the database and even if Stealth is closed the next moment. So "off" is first a
    # small file beside the database, which everything that reads the settings goes by, and the
    # file goes once the setting itself is saved, or Autopilot is switched on again.

    @property
    def _off_file(self) -> Path:
        return self.folder / AUTOPILOT_OFF_FILE

    def autopilot_held_off(self) -> bool:
        """Whether Autopilot was switched off and the setting itself isn't saved yet."""
        return self._off_file.exists()

    def hold_autopilot_off(self) -> None:
        """Autopilot is off from now on: on the disk when this returns, without the database."""
        partial = self.folder / f"{AUTOPILOT_OFF_FILE}.{uuid.uuid4().hex}.part"
        try:
            with open(partial, "w", encoding="utf-8") as file:
                file.write("off\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(partial, self._off_file)
        finally:
            partial.unlink(missing_ok=True)

    def settle_autopilot_off(self) -> None:
        """Save the setting for `hold_autopilot_off`, unless it is on again by now, and take the
        file away. A file that can't go just yet does no harm: it only says "off" again."""
        self._save_off()
        with contextlib.suppress(OSError, sqlcipher3.Error):
            self._take_off_file_away()

    # Whoever switches Autopilot on writes to the database too, so inside a step of its own
    # each of these has that to itself. The setting is saved before the file goes: stopped
    # anywhere in between, it is still off.

    def _save_off(self) -> None:
        with one_step(self.conn):
            if self.autopilot_held_off():
                self._store_settings({"autopilot": False})

    def _take_off_file_away(self) -> None:
        with one_step(self.conn):
            row = self.conn.execute("SELECT value FROM setting WHERE key = 'autopilot'").fetchone()
            if row is not None and json.loads(row["value"]) is False:
                self._off_file.unlink(missing_ok=True)

    def save_settings(self, **changes: Any) -> None:
        count = changes.get("forms_approved", 0)
        excluded = changes.get("forms_off", [])
        if (
            changes.get("forms", "off") not in ("off", "show", "auto")
            or type(count) is not int
            or count < 0
            or not isinstance(excluded, list)
            or not all(isinstance(item, str) for item in excluded)
        ):
            raise ProfileError("Check your form settings.")
        for key in changes:
            if key not in DEFAULT_SETTINGS:
                raise ProfileError(f"Unknown setting: {key}")
        if changes.get("autopilot") is True:
            # First as if it had been off all along, so that a file there afterwards is a newer
            # "off", which counts. If the file can't go, nothing is switched on.
            self._save_off()
            self._take_off_file_away()
        self._store_settings(changes)
        if changes.get("autopilot") is False:
            self.settle_autopilot_off()

    def _store_settings(self, changes: dict[str, Any]) -> None:
        # One statement, so they are all saved or none is, whatever else is being written.
        rows = [part for key, value in changes.items() for part in (key, json.dumps(value))]
        if rows:
            self.conn.execute(
                f"INSERT INTO setting (key, value) VALUES {', '.join(['(?, ?)'] * len(changes))} "  # noqa: S608 - only question marks
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                rows,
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

    def mailbox_secret_name(self, address: str) -> str:
        """Where an extra mailbox's password is kept. The address itself isn't in the name."""
        digest = hashlib.sha256(address.lower().encode()).hexdigest()
        return f"{self.mail_secret_name}:{digest}"

    @property
    def mailbox_list_name(self) -> str:
        return mailbox_list_name(self.id)

    def mailbox_secrets(self) -> list[str]:
        """Where the extra mailboxes' passwords are, as the password store's own list has it."""
        return listed_mailbox_secrets(self.secrets, self.id)

    def _list_mailbox_secrets(self, names: list[str]) -> None:
        if names:
            digests = [name.rpartition(":")[2] for name in names]
            self.secrets.set(self.mailbox_list_name, json.dumps(digests))
        else:
            self.secrets.delete(self.mailbox_list_name)

    def set_mailbox_password(self, address: str, password: str) -> None:
        """Keep an extra mailbox's password, noting where it is first.

        The password is filed under the address, which only the database knows. The note is
        how a profile that can no longer be opened (its key is lost) is still deleted with no
        password left behind. Listed first, so a stop between the two leaves a note of a
        password that isn't there, never a password nothing points to."""
        name = self.mailbox_secret_name(address)
        names = self.mailbox_secrets()
        if name not in names:
            self._list_mailbox_secrets([*names, name])
        self.secrets.set(name, password)

    def forget_mailbox_password(self, address: str) -> None:
        """Remove an extra mailbox's password, then the note of where it was."""
        name = self.mailbox_secret_name(address)
        self.secrets.delete(name)
        self._list_mailbox_secrets([kept for kept in self.mailbox_secrets() if kept != name])


AUTOPILOT_OFF_FILE = "autopilot-off"
DELETING = ".deleting-"  # before a profile's id: its folder on the way out, never opened
HALF_DELETED = "Stealth stopped while it was deleting this person."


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


class DatabaseAwayError(ProfileError):
    """The profile's database file is missing or empty, so nothing was opened or changed."""


def _is_there(database: Path) -> bool:
    try:
        return database.stat().st_size > 0
    except OSError:
        return False


def _must_be_there(database: Path, did: str) -> None:
    """Refuse to go on when the profile's database is missing or empty.

    Opening one that isn't there makes a new, empty database under whatever key is tried. That
    proves any key right: where a change of recovery code stopped half-way, the undo would
    take it as proof, keep the wrong key and tidy the spare one away, which may be the only
    key that opens the real file (moved for a while, held by an antivirus, not copied back
    yet). And the person would see an empty profile where theirs had been. So nothing is
    opened, made or tidied until the file is back."""
    if not _is_there(database):
        raise DatabaseAwayError(
            f"This profile's information isn't in its folder, so {did}. Nothing was changed.",
            hint=f"Put the profile's stealth.db file back in {database.parent}, then try again. "
            "If the file is lost for good and you have a backup, delete this person under "
            "People, then restore them from the backup.",
        )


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
        self._finish_deletes()

    def _finish_deletes(self) -> None:
        """Delete what's left of profiles deleted earlier, whose files something had open then.

        Only folders `delete` set aside, and only once their profile is off the list: a
        folder whose profile is still listed belongs to a delete that stopped, which the next
        `delete` starts again. The one exception is a listed profile whose own folder is there
        too: it was put back from a backup after its delete, and the folder set aside is what
        that delete couldn't clear."""
        if not self.root.is_dir():
            return
        left = [folder for folder in self.root.glob(f"{DELETING}*") if folder.is_dir()]
        if not left or not self.index_path.exists():
            return  # no list isn't an empty list: delete nothing on a guess
        try:
            listed = self._read_index()["profiles"]
        except (OSError, ValueError, LookupError, TypeError):
            return  # the list can't be read: the same
        if not isinstance(listed, list) or not all(isinstance(item, str) for item in listed):
            return
        for folder in left:
            profile_id = folder.name.removeprefix(DELETING)
            if profile_id not in listed or (self.root / profile_id).is_dir():
                paths.remove_folder(folder)

    def half_deleted(self, profile_id: str) -> bool:
        """True if a delete of this profile stopped after its folder was set aside."""
        return (self.root / f"{DELETING}{profile_id}").is_dir() and not (
            self.root / profile_id
        ).exists()

    def clear_leftovers(self, profile_id: str) -> bool:
        """Remove what an earlier delete of this profile couldn't. True if nothing is left."""
        left = self.root / f"{DELETING}{profile_id}"
        return not left.exists() or paths.remove_folder(left)

    def _read_index(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return {"profiles": [], "active": None}
        data: dict[str, Any] = json.loads(self.index_path.read_text("utf-8"))
        return data

    def read_index(self) -> dict[str, Any]:
        """The list of profiles as it is now, to look at and then give to `open`."""
        return self._read_index()

    def _write_index(self, index: dict[str, Any]) -> None:
        paths.ensure_private_dir(self.home)
        temp = self.index_path.with_suffix(".tmp")
        temp.write_text(json.dumps(index, indent=2), encoding="utf-8")
        temp.replace(self.index_path)

    def list_ids(self) -> list[str]:
        return list(self._read_index()["profiles"])

    def active_id(self) -> str:
        return self._active(self._read_index())

    @staticmethod
    def _active(index: dict[str, Any]) -> str:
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
    def open(
        self, profile_id: str | None = None, *, index: dict[str, Any] | None = None
    ) -> Iterator[Profile]:
        """Open a profile (the active one by default), applying any pending migrations. A caller
        that has just read the list of profiles can pass it as `index`."""
        index = self._read_index() if index is None else index
        pid = profile_id or self._active(index)
        folder = self.root / pid
        if pid not in index["profiles"] or not folder.exists():
            if pid in index["profiles"] and self.half_deleted(pid):
                raise ProfileError(HALF_DELETED, hint="Open People and delete them again.")
            raise ProfileError(f"No profile with id {pid}.")
        conn = self._unlock(pid, folder)
        try:
            migrate(conn)
            profile = Profile(id=pid, folder=folder, conn=conn, secrets=self.secrets)
            profile.person_at_opening = profile.keep_out_of_logs()
            yield profile
        finally:
            conn.close()

    def _unlock(self, profile_id: str, folder: Path) -> Connection:
        """Open the database with the keychain's key, first undoing a change of recovery code
        that stopped half-way."""
        database = folder / "stealth.db"
        if not _is_there(database):
            keys.load_db_key(self.secrets, profile_id)  # a key that is lost too is said first
            _must_be_there(database, "Stealth didn't open it")
        self._undo_unfinished_rotation(profile_id, folder)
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
        _must_be_there(folder / "stealth.db", "its recovery code can't be changed")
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
        _must_be_there(self.root / profile_id / "stealth.db", "it wasn't added")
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
            # No key is taken while the database is away: see `_must_be_there`.
            _must_be_there(database, "that recovery code can't be checked against it")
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

    def _extra_mailbox_secrets(self, profile_id: str, folder: Path) -> list[str]:
        """Where the passwords of this profile's extra mailboxes are kept. They're named after
        each address, which only the database knows, so the password store keeps a list too
        (`Profile.set_mailbox_password`). Both are read: the list for a profile that can't be
        opened (its key is lost or damaged), the database for mailboxes connected before the
        list was kept. Deleting goes ahead either way.

        `folder` is where the profile's files are now: its own folder, or the one set aside by
        a delete that stopped. It is read where it lies, never moved back first."""
        names = listed_mailbox_secrets(self.secrets, profile_id)
        if not (folder / "stealth.db").exists():
            return names
        try:
            conn = self._unlock(profile_id, folder)
            try:
                migrate(conn)
                profile = Profile(id=profile_id, folder=folder, conn=conn, secrets=self.secrets)
                rows = conn.execute("SELECT address FROM extra_mailbox").fetchall()
                names += [profile.mailbox_secret_name(row["address"]) for row in rows]
            finally:
                conn.close()
        except (StealthError, sqlcipher3.Error, ValueError, OSError):
            log.warning(
                "A profile being deleted couldn't be opened: going by the password store's "
                "list of its extra mailboxes"
            )
        return list(dict.fromkeys(names))

    def delete(self, profile_id: str) -> None:
        """Permanently remove a profile, its evidence and its keys: all of it, or none of it."""
        if profile_id not in self.list_ids():
            raise ProfileError(f"No profile with id {profile_id}.")
        folder, going = self.root / profile_id, self.root / f"{DELETING}{profile_id}"
        if folder.exists() and not self.clear_leftovers(profile_id):
            # This profile was deleted before and put back from a backup since.
            raise ProfileError(
                "Nothing was deleted, because files left by an earlier delete are still in use.",
                hint="Close anything else that's using Stealth, or restart the computer, then "
                f"try again. They are in {going}.",
            )
        # A delete that stopped just after setting the folder aside starts again from there.
        # Read before the database goes.
        extra = self._extra_mailbox_secrets(profile_id, folder if folder.exists() else going)
        try:
            if folder.exists():
                # Setting the whole folder aside in one step is the point of no return. Windows
                # refuses while any file in it is open, and then nothing at all has gone.
                folder.rename(going)
        except PermissionError as exc:
            raise ProfileError(
                "Nothing was deleted, because one of this profile's files is in use.",
                hint="Close anything else that's using Stealth, then try again.",
            ) from exc
        except OSError as exc:
            raise ProfileError(
                "Nothing was deleted, because Stealth couldn't move this profile's folder.",
                hint=f"Try again. The computer's reason: {exc.strerror or type(exc).__name__}.",
            ) from exc
        for name in extra:
            self.secrets.delete(name)
        # The list goes after the passwords it lists and before the key: until both are gone,
        # one of them can still say where the passwords are if this stops here.
        self.secrets.delete(mailbox_list_name(profile_id))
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
        if going.exists() and not paths.remove_folder(going):
            raise ProfileError(
                "The profile is deleted, but some of its files couldn't be deleted yet.",
                hint="Something else has them open. Stealth will delete them the next time it "
                f"starts. They are in {going}.",
            )
