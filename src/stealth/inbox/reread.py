"""Reading stored replies again, after Stealth learns to read them better.

Each case waiting on the person (a reply to read, a refusal, a request for ID) has its latest
reply read again with today's rules, from the copy kept on disk. Where the new reading is clear and
the reply provably answers our letter, the case moves as it would have if the reply arrived today:

- an acknowledgement goes back to "Letter sent", with the deadline unchanged (a "refusal" that
  was only an acknowledgement goes back to a reply to read);
- "held nothing", "can only find people by a device ID", "removed" and the rest are recorded;
- a "refusal" that now reads as something else goes back to a reply to read, so Autopilot never
  sends a complaint over it.

One kind of case not waiting on the person is read again too: a reply Stealth itself filed as an
acknowledgement or an automatic message, and has not written to the company since. If today's
rules would no longer file it (it asks for something, or says the request won't be dealt with
by email), it becomes a reply to read. That is the only way the person ever sees it.

Every reply since the last letter counts, not only the newest: an acknowledgement that arrives
after a reply that asks for something doesn't answer it, so the case still waits for the person.

Three things are never undone: an answer the person recorded themselves; a case an earlier run
brought back to be read, which waits for them however often this runs; and a formal complaint, so
no case goes back to waiting for a reply after one and gets a second.

Nothing is sent, and nothing else changes. Without `live`, it only reports what it would do.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from email.message import EmailMessage
from typing import Any

from stealth import autopilot
from stealth.cases.engine import OUTCOMES, apply_outcome
from stealth.cases.state import Case, Status, all_cases, transition
from stealth.db import events
from stealth.inbox import classifier, parsing
from stealth.inbox.processor import (
    ACTS_ON,
    Matcher,
    _body_text,
    _can_apply,
    _html_links,
    _own_addresses,
    _sent_on,
    _stored,
    outcome_of,
)
from stealth.inbox.sender import UNCONFIRMED, Origin, check, sent_to, subject
from stealth.mail.providers import authserv_ids
from stealth.profiles.store import Profile
from stealth.registry.loader import load_registry

log = logging.getLogger(__name__)

WAITING = (Status.REPLIED, Status.REFUSED, Status.ID_REQUESTED)
FILED = (Status.SENT, Status.EXTENDED, Status.COMPLAINT_SENT)  # where a filed reply leaves a case
SETTLED = (Status.REMOVED, Status.NO_DATA)  # all that may be recorded after a complaint
NOTHING_TO_DO = (classifier.ACKNOWLEDGED, classifier.AUTO_REPLY)
REASON = "reply read again with Stealth's newer rules"
STEALTH = ("stealth", autopilot.ACTOR)  # who moved a case; anyone else is the person


@dataclass(frozen=True)
class Change:
    case: Case
    before: Status
    after: Status
    reading: str  # the new reading's kind


@dataclass
class Report:
    read: int = 0
    changes: list[Change] = field(default_factory=list)
    readings_updated: int = 0


@dataclass(frozen=True)
class Reply:
    id: int
    raw: bytes | None  # None: its file is gone
    stored: dict[str, object]

    @property
    def filed(self) -> bool:
        """Stealth itself read it as nothing to do."""
        return self.stored.get("kind") in NOTHING_TO_DO and bool(self.stored.get("confident"))


def _replies(profile: Profile, case: Case) -> list[Reply]:
    """The replies no letter has gone out after, oldest first. By time as well as by row number:
    after a rebuild from Gmail every letter is stored before every reply, so a complaint sent
    after a reply has a lower number than it."""
    rows = profile.conn.execute(
        "SELECT id, path, classification FROM message AS reply "
        "WHERE case_id = ? AND direction = 'in' AND kind = 'reply' AND NOT EXISTS ("
        "SELECT 1 FROM message AS letter WHERE letter.case_id = reply.case_id "
        "AND letter.direction = 'out' "
        "AND (letter.id > reply.id OR letter.occurred_at > reply.occurred_at)) "
        "ORDER BY occurred_at, id",
        (case.id,),
    ).fetchall()
    replies = []
    for row in rows:
        path = profile.folder / row["path"]
        stored = json.loads(row["classification"]) if row["classification"] else {}
        replies.append(Reply(row["id"], path.read_bytes() if path.exists() else None, stored))
    return replies


def _latest(profile: Profile, case: Case) -> tuple[int, bytes, dict[str, object]] | None:
    row = profile.conn.execute(
        "SELECT id, path, classification FROM message "
        "WHERE case_id = ? AND direction = 'in' "
        "AND kind = 'reply' ORDER BY occurred_at DESC, id DESC LIMIT 1",
        (case.id,),
    ).fetchone()
    if row is None:
        return None
    path = profile.folder / row["path"]
    if not path.exists():
        return None
    stored = json.loads(row["classification"]) if row["classification"] else {}
    return row["id"], path.read_bytes(), stored


def _earlier_asks(profile: Profile, case: Case, latest_id: int) -> bool:
    """A reply before the newest may hold something the person needs. One that can't be read
    counts: nobody can say it doesn't."""
    return any(
        reply.raw is None or not _read(reply.raw)[1].needs_nothing
        for reply in _replies(profile, case)
        if reply.id != latest_id
    )


