"""Reading stored replies again, after Stealth learns to read them better.

Each case waiting on the person (a reply to read, a refusal, a request for ID) has its latest
reply read again with today's rules, from the copy kept on disk. Where the new reading is clear and
the reply provably answers our letter, the case moves as it would have if the reply arrived today:

- an acknowledgement goes back to "Letter sent", with the deadline unchanged;
- "held nothing", "can only find people by a device ID", "removed" and the rest are recorded;
- a "refusal" that now reads as something else goes back to a reply to read, so Autopilot never
  sends a complaint over it.

One kind of case not waiting on the person is read again too: a reply Stealth itself filed as an
acknowledgement or an automatic message, and has not written to the company since. If today's
rules would no longer file it (it asks for something, or says the request won't be dealt with
by email), it becomes a reply to read. That is the only way the person ever sees it.

Nothing is sent, and nothing else changes. Without `live`, it only reports what it would do.
"""

from __future__ import annotations

import email
import email.policy
import json
from dataclasses import dataclass, field

from stealth.cases.engine import OUTCOMES, apply_outcome
from stealth.cases.state import Case, Status, all_cases, transition
from stealth.db import events
from stealth.inbox import classifier
from stealth.inbox.processor import (
    ACTS_ON,
    _body_text,
    _can_apply,
    _sent_on,
    _stored,
    outcome_of,
)
from stealth.profiles.store import Profile

WAITING = (Status.REPLIED, Status.REFUSED, Status.ID_REQUESTED)
FILED = (Status.SENT, Status.EXTENDED, Status.COMPLAINT_SENT)  # where a filed reply leaves a case
NOTHING_TO_DO = (classifier.ACKNOWLEDGED, classifier.AUTO_REPLY)
REASON = "reply read again with Stealth's newer rules"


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


def _latest(profile: Profile, case: Case) -> tuple[int, bytes, dict[str, object]] | None:
    row = profile.conn.execute(
        "SELECT id, path, classification, occurred_at FROM message "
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


def _filed_by_stealth(
    profile: Profile, case: Case, message_id: int, stored: dict[str, object]
) -> bool:
    """The latest reply was filed as nothing to do by Stealth's own reading (not by the person
    saying so), and nothing has happened to the case since: no letter, and no change of status
    by Stealth or by the person. Any doubt means it's left alone."""
    if stored.get("kind") not in NOTHING_TO_DO or not stored.get("confident"):
        return False
    # By time as well as by row number: after a rebuild from Gmail every letter is stored
    # before every reply, so a complaint sent after this reply has a lower number than it.
    later = profile.conn.execute(
        "SELECT 1 FROM message WHERE case_id = ? AND direction = 'out' AND (id > ? OR "
        "occurred_at > (SELECT occurred_at FROM message WHERE id = ?)) LIMIT 1",
        (case.id, message_id, message_id),
    ).fetchone()
    if later is not None:
        return False
    moved = True  # no record of a reply arriving at all: not ours to touch
    for event in events.for_case(profile.conn, case.id):
        if event["type"] == "reply_received":
            moved = False
        elif event["type"] == "status_changed":
            moved = True
    return not moved


def _unfile(profile: Profile, case: Case, report: Report, live: bool) -> None:
    """A filed reply that today's rules wouldn't file goes to the person. Nothing is settled."""
    latest = _latest(profile, case)
    if latest is None:
        return
    message_id, raw, stored = latest
    if not _filed_by_stealth(profile, case, message_id, stored):
        return
    message = email.message_from_bytes(raw, policy=email.policy.default)
    reading = classifier.classify(str(message.get("Subject", "")), _body_text(message), message)
    report.read += 1
    if reading.needs_nothing:
        return
    if live:
        proven = bool(stored.get("proven", False))
        # The move first: if Stealth stops between the two, the case is still shown to the
        # person, and the next reading-again brings the stored reading up to date.
        transition(profile.conn, case, Status.REPLIED, actor="stealth", reason=REASON)
        profile.conn.execute(
            "UPDATE message SET classification = ? WHERE id = ?",
            (json.dumps(_stored(reading, proven)), message_id),
        )
        report.readings_updated += 1
    report.changes.append(Change(case, case.status, Status.REPLIED, reading.kind))


def _target(case: Case, reading: classifier.Classification) -> Status | None:
    """Where the case goes when the new reading isn't an outcome to record, or None."""
    if reading.needs_nothing:
        return Status.SENT if case.status is Status.REPLIED and case.deadline_on else None
    if case.status is Status.REFUSED and reading.kind != classifier.REFUSED:
        return Status.REPLIED
    return None


def reread(profile: Profile, *, live: bool = False) -> Report:
    report = Report()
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
        message = email.message_from_bytes(raw, policy=email.policy.default)
        reading = classifier.classify(str(message.get("Subject", "")), _body_text(message), message)
        proven = bool(stored.get("proven", False))
        report.read += 1
        if live:
            profile.conn.execute(
                "UPDATE message SET classification = ? WHERE id = ?",
                (json.dumps(_stored(reading, proven)), message_id),
            )
            report.readings_updated += 1
        acts = (
            proven
            and reading.confident
            and reading.kind in ACTS_ON
            and not reading.needs_nothing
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
        target = _target(case, reading)
        if target is None or target is case.status:
            continue
        if live:
            transition(profile.conn, case, target, actor="stealth", reason=REASON)
        report.changes.append(Change(case, case.status, target, reading.kind))
    return report
