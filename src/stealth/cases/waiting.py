"""What is still waiting on the person in a case's mail, worked out from its history.

A case holds one status, but more than one email can be waiting under it: an ID request, then a
"click to confirm" email. Answering one must not lose the other, so each is looked for here, and
nothing is kept twice: the audit log already says what came and what was done about it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from stealth import autopilot
from stealth.cases.state import Case, Status
from stealth.db import events
from stealth.db.connection import Connection
from stealth.inbox import classifier

LINK_CONFIRMED = "link_confirmed"  # the person used the link in a company's email
BOUNCE_UNSURE = "bounce_unsure"  # an email nothing ties to our letter says it didn't arrive
BOUNCE_ANSWERED = "bounce_answered"  # and the person said whether that's right

TO_READ = (Status.REPLIED.value, Status.NEEDS_YOU.value)
# While one of these is the status, a letter is out and nobody has said that it arrived.
CAN_BOUNCE = (Status.SENT, Status.COMPLAINT_SENT)


@dataclass(frozen=True)
class Email:
    """One reply, as it was read when it came."""

    message_id: int
    kind: str
    confident: bool
    proven: bool  # it answers our letter
    sender: str
    urls: tuple[str, ...] = ()

    @property
    def link(self) -> bool:
        return self.kind == classifier.VERIFY_LINK

    @property
    def files_itself(self) -> bool:
        return self.confident and self.kind in (classifier.ACKNOWLEDGED, classifier.AUTO_REPLY)


def _emails(conn: Connection, case: Case) -> list[Email]:
    found = []
    for row in conn.execute(
        "SELECT id, classification FROM message WHERE case_id = ? AND direction = 'in' "
        "AND kind = 'reply' ORDER BY id",
        (case.id,),
    ):
        data = json.loads(row["classification"] or "{}")
        found.append(
            Email(
                row["id"],
                str(data.get("kind", classifier.UNKNOWN)),
                bool(data.get("confident")),
                bool(data.get("proven")),
                str(data.get("sender", "")),
                tuple(data.get("urls", ())),
            )
        )
    return found


def _history(conn: Connection, case: Case) -> list[tuple[dict[str, Any], Email | None]]:
    """Every event, with the reply that a "reply_received" one is about. Each reply is saved in
    the same step as its event, so the two lists run side by side."""
    emails, log = _emails(conn, case), events.for_case(conn, case.id)
    came = sum(event["type"] == "reply_received" for event in log)
    at = len(emails) - came
    found: list[tuple[dict[str, Any], Email | None]] = []
    for event in log:
        email = None
        if event["type"] == "reply_received":
            email = emails[at] if at >= 0 else None
            at += 1
        found.append((event, email))
    return found


def _confirmed_by_visit(event: dict[str, Any]) -> bool:
    return bool(event["type"] == autopilot.EVENT and event["payload"].get("what") == "verify")


def replies(conn: Connection, case: Case) -> list[Email]:
    """The replies nobody has dealt with yet, oldest first.

    A reply is dealt with when the case moves on: the person said what it meant, Stealth recorded
    a clear one, or it was answered. Using the link in a "click to confirm" email deals with
    those emails and nothing else. One that needs nothing (an acknowledgement) never waits."""
    waiting: list[Email] = []
    status = Status.DRAFT.value
    newest: Email | None = None
    new: Email | None = None  # came while the case was waiting for a reply: filed, unless it moves
    for event, email in _history(conn, case):
        payload = event["payload"]
        if email is not None:
            newest = email
            if status in (*TO_READ, Status.AWAITING_FORM.value):
                waiting += [] if email.files_itself else [email]
                new = None
            else:
                new = email
        elif event["type"] == LINK_CONFIRMED:
            waiting = [e for e in waiting if not e.link]
        elif _confirmed_by_visit(event):  # by Stealth, which opens only a link it is sure of
            waiting = [e for e in waiting if not (e.link and e.confident)]
            new = None
        elif event["type"] == "link_repeated":  # a copy of one confirmed before
            waiting = [e for e in waiting if e is not newest]
            new = None
        elif event["type"] == "status_changed":
            before, status = payload.get("before"), str(payload.get("after"))
            if status in TO_READ:
                if new is not None and (not new.files_itself or not waiting):
                    waiting.append(new)
                elif not waiting and newest is not None and status == Status.REPLIED.value:
                    waiting.append(newest)  # read again, and it says something else
                new = None
            elif before != Status.AWAITING_FORM.value or status != Status.SENT.value:
                waiting, new = [], None  # but sending the web form answers none of their emails
    if new is not None and case.status is Status.REPLIED:
        waiting.append(new)  # Stealth was stopped in the middle of dealing with it
    return waiting


def before_reply(conn: Connection, case: Case) -> Status:
    """What the case was waiting for when the replies now being read began to come."""
    for event in reversed(events.for_case(conn, case.id)):
        payload = event["payload"]
        if event["type"] == "status_changed" and payload.get("before") not in TO_READ:
            return Status(payload["before"]) if payload.get("after") in TO_READ else case.status
    return case.status


def bounced(conn: Connection, case: Case) -> bool:
    """The latest letter to this company didn't arrive, as far as anybody knows: nothing has
    gone since, whatever is lined up."""
    for event in reversed(events.for_case(conn, case.id)):
        if event["type"] == "status_changed":
            after = event["payload"].get("after")
            if after not in (Status.DRAFT.value, Status.QUEUED.value, Status.SKIPPED.value):
                return bool(after == Status.BOUNCED.value)
    return False


def silent(conn: Connection, case: Case) -> bool:
    """The case is the person's because the deadline passed with nothing to read."""
    if case.status is not Status.NEEDS_YOU or replies(conn, case):
        return False
    moves = [e["payload"] for e in events.for_case(conn, case.id) if e["type"] == "status_changed"]
    return bool(moves) and moves[-1].get("before") in (Status.SENT.value, Status.EXTENDED.value)


def unsure_bounce(conn: Connection, case: Case) -> int | None:
    """The email that says the letter to this company's present address didn't arrive, when
    nothing ties it to our letter and the person hasn't said whether it's right.

    Until they do, nobody chases or complains about the company. A reply that answers our letter
    settles it, as the letter arrived. Anyone can send such an email, so there is one question
    for a company however many come, and after "no" the next one is only filed, until another
    letter goes there."""
    if case.status not in CAN_BOUNCE or not case.contact:
        return None
    if not conn.execute(
        "SELECT 1 FROM message WHERE case_id = ? AND kind = 'unmatched_bounce'", (case.id,)
    ).fetchone():
        return None
    return bounce_question(conn, case)[0]


def bounce_question(conn: Connection, case: Case) -> tuple[int | None, bool]:
    """The email that question is about, if it's still open, and whether the person's answer to
    an earlier one stands. Whatever the case's status, which `unsure_bounce` looks at too."""
    contact = (case.contact or "").lower()
    asked: int | None = None
    settled = False
    for event, email in _history(conn, case):
        payload = event["payload"]
        if email is not None and email.proven and email.sender != "failed":
            asked = None
        elif event["type"] == BOUNCE_UNSURE and not settled:
            if str(payload.get("contact")).lower() == contact:
                asked = int(payload["message"])
        elif event["type"] == BOUNCE_ANSWERED:
            asked, settled = None, True
        elif event["type"] == "status_changed":
            after = payload.get("after")
            if after == Status.COMPLAINT_SENT.value:
                settled = False
            elif after == Status.SENT.value and payload.get("before") == Status.QUEUED.value:
                asked, settled = None, False
    return asked, settled
