"""The case state machine. Every status change in the app goes through `transition`."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any

from stealth.core import clock
from stealth.core.errors import InvalidTransitionError, ProfileError
from stealth.db import events
from stealth.db.connection import Connection, one_step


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
    CANT_FIND = "cant_find"  # they only know people by a device ID: nobody has said what they hold
    REFUSED = "refused"
    BOUNCED = "bounced"
    COMPLAINT_SENT = "complaint_sent"
    ICO_READY = "ico_ready"
    ESCALATED = "escalated"  # the person has complained to the ICO
    NEEDS_YOU = "needs_you"
    SKIPPED = "skipped"


S = Status
# Anything a person can decide from a reply, reachable from every open state.
_OUTCOMES = {S.ID_REQUESTED, S.EXTENDED, S.REMOVED, S.NO_DATA, S.CANT_FIND, S.REFUSED, S.NEEDS_YOU}

TRANSITIONS: dict[Status, set[Status]] = {
    # BOUNCED, from DRAFT or QUEUED: a second letter called off, as the first was answered.
    S.DRAFT: {S.QUEUED, S.AWAITING_FORM, S.SKIPPED, S.BOUNCED},
    # DRAFT: Autopilot queued it and was switched off before it went (`autopilot.stand_down`).
    S.QUEUED: {S.SENT, S.AWAITING_FORM, S.SKIPPED, S.DRAFT, S.BOUNCED},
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
    S.REFUSED: {S.COMPLAINT_SENT, S.ICO_READY, S.REMOVED, S.NO_DATA, S.CANT_FIND, S.REPLIED},
    S.COMPLAINT_SENT: {S.REPLIED, S.BOUNCED, S.ICO_READY, S.NEEDS_YOU}
    | {S.REMOVED, S.NO_DATA, S.CANT_FIND},
    S.ICO_READY: {S.ESCALATED, S.REMOVED, S.NO_DATA, S.CANT_FIND},
    S.ESCALATED: {S.REMOVED, S.NO_DATA, S.CANT_FIND},
    # A repeat request or a retry goes back to DRAFT when the person approves each send.
    S.REMOVED: {S.DRAFT, S.QUEUED, S.AWAITING_FORM, S.REPLIED},  # see `reread.check_deleted`
    # CANT_FIND: up to 0.5.3 "only by a device ID" was recorded as holding nothing.
    S.NO_DATA: {S.DRAFT, S.QUEUED, S.AWAITING_FORM, S.CANT_FIND},
    # Never a complaint, nor the regulator, and no repeat by itself: they'd say the same.
    S.CANT_FIND: {S.REMOVED, S.NO_DATA, S.ID_REQUESTED, S.QUEUED},
    # SENT: the company answered the letter, so it arrived after all.
    S.BOUNCED: {S.DRAFT, S.QUEUED, S.AWAITING_FORM, S.SKIPPED, S.SENT},
    S.NEEDS_YOU: {S.SENT, S.COMPLAINT_SENT, S.ICO_READY} | (_OUTCOMES - {S.NEEDS_YOU}),
    S.SKIPPED: {S.DRAFT, S.QUEUED, S.AWAITING_FORM},
}

_DATE_COLUMNS = (
    "relevant_time",
    "deadline_on",
    "complaint_on",
    "last_request_on",
    "next_action_on",
    "more_time_until",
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
    more_time_until: date | None = None  # see `reply_by`

    @property
    def complained(self) -> bool:
        """A formal complaint has gone in this round. A company gets one in a round, whatever
        happens to the case afterwards; the date is cleared when the request goes again."""
        return self.complaint_on is not None

    @property
    def has_more_time(self) -> bool:
        """The person confirmed the request themselves, late enough that the company gets longer
        than its deadline. A complaint that has already gone isn't affected."""
        return (
            self.more_time_until is not None
            and self.deadline_on is not None
            and self.more_time_until > self.deadline_on
            and not self.complained
        )

    @property
    def reply_by(self) -> date | None:
        """The day they have until: the deadline, or later if the person confirmed the request
        themselves near it or after it (`engine.link_confirmed`). None while no clock runs."""
        return self.more_time_until if self.has_more_time else self.deadline_on

    def overdue(self, today: date) -> bool:
        """Still waiting for a reply, and the day they had until has passed."""
        return (
            self.status in (Status.SENT, Status.EXTENDED)
            and self.reply_by is not None
            and self.reply_by < today
        )

    def can_complain(self, today: date) -> bool:
        """A formal complaint can go after a refusal, or once the deadline has passed in silence:
        one in a round, and not in the time they got when the person confirmed the request.

        Never while a reply waits to be read or they have asked for ID: the letter says that
        they didn't answer. (`engine.why_no_complaint` also asks whether our letter arrived.)"""
        return (
            bool(self.contact)
            and not self.complained
            and not self.too_soon_to_complain(today)
            and (self.status is Status.REFUSED or self.overdue(today))
        )

    def too_soon_to_complain(self, today: date) -> bool:
        """The company still has the time it got when the person confirmed the request."""
        return self.more_time_until is not None and today <= self.more_time_until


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


