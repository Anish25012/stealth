"""The case state machine. Every status change in the app goes through `transition`."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any

from stealth.core import clock
from stealth.core.errors import InvalidTransitionError, ProfileError
from stealth.db import events
from stealth.db.connection import Connection


class Status(StrEnum):
    DRAFT = "draft"  # a letter is ready and waits for the person's OK before it can be sent
    QUEUED = "queued"
    AWAITING_FORM = "awaiting_form"  # the person must fill in a web form
    SENT = "sent"
    REPLIED = "replied"  # a reply arrived and the person hasn't said what it means yet
    ID_REQUESTED = "id_requested"  # the clock is stopped until ID is supplied
    EXTENDED = "extended"  # the company took its two-month extension
    REMOVED = "removed"
    NO_DATA = "no_data"
    REFUSED = "refused"
    BOUNCED = "bounced"
    COMPLAINT_SENT = "complaint_sent"
    ICO_READY = "ico_ready"
    ESCALATED = "escalated"  # the person has complained to the ICO
    NEEDS_YOU = "needs_you"
    SKIPPED = "skipped"


S = Status
# Anything a person can decide from a reply, reachable from every open state.
_OUTCOMES = {S.ID_REQUESTED, S.EXTENDED, S.REMOVED, S.NO_DATA, S.REFUSED, S.NEEDS_YOU}

TRANSITIONS: dict[Status, set[Status]] = {
    S.DRAFT: {S.QUEUED, S.AWAITING_FORM, S.SKIPPED},
    # DRAFT: Autopilot queued it and was switched off before it went (`autopilot.stand_down`).
    S.QUEUED: {S.SENT, S.AWAITING_FORM, S.SKIPPED, S.DRAFT},
    # QUEUED: Stealth found a privacy address on their site, so the letter goes by email.
    S.AWAITING_FORM: {S.SENT, S.SKIPPED, S.QUEUED},
    # ICO_READY from SENT or EXTENDED: waiting again after this round's formal complaint, and
    # late again. A company gets one formal complaint in a round (`complained`).
    S.SENT: {S.REPLIED, S.BOUNCED, S.COMPLAINT_SENT, S.ICO_READY} | _OUTCOMES,
    # Back to SENT when a vague reply is chased: the original deadline still stands.
    S.REPLIED: {S.SENT, S.COMPLAINT_SENT, S.ICO_READY} | _OUTCOMES,
    # ICO_READY: "they refused", recorded after this round's complaint (`apply_outcome`).
    S.ID_REQUESTED: {S.SENT, S.REPLIED, S.COMPLAINT_SENT, S.ICO_READY} | _OUTCOMES,
    S.EXTENDED: {S.REPLIED, S.COMPLAINT_SENT, S.ICO_READY} | _OUTCOMES,
    # Back to a reply to read when Stealth re-reads a "refusal" as something else (`reread`).
    S.REFUSED: {S.COMPLAINT_SENT, S.ICO_READY, S.REMOVED, S.NO_DATA, S.REPLIED},
    S.COMPLAINT_SENT: {S.REPLIED, S.BOUNCED, S.ICO_READY, S.REMOVED, S.NO_DATA, S.NEEDS_YOU},
    S.ICO_READY: {S.ESCALATED, S.REMOVED, S.NO_DATA},
    S.ESCALATED: {S.REMOVED, S.NO_DATA},
    # A repeat request or a retry goes back to DRAFT when the person approves each send.
    S.REMOVED: {S.DRAFT, S.QUEUED, S.AWAITING_FORM},
    S.NO_DATA: {S.DRAFT, S.QUEUED, S.AWAITING_FORM},
    S.BOUNCED: {S.DRAFT, S.QUEUED, S.AWAITING_FORM, S.SKIPPED},
    S.NEEDS_YOU: {S.SENT, S.COMPLAINT_SENT, S.ICO_READY} | (_OUTCOMES - {S.NEEDS_YOU}),
    S.SKIPPED: {S.DRAFT, S.QUEUED, S.AWAITING_FORM},
}

_DATE_COLUMNS = (
    "relevant_time",
    "deadline_on",
    "complaint_on",
    "last_request_on",
    "next_action_on",
)
# "method": a form-only company Stealth found a privacy address for is written to by email.
_ALLOWED_UPDATES = {*_DATE_COLUMNS, "round", "contact", "method"}


@dataclass
class Case:
    id: int
    broker_id: str
    broker_name: str
    broker_domain: str
    category: str
    method: str
    contact: str | None
    tier: str
    template: str
    ref: str
    status: Status
    round: int
    relevant_time: date | None
    deadline_on: date | None
    complaint_on: date | None
    last_request_on: date | None
    next_action_on: date | None
    custom_url: str | None

    @property
    def complained(self) -> bool:
        """A formal complaint has gone in this round. A company gets one in a round, whatever
        happens to the case afterwards; the date is cleared when the request goes again."""
        return self.complaint_on is not None


def _to_case(row: Any) -> Case:
    values = {k: row[k] for k in row.keys() if k != "created_at"}  # noqa: SIM118
    values["status"] = Status(values["status"])
    for column in _DATE_COLUMNS:
        values[column] = date.fromisoformat(values[column]) if values[column] else None
    return Case(**values)


def all_cases(conn: Connection) -> list[Case]:
    return [_to_case(r) for r in conn.execute("SELECT * FROM cases ORDER BY broker_name")]


def get_case(conn: Connection, case_id: int) -> Case:
    return _to_case(conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone())


def find_case(conn: Connection, broker: str) -> Case:
    """Look a case up by broker id, or by a unique part of the broker's name."""
    row = conn.execute("SELECT * FROM cases WHERE broker_id = ?", (broker,)).fetchone()
    if row:
        return _to_case(row)
    rows = conn.execute(
        "SELECT * FROM cases WHERE lower(broker_name) LIKE ?", (f"%{broker.lower()}%",)
    ).fetchall()
    if len(rows) == 1:
        return _to_case(rows[0])
    if rows:
        names = ", ".join(r["broker_id"] for r in rows[:5])
        raise ProfileError(f"'{broker}' matches several companies: {names}.")
    raise ProfileError(f"No case found for '{broker}'.", hint="`stealth status` lists every case.")


