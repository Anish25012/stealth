"""Reading replies. Read-only on the mailbox, and cautious with what it concludes.

Every reply is read (see `classifier`) and the reading is kept with it. Stealth acts by itself
only when two things are both true: the reading is clear, and the email provably answers our
letter (it's threaded to it, or quotes the case reference). Anyone can put a company's domain in
a From header, so a reply matched only by its sender is never acted on: it waits for a person,
with Stealth's best guess beside it. "We've received your request" and out-of-office replies are
filed on the case without asking anyone to read them.

On Autopilot, a "click the link to confirm your request" email may have its link visited, under the
stricter rules in `verify` (the company's own HTTPS site, one plain visit, no CAPTCHA). A form
case's legal clock starts once that's done.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage

from stealth import autopilot, followups
from stealth.cases.engine import OUTCOMES, apply_outcome, jurisdiction_of, mark_sent, save_message
from stealth.cases.state import TRANSITIONS, Case, Status, all_cases, get_case, transition
from stealth.core import clock
from stealth.core.watch import Watch
from stealth.db import events
from stealth.inbox import classifier, verify
from stealth.inbox.classifier import Classification
from stealth.mail.base import Mailbox
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker

REF_RE = re.compile(r"STL-[0-9A-F]{8}")
BOUNCE_SENDERS = re.compile(r"^(mailer-daemon|postmaster|mail-daemon)@", re.IGNORECASE)
# A DSN status of 5.x.x is permanent. 4.x.x is "still trying", which is not a dead contact.
PERMANENT_STATUS = re.compile(r"^Status:\s*5\.\d+\.\d+", re.IGNORECASE | re.MULTILINE)
FINAL_RECIPIENT = re.compile(r"^Final-Recipient:\s*[^;]*;\s*(\S+)", re.IGNORECASE | re.MULTILINE)

AWAITING_REPLY = {Status.SENT, Status.EXTENDED, Status.ID_REQUESTED, Status.COMPLAINT_SENT}
CAN_BOUNCE = {Status.SENT, Status.COMPLAINT_SENT}
# Where a "click to confirm" link may be followed: waiting on a reply, or on a web form.
CAN_VERIFY = AWAITING_REPLY | {Status.AWAITING_FORM, Status.REPLIED}
# What Stealth may record by itself from a clear reply. Web forms and "more details" always go
# to the person: they need something only the person can do.
ACTS_ON = (
    classifier.REMOVED,
    classifier.NO_DATA,
    classifier.ID_REQUESTED,
    classifier.EXTENDED,
    classifier.REFUSED,
    classifier.CANT_IDENTIFY,
)
# A reply kind, and the outcome it records. "Can only find people by a device ID" is recorded as
# held nothing: they can't tie anything to the name and email the letter gave (Article 11).
OUTCOME_OF = {classifier.CANT_IDENTIFY: "no_data"}


def outcome_of(kind: str) -> str:
    return OUTCOME_OF.get(kind, kind)


@dataclass
class InboxReport:
    replies: list[str] = field(default_factory=list)  # for a person to read
    bounces: list[str] = field(default_factory=list)
    unmatched: int = 0
    resolved: list[tuple[str, str]] = field(default_factory=list)  # (company, what it meant)
    acknowledged: list[str] = field(default_factory=list)  # filed: nothing to do
    verified: list[str] = field(default_factory=list)  # confirmation links Autopilot opened


def _body_text(message: EmailMessage) -> str:
    """All readable text, including the machine-readable part of a bounce."""
    chunks: list[str] = []
    for part in message.walk():
        kind = part.get_content_type()
        if kind == "message/delivery-status":
            # The parser splits this into header blocks, so join them back into text.
            chunks.extend(str(block) for block in part.get_payload())
        elif kind.startswith("text/"):
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                chunks.append(payload.decode(errors="replace"))
    return "\n".join(chunks)


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower()


def _domain_matches(sender_domain: str, domains: set[str]) -> bool:
    return any(sender_domain == d or sender_domain.endswith(f".{d}") for d in domains)


class Matcher:
    """Finds the case a message belongs to, strongest evidence first."""

    def __init__(self, profile: Profile, brokers: dict[str, Broker]) -> None:
        self.cases = all_cases(profile.conn)
        self.by_ref = {c.ref: c for c in self.cases}
        self.by_id = {c.id: c for c in self.cases}
        self.sent_ids = {}
        for row in profile.conn.execute(
            "SELECT rfc_message_id, case_id, subject FROM message WHERE direction = 'out'"
        ):
            self.sent_ids[row["rfc_message_id"]] = row["case_id"]
            # A letter on file under an older reference (a rebuilt profile that had two) still
            # belongs to this case, so a reply quoting it does too.
            older = REF_RE.search(row["subject"] or "")
            if older and older.group() not in self.by_ref and row["case_id"] in self.by_id:
                self.by_ref[older.group()] = self.by_id[row["case_id"]]
        self.domains: dict[int, set[str]] = {}
        for case in self.cases:
            names = {case.broker_domain.lower()}
            if case.contact:
                names.add(_domain(case.contact))
            broker = brokers.get(case.broker_id)
            if broker:
                names.update(broker.all_domains)
            self.domains[case.id] = names

    def match(self, message: EmailMessage, sender: str, text: str) -> tuple[Case | None, bool]:
        """The case, and whether the email provably answers our letter (not just its sender)."""
        threaded = f"{message.get('In-Reply-To', '')} {message.get('References', '')}".split()
        for message_id in threaded:
            if message_id in self.sent_ids:
                return self.by_id[self.sent_ids[message_id]], True
        ref = REF_RE.search(f"{message.get('Subject', '')}\n{text}")
        if ref and ref.group() in self.by_ref:
            return self.by_ref[ref.group()], True
        sender_domain = _domain(sender)
        hits = [c for c in self.cases if _domain_matches(sender_domain, self.domains[c.id])]
        return (hits[0] if len(hits) == 1 else None), False

    def match_bounce(self, text: str) -> Case | None:
        ref = REF_RE.search(text)
        if ref and ref.group() in self.by_ref:
            return self.by_ref[ref.group()]
        recipient = FINAL_RECIPIENT.search(text)
        target = recipient.group(1).lower() if recipient else ""
        for case in self.cases:
            if case.contact and case.contact.lower() == target:
                return case
        return None


def _is_bounce(message: EmailMessage, sender: str) -> bool:
    return (
        message.get_content_type() == "multipart/report"
        and message.get_param("report-type") == "delivery-status"
    ) or bool(BOUNCE_SENDERS.match(sender))


def _seen(profile: Profile, message_id: str) -> bool:
    row = profile.conn.execute(
        "SELECT 1 FROM message WHERE rfc_message_id = ?", (message_id,)
    ).fetchone()
    return row is not None


def _flag_contact(profile: Profile, case: Case) -> None:
    profile.conn.execute(
        "INSERT OR REPLACE INTO broker_contact_flag (broker_id, contact, reason, flagged_at) "
        "VALUES (?, ?, 'bounced', ?)",
        (case.broker_id, case.contact or "", clock.now().isoformat()),
    )


def _earliest_date(profile: Profile, today: date) -> date:
    row = profile.conn.execute("SELECT min(created_at) AS first FROM cases").fetchone()
    if not row["first"]:
        return today
    return datetime.fromisoformat(row["first"]).date() - timedelta(days=1)


def process_inbox(
    profile: Profile,
    mailbox: Mailbox,
    brokers: dict[str, Broker],
    *,
    follow_links: bool = False,
    get: verify.Get | None = None,
    own: str | None = None,
    watch: Watch | None = None,
) -> InboxReport:
    """Match new mail to cases. Safe to run repeatedly: each message is handled once.

    `follow_links` (Autopilot): open "click to confirm" links that pass `verify`'s rules.
    """
    watch = watch or Watch()
    today = clock.local_date(jurisdiction_of(profile).tz)
    matcher = Matcher(profile, brokers)
    report = InboxReport()
    for item in mailbox.fetch_since(_earliest_date(profile, today)):
        if not watch.step():
            break  # not marked as seen, so the next check reads the rest
        handle(profile, matcher, item.raw, report, follow_links=follow_links, get=get, own=own)
    return report


def handle(
    profile: Profile,
    matcher: Matcher,
    raw: bytes,
    report: InboxReport,
    *,
    follow_links: bool = False,
    get: verify.Get | None = None,
    own: str | None = None,
) -> None:
    """Read one email and act on it. Each message is handled once, however often it's seen."""
    if own is None:
        account = profile.mail_account()
        own = account.address if account else ""
    own = own.lower()
    message = email.message_from_bytes(raw, policy=email.policy.default)
    message_id = str(message.get("Message-ID") or hashlib.sha256(raw).hexdigest())
    if _seen(profile, message_id):
        return
    sender = email.utils.parseaddr(str(message.get("From", "")))[1].lower()
    text = _body_text(message)

    if _is_bounce(message, sender):
        case = matcher.match_bounce(text)
        if case and PERMANENT_STATUS.search(text):
            case = get_case(profile.conn, case.id)  # it may have moved since the matcher looked
            _record(profile, case, raw, message_id, sender, message, "bounce")
            _flag_contact(profile, case)
            if case.status in CAN_BOUNCE:
                transition(profile.conn, case, Status.BOUNCED, reason="email bounced")
            report.bounces.append(case.broker_name)
        return

    if sender == own:
        return  # our own BCC copy
    case, proven = matcher.match(message, sender, text)
    if case is None:
        report.unmatched += 1
        return
    case = get_case(profile.conn, case.id)
    reading = classifier.classify(str(message.get("Subject", "")), text, message)
    path = _record(profile, case, raw, message_id, sender, message, "reply", reading, proven)
    events.append(
        profile.conn,
        "reply_received",
        case_id=case.id,
        sender=sender,
        reading=reading.kind,
        confident=reading.confident,
    )
    if follow_links and _verified(
        profile, case, reading, proven, message, matcher.domains[case.id], get, report
    ):
        return
    _act_on(profile, case, reading, proven, report, message_id, path, message)