def _as_shown(
    profile: Profile, case: Case, message_id: int, reading: classifier.Classification
) -> classifier.Classification:
    """The page shows the newest reply's reading. "Nothing to do" would be wrong while an earlier
    reply still asks for something, so then it's kept as unsure: the person is told to look."""
    if reading.needs_nothing and _earlier_asks(profile, case, message_id):
        return replace(reading, confident=False)
    return reading


def _last_move(profile: Profile, case: Case) -> dict[str, Any] | None:
    moves = [e for e in events.for_case(profile.conn, case.id) if e["type"] == "status_changed"]
    return moves[-1] if moves else None


def _brought_back(case: Case, move: dict[str, Any] | None) -> bool:
    """An earlier run put this reply in front of the person, and the case hasn't moved since."""
    return (
        case.status is Status.REPLIED
        and move is not None
        and move["payload"].get("reason") == REASON
    )


def _finish_bringing_back(
    profile: Profile,
    case: Case,
    message_id: int,
    raw: bytes,
    stored: dict[str, object],
    report: Report,
) -> None:
    """The page mustn't say "nothing to do" for a reply brought back to be read: Stealth may have
    stopped just after moving the case, or an acknowledgement may have come since. The case
    itself stays where it is, and any other reading is kept as it was."""
    if stored.get("kind") not in NOTHING_TO_DO or not stored.get("confident"):
        return
    reading = _as_shown(profile, case, message_id, _read(raw)[1])
    if not reading.needs_nothing:
        _keep(profile, message_id, reading, stored, report)


def _read(raw: bytes) -> tuple[EmailMessage, classifier.Classification]:
    message = EmailMessage()
    try:
        message = parsing.parse(raw)
        return message, classifier.classify(
            subject(message), _body_text(message), message, _html_links(message)
        )
    except Exception as exc:  # as when it arrived: it's the person's to read
        log.warning("A stored email couldn't be read: %s", type(exc).__name__)
        return message, classifier.UNREAD


class _Senders:
    """Who sent a stored reply. One stored before Stealth kept that is checked now, from the
    copy on file. (It can only make Stealth act less: the reply must answer our letter too.)"""

    def __init__(self, profile: Profile) -> None:
        self.profile = profile
        self.matcher: Matcher | None = None

    def origin(self, case: Case, raw: bytes, stored: dict[str, object]) -> Origin:
        origin = Origin.of(stored)
        if origin.sender:
            return origin
        if self.matcher is None:
            self.matcher = Matcher(self.profile, load_registry())
        account = self.profile.mail_account()
        try:
            message = parsing.parse(raw)
        except Exception:  # nobody can read it, so nothing vouches for it either
            return replace(origin, sender=UNCONFIRMED, addressed=False)
        domains = self.matcher.domains[case.id]
        return replace(
            origin,
            sender=check(message, domains, authserv_ids(account)),
            addressed=sent_to(
                message, _own_addresses(self.profile, account.address if account else "")
            ),
        )


def _keep(
    profile: Profile,
    message_id: int,
    reading: classifier.Classification,
    stored: dict[str, object],
    report: Report,
    origin: Origin | None = None,
) -> None:
    kept = Origin.of(stored) if origin is None else origin
    profile.conn.execute(
        "UPDATE message SET classification = ? WHERE id = ?",
        (json.dumps(_stored(reading, kept)), message_id),
    )
    report.readings_updated += 1