def get_cases(conn: Connection, case_ids: Iterable[int]) -> dict[int, Case]:
    """These cases, by id, with one query however many there are."""
    ids = sorted(set(case_ids))
    if not ids:
        return {}
    rows = conn.execute(
        "SELECT * FROM cases WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(ids),)
    )
    return {row["id"]: _to_case(row) for row in rows}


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
    _not_held(conn, broker_id)
    return get_case(conn, case_id)


def _not_held(conn: Connection, broker_id: str) -> None:
    """A letter to this company has just been written, or is waiting for an OK again. A tick the
    person took off an earlier letter of theirs (the `held_back` setting) says nothing about this
    one, however that letter went or was dropped."""
    row = conn.execute("SELECT value FROM setting WHERE key = 'held_back'").fetchone()
    held = json.loads(row["value"]) if row is not None else []
    if broker_id in held:
        conn.execute(
            "UPDATE setting SET value = ? WHERE key = 'held_back'",
            (json.dumps([each for each in held if each != broker_id]),),
        )


class MovedOnError(ProfileError):
    """The case isn't where it was when this was decided: somebody dealt with it since. What
    they did stands, and whatever was going to be done has to be thought about again."""

    def __init__(self, case: Case) -> None:
        super().__init__(
            f"{case.broker_name} has been dealt with since, so nothing more was done.",
            hint="Open the company's page to see where it stands now.",
        )


def transition(
    conn: Connection,
    case: Case,
    to: Status,
    *,
    actor: str = "stealth",
    reason: str = "",
    **updates: Any,
) -> Case:
    """Move a case, recording why, and optionally update its dates in the same step. `case` has
    to be how it stands now: `MovedOnError`, and nothing changes, if it has moved since."""
    from stealth.cases import deliveries  # it imports this module

    if to not in TRANSITIONS[case.status]:
        raise InvalidTransitionError(
            f"{case.broker_name} is '{case.status.value}' and can't become '{to.value}'."
        )
    unknown = set(updates) - _ALLOWED_UPDATES
    if unknown:
        raise ValueError(f"not case columns: {sorted(unknown)}")
    columns = {"status": to.value, **{k: _stored(v) for k, v in updates.items()}}
    assignments = ", ".join(f"{name} = ?" for name in columns)
    with one_step(conn):
        moved = conn.execute(
            f"UPDATE cases SET {assignments} "  # noqa: S608 - fixed column names
            "WHERE id = ? AND status = ? AND round = ?",
            (*columns.values(), case.id, case.status.value, case.round),
        )
        if moved.rowcount != 1:
            raise MovedOnError(case)
        events.append(
            conn,
            "status_changed",
            case_id=case.id,
            actor=actor,
            before=case.status.value,
            after=to.value,
            reason=reason,
        )
        if to is Status.DRAFT:
            _not_held(conn, case.broker_id)
        now = get_case(conn, case.id)
        deliveries.drop_outlived(conn, now)
    return now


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
        "UPDATE cases SET status = ? WHERE id = ? AND status = ? AND round = ?",
        (case.status.value, case.id, Status.REPLIED.value, case.round),
    )
    return get_case(conn, case.id)


def _stored(value: Any) -> Any:
    return value.isoformat() if isinstance(value, date) else value