def _verified(
    profile: Profile,
    case: Case,
    reading: Classification,
    proven: bool,
    message: EmailMessage,
    domains: set[str],
    get: verify.Get | None,
    report: InboxReport,
) -> bool:
    """Follow a confirmation link if it's safe. True when that settled the email."""
    if not (reading.kind == classifier.VERIFY_LINK and reading.confident):
        return False
    if case.status not in CAN_VERIFY:
        return False
    result = verify.follow(reading.urls, domains, message, get, proven=proven, confident=True)
    if not result.done:
        events.append(
            profile.conn,
            "verify_skipped",
            case_id=case.id,
            actor=autopilot.ACTOR,
            reason=result.why,
            hops=result.hops,
            pressed=result.pressed,
            held=result.held,
        )
        return False  # the person gets it, with the reason on the case
    autopilot.record(profile, case, "verify", result.why, hops=result.hops, pressed=result.pressed)
    if case.status is Status.AWAITING_FORM:
        mark_sent(profile, case, jurisdiction_of(profile), actor=autopilot.ACTOR)
    report.verified.append(case.broker_name)
    return True


def _act_on(
    profile: Profile,
    case: Case,
    reading: Classification,
    proven: bool,
    report: InboxReport,
    message_id: str,
    path: str,
    message: EmailMessage,
) -> None:
    if proven and followups.file_repeat(profile, case, reading):
        report.acknowledged.append(case.broker_name)
        return
    if reading.needs_nothing and case.status in AWAITING_REPLY:
        report.acknowledged.append(case.broker_name)  # filed on the case; the clock keeps running
        return
    if (
        proven
        and reading.confident
        and reading.kind in ACTS_ON
        and _can_apply(case, reading, _sent_on(profile, case, message))
    ):
        apply_outcome(
            profile,
            case,
            outcome_of(reading.kind),
            actor="stealth",
            reason=f"reply read: {reading.label}",
        )
        events.append(
            profile.conn,
            "auto_settled",
            case_id=case.id,
            actor="stealth",
            outcome=outcome_of(reading.kind),
            quote=reading.quote,
            rfc_message_id=message_id,
            path=path,
            scores=reading.scores,
        )
        report.resolved.append((case.broker_name, reading.label))
        return
    if case.status in AWAITING_REPLY:
        transition(profile.conn, case, Status.REPLIED, reason="reply received")
    report.replies.append(case.broker_name)