def _filed_by_stealth(profile: Profile, case: Case) -> list[Reply]:
    """The replies Stealth's own reading filed as nothing to do (not the person saying so), with
    nothing done about the case since each: no letter, and no change of status by Stealth or by
    the person. Any doubt leaves one out."""
    arrived = 0  # replies since the case last moved
    for event in events.for_case(profile.conn, case.id):
        if event["type"] == "reply_received":
            arrived += 1
        elif event["type"] == "status_changed":
            arrived = 0
    if not arrived:
        return []
    return [reply for reply in _replies(profile, case)[-arrived:] if reply.filed]


def _unfile(profile: Profile, case: Case, report: Report, live: bool) -> None:
    """A filed reply that today's rules wouldn't file goes to the person. Nothing is settled."""
    readings = [
        (reply, _read(reply.raw)[1])
        for reply in _filed_by_stealth(profile, case)
        if reply.raw is not None
    ]
    if not readings:
        return
    report.read += 1
    hidden = [reading for _reply, reading in readings if not reading.needs_nothing]
    if not hidden:
        return
    if live:
        # The move first: if Stealth stops between the two, the case is still shown to the
        # person, and the next reading-again brings the stored readings up to date. (Not one
        # transaction: `transition` opens its own.)
        transition(profile.conn, case, Status.REPLIED, actor="stealth", reason=REASON)
        for reply, reading in readings:
            kept = _as_shown(profile, case, reply.id, reading)
            _keep(profile, reply.id, kept, reply.stored, report)
    report.changes.append(Change(case, case.status, Status.REPLIED, hidden[-1].kind))


def _target(case: Case, reading: classifier.Classification, earlier_asks: bool) -> Status | None:
    """Where the case goes when the new reading isn't an outcome to record, or None."""
    if reading.needs_nothing:
        if case.status is Status.REFUSED:
            return Status.REPLIED  # left as a refusal, it would get a formal complaint
        if earlier_asks:
            return None  # an acknowledgement doesn't answer what an earlier reply asked
        if case.complaint_on:
            return None  # back at "sent" and past its deadline, it would be complained about again
        return Status.SENT if case.status is Status.REPLIED and case.deadline_on else None
    if case.status is Status.REFUSED and reading.kind != classifier.REFUSED:
        return Status.REPLIED
    return None


def reread(profile: Profile, *, live: bool = False) -> Report:
    report, who = Report(), _Senders(profile)
    for case in all_cases(profile.conn):
        if case.status in FILED:
            _unfile(profile, case, report, live)
            continue
        if case.status not in WAITING:
            continue
        latest = _latest(profile, case)
        if latest is None:
            continue
        message_id, raw, stored = latest
        move = _last_move(profile, case)
        if move is not None and move["actor"] not in STEALTH:
            continue  # the person's own answer stands
        if _brought_back(case, move):
            if live:
                _finish_bringing_back(profile, case, message_id, raw, stored, report)
            continue
        message, reading = _read(raw)
        origin = who.origin(case, raw, stored)
        earlier_asks = reading.needs_nothing and _earlier_asks(profile, case, message_id)
        report.read += 1
        if live:
            kept = replace(reading, confident=False) if earlier_asks else reading
            _keep(profile, message_id, kept, stored, report, origin)
        acts = (
            origin.counts
            and reading.confident
            and reading.kind in ACTS_ON
            and not reading.needs_nothing
            and not (case.complaint_on and OUTCOMES[outcome_of(reading.kind)] not in SETTLED)
            and _can_apply(case, reading, _sent_on(profile, case, message))
        )
        if acts:
            outcome = outcome_of(reading.kind)
            after = OUTCOMES[outcome]
            if after is case.status:
                continue
            if live:
                apply_outcome(profile, case, outcome, actor="stealth", reason=REASON)
            report.changes.append(Change(case, case.status, after, reading.kind))
            continue
        target = _target(case, reading, earlier_asks)
        if target is None or target is case.status:
            continue
        if live:
            transition(profile.conn, case, target, actor="stealth", reason=REASON)
        report.changes.append(Change(case, case.status, target, reading.kind))
    return report