def create_case(
    conn: Connection,
    *,
    broker_id: str,
    broker_name: str,
    broker_domain: str,
    category: str,
    method: str,
    contact: str | None,
    tier: str,
    template: str,
    ref: str,
    custom_url: str | None = None,
) -> Case:
    cursor = conn.execute(
        "INSERT INTO cases (broker_id, broker_name, broker_domain, category, method, contact, "
        "tier, template, ref, status, custom_url, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            broker_id,
            broker_name,
            broker_domain,
            category,
            method,
            contact,
            tier,
            template,
            ref,
            Status.DRAFT.value,
            custom_url,
            clock.now().isoformat(),
        ),
    )
    case_id: int = cursor.lastrowid
    events.append(conn, "case_created", case_id=case_id, broker=broker_id, tier=tier)
    return get_case(conn, case_id)


@contextmanager
def together(conn: Connection) -> Iterator[None]:
    """Everything inside is saved, or none of it, however Stealth is stopped. Inside another
    one, it's part of that one."""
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


def transition(
    conn: Connection,
    case: Case,
    to: Status,
    *,
    actor: str = "stealth",
    reason: str = "",
    **updates: Any,
) -> Case:
    """Move a case, recording why, and optionally update its dates in the same step."""
    if to not in TRANSITIONS[case.status]:
        raise InvalidTransitionError(
            f"{case.broker_name} is '{case.status.value}' and can't become '{to.value}'."
        )
    unknown = set(updates) - _ALLOWED_UPDATES
    if unknown:
        raise ValueError(f"not case columns: {sorted(unknown)}")
    columns = {"status": to.value, **{k: _stored(v) for k, v in updates.items()}}
    assignments = ", ".join(f"{name} = ?" for name in columns)
    with together(conn):
        conn.execute(
            f"UPDATE cases SET {assignments} WHERE id = ?",  # noqa: S608 - fixed column names
            (*columns.values(), case.id),
        )
        events.append(
            conn,
            "status_changed",
            case_id=case.id,
            actor=actor,
            before=case.status.value,
            after=to.value,
            reason=reason,
        )
    return get_case(conn, case.id)


def set_aside(conn: Connection, case: Case) -> Case:
    """Show a case under Needs you before a step that might not finish, so that if Stealth is
    stopped in the middle the person still sees the reply. `put_back`, or a `status_changed`
    event for the reply, follows once the step ends. A case that is the person's already stays
    where it is."""
    if Status.REPLIED in TRANSITIONS[case.status]:
        conn.execute("UPDATE cases SET status = ? WHERE id = ?", (Status.REPLIED.value, case.id))
    return get_case(conn, case.id)


def put_back(conn: Connection, case: Case) -> Case:
    """Undo `set_aside`: `case` is the case as it was before. A case that has moved since, by
    the person's own answer for one, stays as it is."""
    conn.execute(
        "UPDATE cases SET status = ? WHERE id = ? AND status = ?",
        (case.status.value, case.id, Status.REPLIED.value),
    )
    return get_case(conn, case.id)


def _stored(value: Any) -> Any:
    return value.isoformat() if isinstance(value, date) else value
