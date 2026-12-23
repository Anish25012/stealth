"""Profiles: one person each, one encrypted database each.

Keeping each person in their own database makes separation physical: one profile's code path
cannot read another's rows, and deleting a person means deleting a folder. `index.json` holds only
opaque ids, so nothing personal is readable without a key.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlcipher3

from stealth.core import clock, paths
from stealth.core.errors import DatabaseKeyError, ProfileError, StealthError
from stealth.core.logging_scrub import add_known_values
from stealth.core.secrets import SecretStore
from stealth.db import events
from stealth.db.connection import Connection, migrate, open_db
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

    def keep_out_of_logs(self) -> None:
        """Tell the log scrubber this person's names, addresses and date of birth, so nothing
        that opens the profile (the app, the command line) can write them to the log."""
        try:
            person = self.person()
        except ProfileError:
            return  # no details yet: nothing to keep out
        add_known_values(
            [*person.names, *person.addresses, person.display_name, person.date_of_birth or ""]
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
        return Settings(**{**DEFAULT_SETTINGS, **stored})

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


DELETING = ".deleting-"  # before a profile's id: its folder on the way out, never opened
HALF_DELETED = "Stealth stopped while it was deleting this person."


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
            if pid in self.list_ids() and self.half_deleted(pid):
                raise ProfileError(HALF_DELETED, hint="Open People and delete them again.")
            raise ProfileError(f"No profile with id {pid}.")
        conn = self._unlock(pid, folder)
        try:
            migrate(conn)
            profile = Profile(id=pid, folder=folder, conn=conn, secrets=self.secrets)
            profile.keep_out_of_logs()
            yield profile
        finally:
            conn.close()

    def _unlock(self, profile_id: str, folder: Path) -> Connection:
        """Open the database with the keychain's key, finishing an interrupted re-key if needed."""
        try:
            return open_db(folder / "stealth.db", keys.load_db_key(self.secrets, profile_id))
        except DatabaseKeyError:
            pending = self.secrets.get(keys.pending_key_name(profile_id))
            if pending is None:
                raise
            # A new recovery code was being made when Stealth stopped, after the database took
            # the new key. Finish the switch.
            conn = open_db(folder / "stealth.db", bytes.fromhex(pending))
            keys.save_db_key(self.secrets, profile_id, bytes.fromhex(pending))
            self.secrets.delete(keys.pending_key_name(profile_id))
            return conn

    def rotate_recovery(self, profile_id: str) -> str:
        """A new recovery code, and a new database key under it. Returns the code, shown once.

        The old code stops working for this computer's recovery file. It still opens any backup
        made before now, which carries the old wrapped key, but such a backup holds the old
        database key: it doesn't open the database from now on, nor any later backup, which is
        sealed under the new key. Callers delete the old backups (`backup.replace_all`).
        """
        if profile_id not in self.list_ids():
            raise ProfileError(f"No profile with id {profile_id}.")
        folder = self.root / profile_id
        old_key = keys.load_db_key(self.secrets, profile_id)
        new_key = keys.new_db_key()
        code = keys.new_recovery_code()
        pending = folder / "key.wrapped.new"
        keys.wrap_key(new_key, code, pending)
        self.secrets.set(keys.pending_key_name(profile_id), new_key.hex())
        conn = open_db(folder / "stealth.db", old_key)
        try:
            # SQLCipher re-encrypts every page. Leave WAL mode first, so no page stays in the
            # write-ahead log under the old key; `open_db` turns it back on next time.
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            try:
                conn.execute("PRAGMA journal_mode = DELETE")
            except sqlcipher3.OperationalError as exc:
                # Something else has the profile open. Nothing has changed yet: undo and say so.
                self.secrets.delete(keys.pending_key_name(profile_id))
                pending.unlink()
                raise ProfileError(
                    "Stealth is using this profile right now.",
                    hint="Quit the Stealth app (right-click its icon by the clock, then Quit), "
                    "then try again.",
                ) from exc
            conn.execute(f"""PRAGMA rekey = "x'{new_key.hex()}'" """)
        finally:
            conn.close()
        keys.save_db_key(self.secrets, profile_id, new_key)
        pending.replace(folder / "key.wrapped")
        self.secrets.delete(keys.pending_key_name(profile_id))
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
