"""The append-only audit log.

Each event's hash covers the previous event's hash, so an evidence pack can show that nothing was
altered or removed after the fact. The triggers in the schema stop accidents; the chain makes
deliberate edits detectable.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from stealth.core import clock
from stealth.db.connection import Connection

GENESIS = "0" * 64


def _digest(
    prev_hash: str, case_id: int | None, type_: str, at: str, actor: str, payload: str
) -> str:
    material = json.dumps([prev_hash, case_id, type_, at, actor, payload], separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


def append(
    conn: Connection,
    type_: str,
    *,
    case_id: int | None = None,
    actor: str = "stealth",
    **payload: Any,
) -> None:
    """Record something that happened. Reading the last hash and adding to it are one step, so
    two connections writing at the same moment can't both follow the same event."""
    at = clock.now().isoformat()
    body = json.dumps(payload, sort_keys=True, default=str)
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT hash FROM event ORDER BY id DESC LIMIT 1").fetchone()
        prev_hash = row["hash"] if row else GENESIS
        conn.execute(
            "INSERT INTO event (case_id, type, at, actor, payload, prev_hash, hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                case_id,
                type_,
                at,
                actor,
                body,
                prev_hash,
                _digest(prev_hash, case_id, type_, at, actor, body),
            ),
        )
        if own:
            conn.execute("COMMIT")
    except Exception:
        if own and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def verify_chain(conn: Connection) -> bool:
    """True if every event still links to the one before it and matches its own hash."""
    prev_hash = GENESIS
    for row in conn.execute("SELECT * FROM event ORDER BY id"):
        expected = _digest(
            prev_hash, row["case_id"], row["type"], row["at"], row["actor"], row["payload"]
        )
        if row["prev_hash"] != prev_hash or row["hash"] != expected:
            return False
        prev_hash = row["hash"]
    return True


def for_case(conn: Connection, case_id: int) -> list[dict[str, Any]]:
    """A case's events, oldest first, with payloads decoded."""
    rows = conn.execute("SELECT * FROM event WHERE case_id = ? ORDER BY id", (case_id,))
    return [_decoded(r) for r in rows]


def _decoded(row: Any) -> dict[str, Any]:
    return {**dict(row), "payload": json.loads(row["payload"])}


def for_cases(conn: Connection, case_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """What `for_case` gives for each of these cases, with one query for all of them."""
    found: dict[int, list[dict[str, Any]]] = {case_id: [] for case_id in case_ids}
    for row in conn.execute(
        "SELECT * FROM event WHERE case_id IN (SELECT value FROM json_each(?)) ORDER BY id",
        (json.dumps(case_ids),),
    ):
        found[row["case_id"]].append(_decoded(row))
    return found


def times(conn: Connection) -> list[tuple[int, int, str, str]]:
    """(event, case, when, type) for every event about a case, oldest first."""
    rows = conn.execute(
        "SELECT id, case_id, at, type FROM event WHERE case_id IS NOT NULL ORDER BY id"
    )
    return [(r["id"], r["case_id"], r["at"], r["type"]) for r in rows]


def some(conn: Connection, event_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """These events by case, each case's as `for_case` gives them."""
    found: dict[int, list[dict[str, Any]]] = {}
    for row in conn.execute(
        "SELECT * FROM event WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
        (json.dumps(event_ids),),
    ):
        found.setdefault(row["case_id"], []).append(_decoded(row))
    return found
