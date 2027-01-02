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
from stealth.cases import waiting
from stealth.cases.engine import OUTCOMES, apply_outcome
from stealth.cases.state import Case, Status, all_cases, transition
from stealth.db import events
from stealth.db.connection import one_step
from stealth.inbox import classifier, parsing
from stealth.inbox.processor import (
    ACTS_ON,
    Matcher,
    _body_text,
    _can_apply,
    _html_links,
    _own_addresses,
    _sent_before,
    _sent_on,
    _stored,
    answers_the_latest,
    classify,
    outcome_of,
    what_is_known,
)
from stealth.inbox.sender import FAILED, UNCONFIRMED, Origin, check, sent_to
from stealth.mail.providers import authserv_ids
from stealth.profiles.store import Profile
from stealth.registry.loader import load_registry

log = logging.getLogger(__name__)

WAITING = (Status.REPLIED, Status.REFUSED, Status.ID_REQUESTED)
FILED = (Status.SENT, Status.EXTENDED, Status.COMPLAINT_SENT)  # where a filed reply leaves a case
SETTLED = (
    Status.REMOVED,
    Status.NO_DATA,
    Status.CANT_FIND,
)  # all that may be recorded after a complaint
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


def _replies(profile: Profile, case: Case, *, every: bool = False) -> list[Reply]:
    """The replies no letter has gone out after, oldest first. By time as well as by row number:
    after a rebuild from Gmail every letter is stored before every reply, so a complaint sent
    after a reply has a lower number than it. `every`: all of them, in the order they came."""
    rows = profile.conn.execute(
        "SELECT id, path, classification FROM message AS reply "
        "WHERE case_id = ? AND direction = 'in' AND kind = 'reply' AND (? OR NOT EXISTS ("
        "SELECT 1 FROM message AS letter WHERE letter.case_id = reply.case_id "
        "AND letter.direction = 'out' "
        "AND (letter.id > reply.id OR letter.occurred_at > reply.occurred_at))) "
        "ORDER BY CASE WHEN ? THEN id ELSE occurred_at END, id",
        (case.id, every, every),
    ).fetchall()
    replies = []
    for row in rows:
        path = profile.folder / row["path"]
        stored = json.loads(row["classification"]) if row["classification"] else {}
        replies.append(Reply(row["id"], path.read_bytes() if path.exists() else None, stored))
    return replies


def _latest(profile: Profile, case: Case) -> tuple[int, bytes, dict[str, object], str] | None:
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
    return row["id"], path.read_bytes(), stored, row["occurred_at"]


