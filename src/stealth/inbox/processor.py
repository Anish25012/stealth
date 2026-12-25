"""Reading replies. Read-only on the mailbox, and cautious with what it concludes.

Every reply is read (see `classifier`) and the reading is kept with it. Stealth acts by itself
only when two things are both true: the reading is clear, and the email provably answers our
letter (it's threaded to it, or quotes the case reference). Anyone can put a company's domain in
a From header, so a reply matched only by its sender is never acted on: it waits for a person,
with Stealth's best guess beside it. "We've received your request" and out-of-office replies are
filed on the case without asking anyone to read them.

On Autopilot, a "click the link to confirm your request" email may have its link visited, under the
stricter rules in `verify`: the mail provider vouches for the sender, the email is tied to the
request (it answers our letter, or the company's web form was sent lately), the company's own HTTPS
site, one visit, no CAPTCHA. A form case's legal clock starts once that's done.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage, Message

from stealth import autopilot, followups
from stealth.cases.engine import OUTCOMES, apply_outcome, jurisdiction_of, mark_sent, save_message
from stealth.cases.state import (
    TRANSITIONS,
    Case,
    Status,
    all_cases,
    get_case,
    put_back,
    set_aside,
    transition,
)
from stealth.core import clock
from stealth.core.watch import Watch
from stealth.db import events
from stealth.inbox import classifier, verify
from stealth.inbox import sender as senders
from stealth.inbox.classifier import Classification
from stealth.mail import providers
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
# How long after a web form was sent, or may have been, a "confirm your request" email from that
# company is taken to be about it. It answers no letter, so nothing else ties it to the request.
FORM_DAYS = 14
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

    def match(self, message: Message, sender: str, text: str) -> tuple[Case | None, bool]:
        """The case, and whether the email provably answers our letter (not just its sender)."""
        threaded = senders.raw_headers(message, "In-Reply-To")
        threaded += senders.raw_headers(message, "References")
        for message_id in " ".join(threaded).split():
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
    # Which provider's checks to believe goes with the mailbox the message was read from. An
    # extra mailbox is only ever iCloud or Yahoo, and neither can be relied on for this.
    main = profile.mail_account()
    authserv = providers.authserv_ids(main if main and main.address.lower() == own else None)
    message = email.message_from_bytes(raw, policy=email.policy.default)
    message_id = senders.raw_header(message, "Message-ID") or hashlib.sha256(raw).hexdigest()
    if _seen(profile, message_id):
        return
    sender = email.utils.parseaddr(senders.raw_header(message, "From"))[1].lower()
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
    domains = matcher.domains[case.id]
    tied = proven or _form_sent_lately(profile, case)
    addresses = _own_addresses(profile, own)
    known = senders.check(message, domains, authserv)
    trusted = tied and known == senders.CONFIRMED and senders.sent_to(message, addresses)
    path = _record(
        profile, case, raw, message_id, sender, message, "reply", reading, proven, trusted
    )
    events.append(
        profile.conn,
        "reply_received",
        case_id=case.id,
        sender=sender,
        reading=reading.kind,
        confident=reading.confident,
    )
    if follow_links and _verified(
        profile, case, reading, tied, message, domains, get, report, authserv, addresses
    ):
        return
    case = get_case(profile.conn, case.id)
    _act_on(profile, case, reading, proven, report, message_id, path, message)


def _own_addresses(profile: Profile, mailbox: str) -> set[str]:
    """Every address in the person's details, and the mailbox the message was read from."""
    return {a.lower() for a in (*profile.person().emails, mailbox) if a}


def _form_sent_lately(profile: Profile, case: Case) -> bool:
    """The company's web form was sent, or may have been, in the last `FORM_DAYS` days:

    - Stealth pressed send on it (`form_attempt`), whether or not the page confirmed that; or
    - the case went from "web form to fill in" to sent, because the person said they had filled
      it in or Stealth's own send was confirmed, for a form sent within those days.
    """
    if case.method != "form":
        return False
    today = clock.local_date(jurisdiction_of(profile).tz)
    earliest = today - timedelta(days=FORM_DAYS)
    for event in events.for_case(profile.conn, case.id):
        day = clock.to_local_date(datetime.fromisoformat(event["at"]), jurisdiction_of(profile).tz)
        if not earliest <= day <= today:
            continue
        if event["type"] == "form_attempt":
            return True
        if (
            event["type"] == "status_changed"
            and event["actor"] in ("you", "stealth")  # not by opening an earlier link
            and event["payload"].get("before") == Status.AWAITING_FORM.value
            and event["payload"].get("after") == Status.SENT.value
            # "I sent it a month ago", recorded today, is still a month ago.
            and case.last_request_on is not None
            and earliest <= case.last_request_on
        ):
            return True
    return False


