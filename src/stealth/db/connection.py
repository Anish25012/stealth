"""Opening encrypted databases and applying schema migrations."""

from __future__ import annotations

import functools
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Any

import sqlcipher3

from stealth.core.errors import DatabaseKeyError, NewerProfileError

Connection = Any  # sqlcipher3 ships no type stubs; its API mirrors sqlite3.Connection
KEY_BYTES = 32


def open_db(path: Path, key: bytes) -> Connection:
    """Open (or create) the database at `path`, unlocked with a raw 32-byte key."""
    if len(key) != KEY_BYTES:
        raise ValueError("database keys must be 32 bytes")
    conn = sqlcipher3.connect(str(path), isolation_level=None)
    # Raw-key form skips the slow passphrase KDF: the key is already 256 bits of randomness.
    # It is hex from os.urandom, never user input, so interpolating it is safe.
    conn.execute("PRAGMA cipher_log_level = NONE")
    conn.execute(f"""PRAGMA key = "x'{key.hex()}'" """)
    conn.row_factory = sqlcipher3.Row
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlcipher3.DatabaseError as exc:
        conn.close()
        raise DatabaseKeyError(
            "Stealth couldn't unlock this profile's data.",
            hint="If you moved to a new computer, restore it with your recovery code.",
        ) from exc
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def is_locked(exc: BaseException) -> bool:
    """Whether this failed only because something else is writing to the database right now."""
    return any(
        isinstance(each, sqlcipher3.OperationalError)
        and any(word in str(each).lower() for word in ("locked", "busy"))
        for each in (exc, exc.__cause__)
    )


@contextmanager
def one_step(conn: Connection) -> Iterator[None]:
    """Everything inside is saved together, or not at all. Inside another one, it's part of that.

    Never send anything in here: nobody else can write to the database until it ends, and a
    delivery can hang for as long as the mail server likes."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


RECORD_WITHIN = 30.0  # seconds to wait for a turn to write down that an email went


@contextmanager
def patient(conn: Connection) -> Iterator[None]:
    """Wait longer than usual for whatever else is writing: for what mustn't be lost."""
    usual = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.execute(f"PRAGMA busy_timeout = {int(RECORD_WITHIN * 1000)}")
    try:
        yield
    finally:
        conn.execute(f"PRAGMA busy_timeout = {int(usual)}")


def available_migrations() -> list[tuple[int, str, str]]:
    """Packaged migrations as (version, filename, sql), oldest first."""
    folder = resources.files("stealth.db") / "migrations"
    found = []
    for entry in folder.iterdir():
        if entry.name.endswith(".sql"):
            found.append((int(entry.name.split("_", 1)[0]), entry.name, entry.read_text("utf-8")))
    return sorted(found)


@functools.cache
def newest_migration() -> int:
    """The newest schema's version, from the migrations' names. They come with the app, so this
    is looked up once."""
    folder = resources.files("stealth.db") / "migrations"
    names = [entry.name for entry in folder.iterdir()]
    return max(int(name.split("_", 1)[0]) for name in names if name.endswith(".sql"))


def migrate(conn: Connection) -> int:
    """Bring the database up to the newest schema. Returns the resulting version. One from a
    newer Stealth is refused: this one would ignore what it doesn't know, such as the note of an
    email that may have gone."""
    current: int = conn.execute("PRAGMA user_version").fetchone()[0]
    newest = newest_migration()
    if current > newest:
        raise NewerProfileError
    if current == newest:
        return current  # nearly always: this runs each time a profile is opened
    for version, _name, sql in available_migrations():
        if version <= current:
            continue
        # executescript commits first, so BEGIN lives in the script to make each step atomic.
        script = f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;"
        try:
            conn.executescript(script)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        current = version
    return current
