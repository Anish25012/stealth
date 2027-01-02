"""Emails on their way: each is noted before it goes, so that none is ever sent twice.

The note is saved before the email is handed to the mail server, and removed in the same step as
the record that it went. A second sender (another check, a second press, the command line) finds
the note and leaves the company alone. If Stealth stops in between, or the mail server never
answers, the note stays: that email may have gone. Nothing sends it again by itself; the person
says what happened (see `stealth.unsure`).

Nothing here holds the database while an email is on its way.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any

from stealth.cases.state import Case, Status, get_case, get_cases
from stealth.core import clock
from stealth.core.errors import ProfileError
from stealth.db import events
from stealth.db.connection import Connection, one_step

# A mail server answers in seconds. After this long, tell the person that it may have gone.
UNSURE_AFTER = timedelta(minutes=2)
REQUEST, COMPLAINT, PHONE = "request", "complaint", "phone"
UNSETTLED = "delivery_unsettled"  # the event for a question nobody answered: see `drop_outlived`

# Emails this program is handing over at this moment, by profile and case, however long that takes.
_in_hand: set[tuple[str, int]] = set()


@contextmanager
def in_hand(profile_id: str, case_id: int) -> Iterator[None]:
    """An email to this company is being handed to the mail server while this lasts."""
    key = (profile_id, case_id)
    _in_hand.add(key)
    try:
        yield
    finally:
        _in_hand.discard(key)


def handing_over(profile_id: str) -> list[int]:
    """The cases whose email the mail server is being given right now."""
    return [case_id for profile, case_id in list(_in_hand) if profile == profile_id]


class AlreadyGoingError(ProfileError):
    """An email to this company is on its way, or may have gone: nothing more is sent."""

    def __init__(self, case: Case) -> None:
        super().__init__(
            f"An email to {case.broker_name} was already being sent, so it may have gone.",
            hint="Nothing more was sent. Their page asks you about it if Stealth can't tell.",
        )


class CalledOffError(ProfileError):
    """Autopilot was switched off as an email was about to go, so it didn't."""

    def __init__(self) -> None:
        super().__init__(
            "Autopilot was switched off just then, so this email wasn't sent.",
            hint="If you still want it sent now, press its button again.",
        )


class DayFullError(ProfileError):
    """Today's last place went to another email while this one was being made ready."""

    def __init__(self) -> None:
        super().__init__(
            "Today's emails have all been sent.", hint="The rest go tomorrow, by themselves."
        )


def in_doubt(started: datetime | None) -> bool:
    """Whether an email that was being sent then isn't just on its way. One from the future was
    noted before the computer's clock was put right, so nobody knows how old it is."""
    return started is None or abs(clock.now() - started) >= UNSURE_AFTER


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
        return in_doubt(self.started_at)

    def still_fits(self, case: Case) -> bool:
        """Whether it still matters if this email went: it moves the case on, or stops a second.
        A reply that was waiting may have been put under Needs you since: that still counts, and
        so does an ID request that the person has recorded as one.

        A company gets one formal complaint for each request, whatever it answers meanwhile, so
        whether one went matters until the request is settled. The phone number goes to a company
        whatever its answer was, so whether that went matters until the next request."""
        if case.round != self.case_round:
            return False
        if self.what == COMPLAINT:
            over = (Status.REMOVED, Status.NO_DATA, Status.CANT_FIND, Status.SKIPPED)
            return case.complaint_on is None and case.status not in over
        if self.what == PHONE:
            again = (Status.DRAFT, Status.QUEUED, Status.AWAITING_FORM, Status.BOUNCED)
            return case.status not in (*again, Status.SKIPPED)
        if case.status is self.case_status:
            return True
        return self.case_status is Status.REPLIED and (
            case.status is Status.NEEDS_YOU
            or (case.status is Status.ID_REQUESTED and self.what in ("id", "info"))
        )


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
    return [delivery for delivery, _case in under_way_with_cases(conn)]


def under_way_with_cases(conn: Connection) -> list[tuple[Delivery, Case]]:
    """The same, each with its company's case."""
    found = noted(conn)
    cases = get_cases(conn, (d.case_id for d in found))
    return [(d, cases[d.case_id]) for d in found if d.still_fits(cases[d.case_id])]


def find(conn: Connection, case_id: int) -> Delivery | None:
    return next((d for d in under_way(conn) if d.case_id == case_id), None)


def claim(
    conn: Connection,
    case: Case,
    message: EmailMessage,
    *,
    kind: str,
    what: str,
    actor: str,
    still_due: Callable[[], bool] | None = None,
    room: Callable[[], bool] | None = None,
) -> Delivery:
    """Note that this email is about to go. Only one sender can: `AlreadyGoingError` for any
    other, and for one whose `case` isn't how the case stands now. `still_due` is asked in the
    same step, for an email that leaves the case as it was, and so is `room`, whether the day
    still has a place for it: two programs may both have seen the last one free."""
    with one_step(conn):
        if get_case(conn, case.id) != case or find(conn, case.id) is not None:
            raise AlreadyGoingError(case)
        if still_due is not None and not still_due():
            raise AlreadyGoingError(case)
        if room is not None and not room():
            raise DayFullError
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


def drop_outlived(conn: Connection, case: Case) -> None:
    """The case has moved on: a note about an email from before no longer matters, and the
    email's text isn't kept in it. (An email still on its way is filed all the same.) The history
    says that nobody ever said whether it went, which also stops Autopilot sending another
    (`followups`), and keeps its place in that day's limit (`engine.sent_today`)."""
    for delivery in noted(conn):
        if delivery.case_id != case.id or delivery.still_fits(case):
            continue
        forget(conn, delivery)
        events.append(
            conn,
            UNSETTLED,
            case_id=case.id,
            what=delivery.what,
            by=delivery.actor,
            round=delivery.case_round,
            tried_at=delivery.started_at.isoformat(),  # for its place in that day's limit
            message_id=delivery.message_id,
            reason="their case moved on, so Stealth stopped asking",
        )