def _own_parts(message: EmailMessage) -> tuple[str, list[tuple[str, str]]]:
    """The company's own words, subject included, from every readable part of the email; and the
    links in it, each with the text it shows."""
    words, anchors = [str(message.get("Subject", ""))], []
    for part in message.walk():
        payload = part.get_payload(decode=True)
        if part.get_content_maintype() == "text" and isinstance(payload, bytes):
            text = payload.decode(errors="replace")
            words.append(classifier.own_words(text))
            if part.get_content_subtype() == "html":
                anchors += verify.anchors(text)
    return "\n\n".join(words), anchors


def _links_opened(profile: Profile, case: Case) -> tuple[set[str], set[str]]:
    """The fingerprint of every link opened for a case, and of those that confirmed the request."""
    opened, confirmed = set(), set()
    for event in events.for_case(profile.conn, case.id):
        if event["type"] == "link_opening":
            opened.add(str(event["payload"].get("link_sha256")))
        elif event["type"] == autopilot.EVENT:
            confirmed.update(event["payload"].get("links", ()))
    return opened, confirmed


def _verified(
    profile: Profile,
    case: Case,
    reading: Classification,
    tied: bool,
    message: EmailMessage,
    domains: set[str],
    get: verify.Get | None,
    report: InboxReport,
    authserv: Iterable[str] = (),
    own: Iterable[str] = (),
) -> bool:
    """Follow a confirmation link if it's safe. True when that settled the email.

    The email is on file by now, so the next check won't look at it again. The case goes to the
    person first, and comes back only if the visit works: stopped at any point in between, the
    reply is still under Needs you."""
    if not (reading.kind == classifier.VERIFY_LINK and reading.confident):
        return False
    if case.status not in CAN_VERIFY:
        return False
    words, anchors = _own_parts(message)
    opened, confirmed = _links_opened(profile, case)

    def opening(mark: str) -> None:  # on record before anything leaves, so never opened twice
        events.append(
            profile.conn,
            "link_opening",
            case_id=case.id,
            actor=autopilot.ACTOR,
            link_sha256=mark,
        )

    waits = case.status in AWAITING_REPLY
    if waits:
        set_aside(profile.conn, case)
    result = verify.follow(
        reading.urls,
        domains,
        message,
        get,
        proven=tied,
        confident=True,
        authserv=authserv,
        words=words,
        anchors=anchors,
        opened=opened,
        opening=opening,
        own=own,
    )
    if result.done or result.repeat in confirmed:
        if result.done:
            autopilot.record(
                profile,
                case,
                "verify",
                result.why,
                hops=result.hops,
                pressed=result.pressed,
                links=result.opened,
            )
            report.verified.append(case.broker_name)
        else:
            events.append(
                profile.conn,
                "link_repeated",
                case_id=case.id,
                actor=autopilot.ACTOR,
                reason=result.why,
            )
            report.acknowledged.append(case.broker_name)
        if waits:
            put_back(profile.conn, case)
        elif case.status is Status.AWAITING_FORM and result.done:
            mark_sent(profile, case, jurisdiction_of(profile), actor=autopilot.ACTOR)
        return True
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
    if waits:  # the case has moved already: the history says so, as for any reply to read
        events.append(
            profile.conn,
            "status_changed",
            case_id=case.id,
            before=case.status.value,
            after=Status.REPLIED.value,
            reason="reply received",
        )
    return False  # the person gets it, with the reason on the case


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
    trusted: bool = False,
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
        classification=json.dumps(_stored(reading, proven, trusted)) if reading else None,
    )
    return str(path.relative_to(profile.folder))


def _stored(
    reading: Classification, proven: bool = False, trusted: bool = False
) -> dict[str, object]:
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
        "trusted": trusted,  # the sender is vouched for, and the email is tied to the request
        "expects_link": reading.expects_link,
        "marketing_only": reading.marketing_only,
    }