def _earlier_asks(profile: Profile, case: Case, latest_id: int) -> bool:
    """A reply before the newest may hold something the person needs. One that can't be read
    counts: nobody can say it doesn't."""
    return any(
        reply.raw is None or not _read(reply.raw, case, profile)[1].needs_nothing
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
    reading = _as_shown(profile, case, message_id, _read(raw, case, profile)[1])
    if not reading.needs_nothing:
        _keep(profile, message_id, reading, stored, report)


def _read(
    raw: bytes, case: Case | None = None, profile: Profile | None = None
) -> tuple[EmailMessage, classifier.Classification]:
    message = EmailMessage()
    try:
        message = parsing.parse(raw)
        known = what_is_known(profile, case) if profile and case else ("",)
        return message, classify(message, _body_text(message), _html_links(message), *known)
    except Exception as exc:  # as when it arrived: it's the person's to read
        log.warning("A stored email couldn't be read: %s", type(exc).__name__)
        return message, classifier.UNREAD


class _Origins:
    """Where a stored reply came from, and what it answers. What the version that stored it didn't
    keep is worked out now, from the copy on file and the letters that had gone when it came, by
    the rules for new mail. Whatever can't be worked out is taken not to be so."""

    def __init__(self, profile: Profile) -> None:
        self.profile = profile
        self.matcher: Matcher | None = None

    def origin(self, case: Case, raw: bytes | None, stored: dict[str, object], came: str) -> Origin:
        origin = Origin.of(stored)
        if origin.sender and "latest" in stored and "named" in stored:
            return origin
        origin = replace(origin, latest=False, named=False, closed=self._closed(case, stored))
        nobody = origin if origin.sender else replace(origin, sender=UNCONFIRMED, addressed=False)
        if raw is None:
            return nobody
        if self.matcher is None:
            self.matcher = Matcher(self.profile, load_registry())
        try:
            message = parsing.parse(raw)
        except Exception:  # nobody can read it, so nothing vouches for it either
            return nobody
        if not origin.sender:
            account = self.profile.mail_account()
            began = self.matcher.request_began(self.profile, case)
            origin = replace(
                origin,
                earlier=origin.earlier or _sent_before(began, case, message),
                sender=check(message, self.matcher.domains[case.id], authserv_ids(account)),
                addressed=sent_to(
                    message, _own_addresses(self.profile, account.address if account else "")
                ),
            )
        latest, named = answers_the_latest(self.profile, self.matcher, case, message, came)
        return replace(origin, latest=latest, named=named)

    def _closed(self, case: Case, stored: dict[str, object]) -> bool:
        """An earlier version both asked whether our letter arrived and took this reply for the
        answer. One that this version asked is answered by this version's rules."""
        return Origin.closed_before(stored) and any(
            "named" not in json.loads(row["classification"] or "{}")
            for row in self.profile.conn.execute(
                "SELECT classification FROM message WHERE case_id = ? "
                "AND kind = 'unmatched_bounce'",
                (case.id,),
            )
        )


def check_old_replies(profile: Profile) -> None:
    """What earlier versions didn't keep about a reply is worked out once: who sent it (up to
    0.5.0), and whether it shows that our newest letter arrived (up to 0.5.2). So nothing is ever
    done on what is missing. No case moves here, no question that was closed is asked again, and
    none that is open is closed."""
    origins = _Origins(profile)
    known = {case.id: case for case in all_cases(profile.conn)}
    for row in profile.conn.execute(
        "SELECT id, case_id, path, classification, occurred_at FROM message "
        "WHERE direction = 'in' AND kind = 'reply' AND classification IS NOT NULL "
        "AND (coalesce(json_extract(classification, '$.sender'), '') = '' "
        "OR json_extract(classification, '$.latest') IS NULL "
        "OR json_extract(classification, '$.named') IS NULL)"
    ).fetchall():
        case, stored = known.get(row["case_id"]), json.loads(row["classification"])
        origin = Origin.of(stored)
        origin = replace(origin, sender=origin.sender or UNCONFIRMED, latest=False, named=False)
        try:
            if case is not None:
                raw = _copy(profile, row["path"])
                origin = origins.origin(case, raw, stored, row["occurred_at"])
        except Exception as exc:
            log.warning("A stored email couldn't be checked: %s", type(exc).__name__)
        profile.conn.execute(
            "UPDATE message SET classification = ? WHERE id = ?",
            (json.dumps({**stored, **origin.stored()}), row["id"]),
        )


def _copy(profile: Profile, path: str) -> bytes | None:
    try:
        return (profile.folder / path).read_bytes()
    except OSError as exc:
        log.warning("A stored email couldn't be read: %s", type(exc).__name__)
        return None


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


def _filed_by_stealth(profile: Profile, case: Case, whole_round: bool) -> list[Reply]:
    """The replies Stealth's own reading filed as nothing to do (not the person saying so), with
    nothing done about the case since each: no letter, and no change of status by Stealth or by
    the person. Any doubt leaves one out.

    `whole_round`: before a complaint or the ICO, every one of this round. The person never saw
    one that was filed, so nothing deals with it then: not a letter that went after it, not more
    time taken in a later reply, nor what the person said about another."""
    arrived = 0  # replies since then
    for event in events.for_case(profile.conn, case.id):
        moved = event["payload"] if event["type"] == "status_changed" else {}
        if event["type"] == "reply_received":
            arrived += 1
        elif moved and (not whole_round or moved.get("before") == Status.QUEUED.value):
            arrived = 0
    if not arrived:
        return []
    return [reply for reply in _replies(profile, case, every=whole_round)[-arrived:] if reply.filed]


def _read_or_unsure(reply: Reply, case: Case, profile: Profile) -> classifier.Classification:
    """What a stored reply says today. One whose file is gone, or that can't be read, may have
    asked for anything."""
    if reply.raw is not None:
        try:
            return _read(reply.raw, case, profile)[1]
        except Exception as exc:
            log.warning("A stored email couldn't be read: %s", type(exc).__name__)
    return classifier.Classification(classifier.UNKNOWN, False, "", {})


def _bring_back(profile: Profile, case: Case, messages: list[int]) -> None:
    """These are what the person is to read, and not whatever came last."""
    events.append(
        profile.conn, waiting.BROUGHT_BACK, case_id=case.id, actor="stealth", messages=messages
    )


def _unfile(
    profile: Profile, case: Case, report: Report, live: bool, *, whole_round: bool = False
) -> None:
    """A filed reply that today's rules wouldn't file goes to the person. Nothing is settled."""
    readings = [
        (r, _read_or_unsure(r, case, profile))
        for r in _filed_by_stealth(profile, case, whole_round)
    ]
    if not readings:
        return
    report.read += 1
    hidden = [(reply.id, reading) for reply, reading in readings if not reading.needs_nothing]
    if not hidden:
        return
    if live:
        with one_step(profile.conn):
            transition(profile.conn, case, Status.REPLIED, actor="stealth", reason=REASON)
            for reply, reading in readings:
                kept = _as_shown(profile, case, reply.id, reading)
                _keep(profile, reply.id, kept, reply.stored, report)
            _bring_back(profile, case, [number for number, _reading in hidden])
    report.changes.append(Change(case, case.status, Status.REPLIED, hidden[-1][1].kind))


def check_filed(profile: Profile, case: Case) -> bool:
    """Before anything rests on this company's silence, or on its refusal: whether a reply that an
    earlier version filed as nothing to do asks for something by today's rules. If so the person
    gets it."""
    report = Report()
    if case.status in (*FILED, Status.REFUSED):
        _unfile(profile, case, report, live=True, whole_round=True)
    return bool(report.changes)


def _settled_by(
    profile: Profile, case: Case, log_: list[dict[str, Any]], move: int
) -> tuple[str, dict[str, object]] | None:
    """The reply that Stealth settled the case on in event number `move`: the path of its file, and
    what was kept of its reading. The settling itself is on the record straight after the move. A
    re-reading left no such record: it went by the newest reply that had come by then."""
    for event in log_[move + 1 :]:
        if event["type"] == "auto_settled":
            payload = event["payload"]
            return str(payload["path"]), {"kind": classifier.REMOVED, "quote": payload["quote"]}
    came = sum(event["type"] == "reply_received" for event in log_[:move])
    rows = profile.conn.execute(
        "SELECT path, classification, occurred_at FROM message WHERE case_id = ? "
        "AND direction = 'in' AND kind = 'reply' ORDER BY id LIMIT ?",
        (case.id, came),
    ).fetchall()
    if not rows:
        return None
    row = max(enumerate(rows), key=lambda one: (one[1]["occurred_at"], one[0]))[1]
    return row["path"], json.loads(row["classification"] or "{}")


def _only_suppressed(
    profile: Profile, case: Case, path: str, stored: dict[str, object]
) -> classifier.Classification | None:
    """How that reply reads, if it says "suppressed" and not "deleted", or None. The whole email
    says, if it is still there. If not, the one sentence kept of it has to say that the data is
    gone, or nobody knows what the email said."""
    raw = _copy(profile, path)
    if raw is not None:
        reading = _read(raw, case, profile)[1]
        if reading.kind != classifier.UNKNOWN:
            return reading if reading.kind == classifier.SUPPRESSED else None
    quote = str(stored.get("quote", ""))
    if stored.get("kind") not in (classifier.REMOVED, classifier.SUPPRESSED):
        return None
    if classifier.says_gone(quote):
        return None
    return classifier.Classification(classifier.UNKNOWN, False, quote, {})


def check_deleted(profile: Profile, case: Case) -> bool:
    """Up to 0.5.3 Stealth took "suppressed" for "deleted". A case that it settled by itself on
    that word is open again, for the person to read. What the person said themselves stands."""
    if case.status is not Status.REMOVED:
        return False
    log_ = events.for_case(profile.conn, case.id)
    moves = [at for at, event in enumerate(log_) if event["type"] == "status_changed"]
    if not moves or log_[moves[-1]]["actor"] not in STEALTH:
        return False
    found = _settled_by(profile, case, log_, moves[-1])
    if found is None:
        return False
    path, stored = found
    reading = _only_suppressed(profile, case, path, stored)
    if reading is None:
        return False
    reason = "they said suppressed, which isn't deleted"
    row = profile.conn.execute(
        "SELECT id, classification FROM message WHERE case_id = ? AND path = ?", (case.id, path)
    ).fetchone()
    with one_step(profile.conn):
        transition(
            profile.conn, case, Status.REPLIED, actor="stealth", reason=reason, next_action_on=None
        )
        if row is not None:  # or the page would offer the old answer again
            _keep(profile, row["id"], reading, json.loads(row["classification"] or "{}"), Report())
            _bring_back(profile, case, [row["id"]])
    return True


def _target(
    case: Case, reading: classifier.Classification, origin: Origin, earlier_asks: bool
) -> Status | None:
    """Where the case goes when the new reading isn't an outcome to record, or None."""
    if reading.needs_nothing:
        if case.status is Status.REFUSED:
            return Status.REPLIED  # left as a refusal, it would get a formal complaint
        if origin.sender == FAILED:
            return None  # as when it arrives: one that failed its checks waits for the person
        if earlier_asks:
            return None  # an acknowledgement doesn't answer what an earlier reply asked
        if case.complaint_on:
            return None  # back at "sent" and past its deadline, it would be complained about again
        return Status.SENT if case.status is Status.REPLIED and case.deadline_on else None
    if case.status is Status.REFUSED and reading.kind != classifier.REFUSED:
        return Status.REPLIED
    return None


def reread(profile: Profile, *, live: bool = False) -> Report:
    if live:
        check_old_replies(profile)  # before any of them is written back
    report, origins = Report(), _Origins(profile)
    for case in all_cases(profile.conn):
        if case.status in FILED:
            _unfile(profile, case, report, live)
            continue
        if case.status not in WAITING:
            continue
        latest = _latest(profile, case)
        if latest is None:
            continue
        message_id, raw, stored, came = latest
        move = _last_move(profile, case)
        if move is not None and move["actor"] not in STEALTH:
            continue  # the person's own answer stands
        if _brought_back(case, move):
            if live:
                _finish_bringing_back(profile, case, message_id, raw, stored, report)
            continue
        message, reading = _read(raw, case, profile)
        origin = origins.origin(case, raw, stored, came)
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
        target = _target(case, reading, origin, earlier_asks)
        if target is None or target is case.status:
            continue
        if live:
            transition(profile.conn, case, target, actor="stealth", reason=REASON)
        report.changes.append(Change(case, case.status, target, reading.kind))
    return report
