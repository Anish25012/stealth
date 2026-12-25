"""What is still waiting on the person in a case's mail, worked out from its history.

A case holds one status, but more than one email can be waiting under it: an ID request, then a
"click to confirm" email. Answering one must not lose the other, so each is looked for here, and
nothing is kept twice: the audit log already says what came and what was done about it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from stealth import autopilot
from stealth.cases.state import Case, Status, get_case
from stealth.db import events
from stealth.db.connection import Connection
from stealth.inbox import classifier

LINK_CONFIRMED = "link_confirmed"  # the person used the link in a company's email
BOUNCE_UNSURE = "bounce_unsure"  # an email nothing ties to our letter says it didn't arrive
BOUNCE_ANSWERED = "bounce_answered"  # and the person said whether that's right
BOUNCE_FILED = "bounce_filed"  # one that is about our letter, and changes nothing
REPLY_READ = "reply_read"  # the person opened an email that came after a case was settled

TO_READ = (Status.REPLIED.value, Status.NEEDS_YOU.value)
# While one of these is the status, a letter is out and nobody has said that it arrived.
CAN_BOUNCE = (Status.SENT, Status.COMPLAINT_SENT)
# A reply that comes in one of these moves the case, or is among the things to read already.
HEARD = (
    *TO_READ,
    Status.SENT.value,
    Status.EXTENDED.value,
    Status.ID_REQUESTED.value,
    Status.COMPLAINT_SENT.value,
)


@dataclass(frozen=True)
class Email:
    """One reply, as it was read when it came."""

    message_id: int
    kind: str
    confident: bool
    proven: bool  # it answers our letter
    sender: str
    urls: tuple[str, ...] = ()
    earlier: bool = False  # sent before the letter the company is to answer now

    @property
    def link(self) -> bool:
        return self.kind == classifier.VERIFY_LINK

    @property
    def answers(self) -> bool:
        """It shows that a letter arrived. A mail system that turns one away can send an
        out-of-office reply as well."""
        return (
            self.proven
            and self.sender != "failed"
            and not self.earlier
            and self.kind != classifier.AUTO_REPLY
        )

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
                bool(data.get("earlier")),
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

    Until they do, nobody writes to or complains about the company. A reply that answers our
    letter settles it, before the question or after, as the letter arrived; so does the person
    saying what any later reply means. Anyone can send such an email, so there is one question
    for a company however many come, and after "no" the next one is only filed, until another
    letter goes there."""
    if case.status not in CAN_BOUNCE or not case.contact:
        return None
    if not conn.execute(
        "SELECT 1 FROM message WHERE case_id = ? AND kind = 'unmatched_bounce'", (case.id,)
    ).fetchone():
        return None
    return bounces(conn, case).asked


@dataclass
class Bounces:
    """What is known about whether the latest letter arrived, or complaint, if one followed."""

    asked: int | None = None  # the email the person is asked about
    settled: bool = False  # there is nothing to ask, however many more come
    answered: bool = False  # a reply to our letter has come since it went: it arrived


def bounces(conn: Connection, case: Case, until: datetime | None = None) -> Bounces:
    """Worked out whatever the case's status, which `unsure_bounce` looks at too. `until`: as it
    stood then, whatever has happened since."""
    contact = (case.contact or "").lower()
    found = Bounces()
    heard = False  # from anyone who says they're the company, since the question
    for event, email in _history(conn, case):
        payload = event["payload"]
        if until is not None and datetime.fromisoformat(event["at"]) >= until:
            break
        if email is not None:
            if email.proven and email.sender != "failed" and not email.earlier:
                found.asked, found.settled = None, True
                found.answered |= email.answers
            heard = True
        elif event["type"] == BOUNCE_UNSURE and not found.settled:
            if until is not None or str(payload.get("contact")).lower() == contact:
                found.asked, heard = int(payload["message"]), False
        elif event["type"] == BOUNCE_ANSWERED:
            found.asked, found.settled = None, True
        elif event["type"] == "status_changed":
            before, after = payload.get("before"), payload.get("after")
            if after == Status.COMPLAINT_SENT.value:
                found.settled = found.answered = False
            elif after == Status.SENT.value and before == Status.QUEUED.value:
                found, heard = Bounces(), False
            elif event["actor"] == "you" and heard and before in TO_READ:
                found.asked, found.settled = None, True
    return found


def answered_since(conn: Connection, case: Case, letter: Mapping[str, Any]) -> bool:
    """They have answered since this letter of ours went, so it arrived."""
    went = (datetime.fromisoformat(letter["occurred_at"]), letter["id"])
    came = {
        row["id"]: datetime.fromisoformat(row["occurred_at"])
        for row in conn.execute(
            "SELECT id, occurred_at FROM message WHERE case_id = ? AND kind = 'reply'", (case.id,)
        )
    }
    return any(
        email.answers and (came[email.message_id], email.message_id) > went
        for email in _emails(conn, case)
    )


def later_replies(conn: Connection) -> dict[int, Email]:
    """For each case, the newest email that says it's from the company and came when nothing was
    waiting for one: after it was settled, say, or after our letter bounced. It moves nothing,
    so the person is told until they open it, or the case moves on."""
    # Most cases have none, so the history is read only for those that may.
    rows = conn.execute(
        "SELECT case_id, max(CASE WHEN type = 'reply_received' THEN id END) AS came, "
        "max(CASE WHEN type IN ('status_changed', ?) THEN id END) AS dealt_with "
        "FROM event WHERE case_id IS NOT NULL GROUP BY case_id "
        "HAVING came IS NOT NULL AND (dealt_with IS NULL OR came > dealt_with)",
        (REPLY_READ,),
    ).fetchall()
    found = {}
    for row in rows:
        case = get_case(conn, row["case_id"])
        if case.status.value in HEARD:
            continue
        for event, email in reversed(_history(conn, case)):
            if event["type"] in ("status_changed", REPLY_READ):
                break
            link = case.status is Status.AWAITING_FORM and email is not None and email.link
            if email is not None and not email.files_itself and not link:
                found[case.id] = email
                break
    return found
