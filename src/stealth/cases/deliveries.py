"""Emails on their way: each is noted before it goes, so that none is ever sent twice.

The note is saved before the email is handed to the mail server, and removed in the same step as
the record that it went. A second sender (another check, a second press, the command line) finds
the note and leaves the company alone. If Stealth stops in between, or the mail server never
answers, the note stays: that email may have gone. Nothing sends it again by itself; the person
says what happened (see `stealth.unsure`).

Nothing here holds the database while an email is on its way.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any

from stealth.cases.state import Case, Status, get_case
from stealth.core import clock
from stealth.core.errors import ProfileError
from stealth.db.connection import Connection, one_step

# A mail server answers in seconds. After this long, tell the person that it may have gone.
UNSURE_AFTER = timedelta(minutes=2)


class AlreadyGoingError(ProfileError):
    """An email to this company is on its way, or may have gone: nothing more is sent."""

    def __init__(self, case: Case) -> None:
        super().__init__(
            f"An email to {case.broker_name} was already being sent, so it may have gone.",
            hint="Nothing more was sent. Their page asks you about it if Stealth can't tell.",
        )


@dataclass(frozen=True)
class Delivery:
    case_id: int
    kind: str
    what: str
    actor: str
    case_status: Status
    case_round: int
    message_id: str
    raw: bytes
    started_at: datetime

    @property
    def unsure(self) -> bool:
        """Long enough ago that it isn't just on its way."""
        return clock.now() - self.started_at >= UNSURE_AFTER

    def still_fits(self, case: Case) -> bool:
        """Whether the case is still where it was, so that the email going moves it on.
        A reply that was waiting may have been put under Needs you since: that still counts."""
        same = case.status is self.case_status or (
            case.status is Status.NEEDS_YOU and self.case_status is Status.REPLIED
        )
        return same and case.round == self.case_round


def _delivery(row: Any) -> Delivery:
    values = {k: row[k] for k in row.keys()}  # noqa: SIM118 - a row isn't a dict
    values["case_status"] = Status(values["case_status"])
    values["started_at"] = datetime.fromisoformat(values["started_at"])
    values["raw"] = bytes(values["raw"])
    return Delivery(**values)


def noted(conn: Connection) -> list[Delivery]:
    """Every email noted and not recorded as gone, whatever has happened to its case since."""
    return [_delivery(r) for r in conn.execute("SELECT * FROM delivery ORDER BY started_at")]


def under_way(conn: Connection) -> list[Delivery]:
    """Emails on their way, or that may have gone, oldest first. Not one whose case has moved
    on another way since: whether it went no longer matters, and nothing waits for it."""
    return [d for d in noted(conn) if d.still_fits(get_case(conn, d.case_id))]


def find(conn: Connection, case_id: int) -> Delivery | None:
    return next((d for d in under_way(conn) if d.case_id == case_id), None)


def claim(
    conn: Connection, case: Case, message: EmailMessage, *, kind: str, what: str, actor: str
) -> Delivery:
    """Note that this email is about to go. Only one sender can: `AlreadyGoingError` for any
    other, and for one whose `case` isn't how the case stands now."""
    with one_step(conn):
        if get_case(conn, case.id) != case or find(conn, case.id) is not None:
            raise AlreadyGoingError(case)
        conn.execute("DELETE FROM delivery WHERE case_id = ?", (case.id,))  # it no longer matters
        conn.execute(
            "INSERT INTO delivery (case_id, kind, what, actor, case_status, case_round, "
            "message_id, raw, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                case.id,
                kind,
                what,
                actor,
                case.status.value,
                case.round,
                str(message["Message-ID"]),
                message.as_bytes(),
                clock.now().isoformat(),
            ),
        )
        delivery = find(conn, case.id)
    assert delivery is not None
    return delivery


def forget(conn: Connection, delivery: Delivery) -> bool:
    """Take the note away: this email went, or it didn't. False if it had gone already, because
    the person has said what happened meanwhile. Never touches the note of a later email."""
    taken = conn.execute(
        "DELETE FROM delivery WHERE case_id = ? AND message_id = ?",
        (delivery.case_id, delivery.message_id),
    )
    return bool(taken.rowcount)