def _sent_on(profile: Profile, case: Case, message: EmailMessage) -> date:
    """The day the company sent this reply: its own date, when that's believable (not in the
    future, not before the letter it answers), otherwise the day Stealth read it."""
    tz = jurisdiction_of(profile).tz
    today = clock.local_date(tz)
    try:
        stamp = email.utils.parsedate_to_datetime(str(message.get("Date", "")))
    except (TypeError, ValueError):
        return today
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)  # as a rebuild reads it
    day = clock.to_local_date(stamp, tz)
    earliest = case.last_request_on or today
    return day if earliest <= day <= today else today


def _can_apply(case: Case, reading: Classification, sent_on: date) -> bool:
    target = OUTCOMES[outcome_of(reading.kind)]
    if target is Status.EXTENDED and case.relevant_time is None:
        return False
    if target is Status.EXTENDED and case.deadline_on is not None and sent_on > case.deadline_on:
        # A company has to say it needs longer within the first month. Said after the deadline
        # has passed, it isn't taken on trust: the person reads it and decides.
        return False
    if target is Status.REFUSED and case.complaint_on:
        return False  # refused after a complaint means the ICO: a person takes that step
    if target in (Status.REMOVED, Status.NO_DATA) and case.last_request_on is None:
        return False
    return target in TRANSITIONS[case.status] and target is not case.status


def _record(
    profile: Profile,
    case: Case,
    raw: bytes,
    message_id: str,
    sender: str,
    message: EmailMessage,
    kind: str,
    reading: Classification | None = None,
    proven: bool = False,
) -> str:
    path = save_message(
        profile,
        case,
        direction="in",
        kind=kind,
        raw=raw,
        rfc_message_id=message_id,
        sender=sender,
        subject=str(message.get("Subject", "")),
        classification=json.dumps(_stored(reading, proven)) if reading else None,
    )
    return str(path.relative_to(profile.folder))


def _stored(reading: Classification, proven: bool = False) -> dict[str, object]:
    return {
        "kind": reading.kind,
        "confident": reading.confident,
        "quote": reading.quote,
        "urls": list(reading.urls),
        "scores": reading.scores,
        "documents": reading.documents,
        "phone_format": reading.phone_format,
        "addresses": list(reading.addresses),
        "controllers": list(reading.controllers),
        "proven": proven,
        "expects_link": reading.expects_link,
        "marketing_only": reading.marketing_only,
    }
