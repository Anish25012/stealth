"""Reading replies. Read-only on the mailbox, and cautious with what it concludes.

Every reply is read (see `classifier`) and the reading is kept with it. Stealth acts by itself
only when two things are both true: the reading is clear, and the email provably answers our
letter (it's threaded to it, or quotes the case reference). Anyone can put a company's domain in
a From header, so a reply matched only by its sender is never acted on: it waits for a person,
with Stealth's best guess beside it. So does one whose sender the mail provider checked and couldn't
confirm, whatever it quotes (`sender.Origin`). "We've received your request" and out-of-office
replies are filed on the case without asking anyone to read them.

On Autopilot, a "click the link to confirm your request" email may have its link visited, under the
stricter rules in `verify`: the mail provider vouches for the sender, the email is tied to the
request (it answers our letter, or the company's web form was sent lately), the company's own HTTPS
site, one visit, no CAPTCHA. A form case's legal clock starts once that's done.
"""

from __future__ import annotations

import email
import email.utils
import hashlib
import json
import logging
import re
import time
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage, Message
from html import escape, unescape
from pathlib import Path

import sqlcipher3

from stealth import autopilot, followups
from stealth.cases.engine import (
    LINK_WAITS,
    OUTCOMES,
    apply_outcome,
    jurisdiction_of,
    link_confirmed,
    mark_sent,
    save_message,
)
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
from stealth.core.watch import Stopped, Watch
from stealth.db import events
from stealth.db.connection import is_locked, one_step
from stealth.inbox import classifier, parsing, responses, verify
from stealth.inbox import sender as senders
from stealth.inbox.classifier import Classification
from stealth.inbox.responses import Reading
from stealth.inbox.sender import Origin
from stealth.mail import providers
from stealth.mail.base import Mailbox
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker

log = logging.getLogger(__name__)

REF_RE = re.compile(r"STL-[0-9A-F]{8}")
BOUNCE_SENDERS = re.compile(r"^(mailer-daemon|postmaster|mail-daemon)@", re.IGNORECASE)
# A DSN status of 5.x.x is permanent. 4.x.x is "still trying", which is not a dead contact.
PERMANENT_STATUS = re.compile(r"^Status:\s*5\.\d+\.\d+", re.IGNORECASE | re.MULTILINE)
# One that isn't a report for machines says it in the other server's words: "550 5.1.1 ...".
PERMANENT_WORDS = re.compile(r"\b5\d\d[ -]#?5\.\d{1,3}\.\d{1,3}\b|This is a permanent error", re.I)
FINAL_RECIPIENT = re.compile(
    r"^Final-Recipient:[^;\n]{0,100}(?:\n[ \t][^;\n]{0,100})?;\s{0,10}(\S{1,320})",
    re.IGNORECASE | re.MULTILINE,
)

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
    doubtful: list[str] = field(default_factory=list)  # filed: a bounce that isn't surely ours
    unmatched: int = 0
    resolved: list[tuple[str, str]] = field(default_factory=list)  # (company, what it meant)
    acknowledged: list[str] = field(default_factory=list)  # filed: nothing to do
    unreadable: int = 0  # emails nobody could read, and that nothing ties to a company
    unfinished: int = 0  # emails something else went wrong with: the next check tries again
    repeated: list[str] = field(default_factory=list)  # filed: a link Stealth had confirmed
    verified: list[str] = field(default_factory=list)  # confirmation links Autopilot opened


def _body_text(message: EmailMessage) -> str:
    """All readable text, including the machine-readable part of a bounce."""
    parts = parsing.texts(message)
    # Read together with an HTML part, the plain one would be taken for HTML too: "&copy=1" in
    # an address would turn into a symbol, and an address in <angle brackets> into a tag.
    with_html = any(kind == "text/html" for kind, _text in parts)
    return "\n".join(
        escape(text) if with_html and kind.startswith("text/") and kind != "text/html" else text
        for kind, text in parts
    )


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
        ref = REF_RE.search(f"{senders.subject(message)}\n{text}")
        if ref and ref.group() in self.by_ref:
            return self.by_ref[ref.group()], True
        sender_domain = _domain(sender)
        hits = [c for c in self.cases if _domain_matches(sender_domain, self.domains[c.id])]
        return (hits[0] if len(hits) == 1 else None), False

    def match_unread(self, raw: bytes, sender: str) -> Case | None:
        """The case an email nobody can read may be about: by a reference near its start, or by
        the company it says it's from. Only so that the person can look at it."""
        for ref in REF_RE.findall(raw[:100_000].decode("latin-1")):
            if ref in self.by_ref:
                return self.by_ref[ref]
        hits = [c for c in self.cases if _domain_matches(_domain(sender), self.domains[c.id])]
        return hits[0] if len(hits) == 1 else None

    def match_bounce(self, message: Message, text: str) -> tuple[Case | None, bool]:
        """The case a bounce is about, and whether it provably is: it carries our letter's
        Message-ID or reference, in its own headers or in what it returns of the letter. An
        address proves nothing: anyone who knows the company's can write "it didn't arrive"."""
        for message_id in self.letters_named(message, text):
            return self.by_id[self.sent_ids[message_id]], True
        ref = REF_RE.search("\n".join([*map(senders.subject, message.walk()), text]))
        if ref and ref.group() in self.by_ref:
            return self.by_ref[ref.group()], True
        recipient = FINAL_RECIPIENT.search(text)
        named = (recipient.group(1) if recipient else text[:100_000]).lower()
        for case in self.cases:
            if _names(named, case.contact):
                return case, False
        return None, False

    def letters_named(self, message: Message, text: str) -> list[str]:
        """The Message-IDs of our letters that a bounce carries, anywhere in it."""
        ids = [
            value
            for part in message.walk()
            for name in ("In-Reply-To", "References", "Message-ID")
            for value in senders.raw_headers(part, name)
        ]
        found = re.findall(r"<[^<>\s]{3,300}>", "\n".join([*ids, unescape(text)]))
        return [i for i in dict.fromkeys(found) if i in self.sent_ids]


def _names(text: str, address: str | None) -> bool:
    """Whether `text`, in lower case, names this whole address."""
    address = (address or "").lower()
    if not address or address not in text:  # quick, however long the email
        return False
    return re.search(rf"(?<![\w.+-]){re.escape(address)}(?![\w-]|\.\w)", text) is not None


def _is_bounce(message: EmailMessage, sender: str) -> bool:
    return (
        message.get_content_type() == "multipart/report"
        and message.get_param("report-type") == "delivery-status"
    ) or bool(BOUNCE_SENDERS.match(sender))


def _permanent(message: EmailMessage, text: str) -> bool:
    if PERMANENT_STATUS.search(text):
        return True
    return message.get_content_type() != "multipart/report" and bool(PERMANENT_WORDS.search(text))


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
            return report  # not marked as seen, so the next check reads the rest
        try:
            handle(
                profile,
                matcher,
                item.raw,
                report,
                follow_links=follow_links,
                get=get,
                own=own,
                mailbox_id=item.mailbox_id,
            )
        except Stopped:
            raise
        except Exception as exc:  # whatever it is, the rest of the mail is still read
            if is_locked(exc):
                raise
            log.warning("An email couldn't be dealt with: %s", type(exc).__name__)
            report.unfinished += 1
    account = profile.mail_account()
    if follow_links and account and own in (None, account.address):
        authserv = providers.authserv_ids(account)
        _try_again(profile, matcher, report, get, account.address, authserv, watch)
    return report


# The check being stopped, or the profile's own files being out of reach: the email itself may be
# fine, so it isn't given up on.
NOT_THE_EMAILS_FAULT = (Stopped, sqlcipher3.OperationalError, OSError)
KEPT_FINGERPRINTS = 5_000
SLOW_SECONDS = 0.2  # of the computer's own work, on an email that turns out to be nobody's


def _given_up_on(profile: Profile, digest: str, mailbox_id: str) -> bool:
    row = profile.conn.execute(
        "SELECT 1 FROM unreadable_mail WHERE sha256 = ? OR (mailbox_id = ? AND mailbox_id != '')",
        (digest, mailbox_id),
    ).fetchone()
    return row is not None


def _give_up_on(profile: Profile, digest: str, mailbox_id: str) -> None:
    """Remember an email that can't be read, or that took long to read and is about no company
    written to, so no later check tries again. Past the newest
    `KEPT_FINGERPRINTS`, the oldest are forgotten: if one is still in the mailbox, the next check
    tries it once more, gives up as quickly as the first time, and remembers it again."""
    profile.conn.execute(
        "INSERT OR IGNORE INTO unreadable_mail (sha256, mailbox_id, seen_at) VALUES (?, ?, ?)",
        (digest, mailbox_id, clock.now().isoformat()),
    )
    profile.conn.execute(
        "DELETE FROM unreadable_mail WHERE id <= (SELECT max(id) FROM unreadable_mail) - ?",
        (KEPT_FINGERPRINTS,),
    )


def _cant_read(
    profile: Profile,
    matcher: Matcher,
    raw: bytes,
    digest: str,
    own: str,
    mailbox_id: str,
    report: InboxReport,
) -> None:
    """An email nobody could read. If it says it's from a company, or carries a reference, the
    person gets it. Nothing here parses it: only its first lines are looked at, as bytes."""
    sender = parsing.top_sender(raw)
    case = None if sender == own else matcher.match_unread(raw, sender)
    with one_step(profile.conn):
        _give_up_on(profile, digest, mailbox_id)
        message_id = parsing.top_header(raw, "Message-ID")
        if case is None or _seen(profile, digest) or (message_id and _seen(profile, message_id)):
            report.unreadable += case is None and sender != own
            return
        case = get_case(profile.conn, case.id)
        save_message(
            profile,
            case,
            direction="in",
            kind="reply",
            raw=raw,
            rfc_message_id=digest,
            sender=sender,
            subject="",
            classification=json.dumps(
                _stored(classifier.UNREAD, Origin(sender=senders.UNCONFIRMED))
            ),
        )
        events.append(
            profile.conn,
            "reply_received",
            case_id=case.id,
            sender=sender,
            reading=classifier.UNREAD.kind,
            confident=False,
        )
        if case.status in AWAITING_REPLY:
            transition(profile.conn, case, Status.REPLIED, reason="reply received")
    report.replies.append(case.broker_name)


@dataclass(frozen=True)
class Found:
    """One email, read. Nothing has been saved or done about it yet."""

    message: EmailMessage
    message_id: str
    sender: str
    case: Case | None = None
    proven: bool = False  # it provably answers our letter
    reading: Classification = classifier.UNREAD
    known: str = ""  # who sent it: `sender.check`
    addressed: bool = True  # to the person
    words: str = ""  # the company's own, subject included, for a reply with a link to confirm
    below: str = ""  # and what it quotes, or seems to
    anchors: tuple[tuple[str, str], ...] = ()
    bounced: bool = False


def handle(
    profile: Profile,
    matcher: Matcher,
    raw: bytes,
    report: InboxReport,
    *,
    follow_links: bool = False,
    get: verify.Get | None = None,
    own: str | None = None,
    replayed: bool = False,
    mailbox_id: str = "",
) -> None:
    """Read one email and act on it. Each message is handled once, however often it's seen.

    `replayed`: an old email, read again to rebuild a lost profile. Its links may have been
    opened back then, so none of them is ever opened.
    `mailbox_id`: the mail provider's own name for it, if it has one.

    Anyone can send an email, so nothing one does to Python stops the others being read: one
    that can't be read is remembered by its fingerprint and passed by from then on."""
    if own is None:
        account = profile.mail_account()
        own = account.address if account else ""
    own = own.lower()
    digest = hashlib.sha256(raw).hexdigest()
    if _given_up_on(profile, digest, mailbox_id):
        return
    if _seen(profile, parsing.top_header(raw, "Message-ID") or digest):
        return  # known before anything reads it
    unmatched, began = report.unmatched, time.thread_time()
    try:
        _handle(profile, matcher, raw, digest, report, follow_links, get, own, replayed)
    except NOT_THE_EMAILS_FAULT:
        raise
    except Exception as exc:  # RecursionError is one of these as well
        log.warning("An email couldn't be read: %s", type(exc).__name__)
        _cant_read(profile, matcher, raw, digest, own, mailbox_id, report)
        return
    if report.unmatched > unmatched and time.thread_time() - began > SLOW_SECONDS:
        with one_step(profile.conn):
            _give_up_on(profile, digest, mailbox_id)


def _handle(
    profile: Profile,
    matcher: Matcher,
    raw: bytes,
    digest: str,
    report: InboxReport,
    follow_links: bool,
    get: verify.Get | None,
    own: str,
    replayed: bool,
) -> None:
    # Which provider's checks to believe goes with the mailbox the message was read from. An
    # extra mailbox is only ever iCloud or Yahoo, and neither can be relied on for this.
    main = profile.mail_account()
    authserv = providers.authserv_ids(main if main and main.address.lower() == own else None)
    message = parsing.parse(raw)
    message_id = senders.raw_header(message, "Message-ID") or digest
    if _seen(profile, message_id):
        return
    sender = email.utils.parseaddr(senders.raw_header(message, "From"))[1].lower()
    addresses = _own_addresses(profile, own)
    found = Found(message, message_id, sender)
    try:
        found = _read(matcher, found, addresses, authserv)
    except Exception as exc:  # its headers may still say whose it is
        case, proven = matcher.match(message, sender, raw.decode("latin-1"))
        if case is None:
            raise
        log.warning("An email couldn't be read: %s", type(exc).__name__)
        found = replace(found, case=case, proven=proven, known=senders.UNCONFIRMED)
        if senders.checks_failed(message):
            found = replace(found, known=senders.FAILED)

    if found.bounced:
        _bounced(profile, matcher, raw, found, report)
        return
    if sender == own:
        return  # our own BCC copy
    if found.case is None:
        report.unmatched += 1
        return
    case = get_case(profile.conn, found.case.id)  # it may have moved since the matcher looked
    reading = found.reading
    link = (
        follow_links
        and not replayed
        and reading.kind == classifier.VERIFY_LINK
        and reading.confident
        and case.status in CAN_VERIFY
    )
    origin = Origin(found.proven, _tied(profile, case, found.proven), found.known, found.addressed)
    # On file, on the record and with the person or dealt with, in one step: an email on file
    # is never read again, so stopped in between it would be lost.
    with one_step(profile.conn):
        path = _record(profile, case, raw, found, "reply", origin)
        events.append(
            profile.conn,
            "reply_received",
            case_id=case.id,
            sender=sender,
            reading=reading.kind,
            confident=reading.confident,
        )
        if replayed and reading.kind == classifier.VERIFY_LINK:
            events.append(
                profile.conn,
                "link_replayed",
                case_id=case.id,
                links=[verify.fingerprint(url) for url in reading.urls],
            )
        if not link:
            _act_on(profile, case, reading, origin, report, message_id, path, message)
            return
        if case.status in AWAITING_REPLY:
            set_aside(profile.conn, case)
    # The case is the person's from here, and comes back only if the visit works.
    if not _follow(profile, case, found, origin, matcher, get, report, authserv, addresses):
        now = get_case(profile.conn, case.id)
        _act_on(profile, now, reading, origin, report, message_id, path, message)


def _read(
    matcher: Matcher, found: Found, addresses: Iterable[str], authserv: Iterable[str]
) -> Found:
    """What an email is and says. Raises if any part of it can't be made out."""
    message = found.message
    text = _body_text(message)
    if _is_bounce(message, found.sender):
        found = replace(found, bounced=True)
        if not _permanent(message, text):
            return found
        case, proven = matcher.match_bounce(message, text)
        known = senders.check(message, matcher.domains[case.id], authserv) if case else ""
        return replace(found, case=case, proven=proven, known=known)
    case, proven = matcher.match(message, found.sender, text)
    if case is None:
        return found
    links = _html_links(message)
    reading = classifier.classify(senders.subject(message), text, message, links)
    words, below = "", ""
    anchors: list[tuple[str, str]] = []
    if reading.kind == classifier.VERIFY_LINK:
        words, below, anchors = _own_parts(message)
    return replace(
        found,
        case=case,
        proven=proven,
        reading=reading,
        known=senders.check(message, matcher.domains[case.id], authserv),
        addressed=senders.sent_to(message, addresses),
        words=words,
        below=below,
        anchors=tuple(anchors),
    )


def _bounced(
    profile: Profile, matcher: Matcher, raw: bytes, found: Found, report: InboxReport
) -> None:
    if found.case is None:
        return
    case = get_case(profile.conn, found.case.id)
    text = _body_text(found.message)
    letters = matcher.letters_named(found.message, text) if found.proven else []
    written_to = {_letter_to(profile, message_id) for message_id in letters} - {""}
    contact = (case.contact or "").lower()
    if written_to and contact not in written_to:
        # A late one, about an address the company isn't written to at any more.
        _record(profile, case, raw, found, "bounce")
        return
    if not found.proven or (not written_to and not _names(text.lower(), contact)):
        # It may be real, or anyone's: on file for the person to see, and nothing else changes.
        if case.last_request_on is not None:
            with one_step(profile.conn):
                _record(profile, case, raw, found, "unmatched_bounce", Origin(sender=found.known))
                old = _drop_old_doubtful(profile, case)
            for path in old:
                with suppress(OSError):  # still in use: a stray file, and nothing points to it
                    path.unlink(missing_ok=True)
            report.doubtful.append(case.broker_name)
        return
    with one_step(profile.conn):
        _record(profile, case, raw, found, "bounce")
        _flag_contact(profile, case)
        if case.status in CAN_BOUNCE:
            transition(profile.conn, case, Status.BOUNCED, reason="email bounced")
    report.bounces.append(case.broker_name)


def _letter_to(profile: Profile, message_id: str) -> str:
    """The address one of our letters went to, from the copy on file, or nothing."""
    row = profile.conn.execute(
        "SELECT path FROM message WHERE direction = 'out' AND rfc_message_id = ?", (message_id,)
    ).fetchone()
    try:
        letter = parsing.parse((profile.folder / row["path"]).read_bytes())
        return email.utils.parseaddr(senders.raw_header(letter, "To"))[1].lower()
    except Exception as exc:
        log.warning("A letter on file couldn't be read: %s", type(exc).__name__)
        return ""


KEPT_DOUBTFUL = 5  # for each company


def _drop_old_doubtful(profile: Profile, case: Case) -> list[Path]:
    """Anyone can send an email that says a letter didn't arrive, so only the newest few that
    can't be matched are kept. The older ones' files are the caller's to delete."""
    rows = profile.conn.execute(
        "SELECT id, path, sha256 FROM message WHERE case_id = ? AND kind = 'unmatched_bounce' "
        "ORDER BY id DESC LIMIT -1 OFFSET ?",
        (case.id, KEPT_DOUBTFUL),
    ).fetchall()
    for row in rows:
        _give_up_on(profile, row["sha256"], "")  # still in the mailbox, and not filed again
        profile.conn.execute("DELETE FROM message WHERE id = ?", (row["id"],))
    return [profile.folder / row["path"] for row in rows]


def _tied(profile: Profile, case: Case, proven: bool) -> bool:
    """The email is about the request. While a company's web form is still to be filled in there
    is no letter to answer, and quoting a reference doesn't mean the form went."""
    if case.status is Status.AWAITING_FORM:
        return _form_sent_lately(profile, case)
    return proven or _form_sent_lately(profile, case)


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


def _html_links(message: EmailMessage) -> list[str]:
    """The links behind the words of an HTML email that comes with no plain text, or with plain
    text that has no address in it. Where there is one, that is the one to go by."""
    links: list[str] = []
    for kind, text in parsing.texts(message):
        if not kind.startswith("text/"):
            continue
        if kind == "text/html":
            shown = classifier.links_in(classifier.own_words(text))
            links += [*shown, *(url for url, _words in verify.anchors(text, quoted=False))]
        elif classifier.links_in(classifier.own_words(text)):
            return []
    return [url for url in dict.fromkeys(links) if url.lower().startswith(("http://", "https://"))]


def _letters(profile: Profile, case: Case) -> str:
    """The words of every letter sent to a company, to know them when they're quoted back."""
    texts = []
    for row in profile.conn.execute(
        "SELECT path FROM message WHERE case_id = ? AND direction = 'out'", (case.id,)
    ):
        with suppress(OSError):
            letter = email.message_from_bytes((profile.folder / row["path"]).read_bytes())
            texts.append(letter.get("Subject", ""))
            for part in letter.walk():
                payload = part.get_payload(decode=True)
                if part.get_content_type() == "text/plain" and isinstance(payload, bytes):
                    texts.append(payload.decode(errors="replace"))
    return "\n".join(map(str, texts))


def _own_parts(message: EmailMessage) -> tuple[str, str, list[tuple[str, str]]]:
    """The company's own words, subject included, from every readable part of the email; what it
    quotes, or seems to; and the links in it, each with the text it shows."""
    words, below, anchors = [senders.subject(message)], [], []
    for kind, text in parsing.texts(message):
        if kind.startswith("text/"):
            own, quoted = classifier.split_quote(text)
            words.append(own)
            below.append(quoted)
            if kind == "text/html":
                anchors += verify.anchors(text)
    return "\n\n".join(words), "\n\n".join(below), anchors


def _request_began(profile: Profile, case: Case) -> tuple[int, str]:
    """The event that began the current request, and when: the letter going, or the web form
    becoming the thing to do (it is sent, and confirmed, after that)."""
    began = (0, "")
    for event in events.for_case(profile.conn, case.id):
        before, after = event["payload"].get("before"), event["payload"].get("after")
        if event["type"] == "status_changed" and (
            after == Status.AWAITING_FORM.value
            or (after == Status.SENT.value and before in (Status.DRAFT.value, Status.QUEUED.value))
        ):
            began = (event["id"], event["at"])
    return began


@dataclass
class Links:
    """The fingerprint of every link dealt with since the current request began, for any
    company: two of one group can send the same one."""

    opened: set[str] = field(default_factory=set)
    confirmed: set[str] = field(default_factory=set)  # and the page said it was confirmed
    replayed: set[str] = field(default_factory=set)  # in an email read again for a rebuild


def _links(profile: Profile, case: Case) -> Links:
    links = Links()
    for row in profile.conn.execute(
        "SELECT type, payload FROM event WHERE id > ? AND type IN (?, ?, ?)",
        (_request_began(profile, case)[0], "link_opening", "link_replayed", autopilot.EVENT),
    ):
        payload = json.loads(row["payload"])
        if row["type"] == "link_opening":
            links.opened.add(str(payload.get("link_sha256")))
        elif row["type"] == "link_replayed":
            links.replayed.update(payload.get("links", ()))
        else:
            links.confirmed.update(payload.get("links", ()))
    return links


def _follow(
    profile: Profile,
    case: Case,
    found: Found,
    origin: Origin,
    matcher: Matcher,
    get: verify.Get | None,
    report: InboxReport,
    authserv: Iterable[str],
    own: Iterable[str],
) -> bool:
    """Follow a confirmation link if it's safe. True when that settled the email.

    `case` is the case as it was before it was set aside for the person."""
    conn = profile.conn
    links = _links(profile, case)

    def opening(mark: str) -> None:  # on record before anything leaves, so never opened twice
        events.append(
            conn, "link_opening", case_id=case.id, actor=autopilot.ACTOR, link_sha256=mark
        )

    result = verify.follow(
        found.reading.urls,
        matcher.domains[case.id],
        found.message,
        get,
        proven=origin.tied,
        by_form=not origin.proven,
        confident=True,
        authserv=authserv,
        words=found.words,
        below=found.below,
        letters=_letters(profile, case) if found.below else "",
        anchors=found.anchors,
        opened=links.opened | links.replayed,
        opening=opening,
        own=own,
    )
    with one_step(conn):
        # The person may have dealt with the case during the visit. Then their answer stands.
        now = get_case(conn, case.id)
        untouched = now.status is (Status.REPLIED if case.status in AWAITING_REPLY else case.status)
        if result.done or result.repeat in links.confirmed:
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
                    conn,
                    "link_repeated",
                    case_id=case.id,
                    actor=autopilot.ACTOR,
                    reason=result.why,
                )
                report.repeated.append(case.broker_name)
            if not untouched:
                return True
            if case.status in AWAITING_REPLY:
                put_back(conn, case)
            elif case.status is Status.AWAITING_FORM and result.done:
                mark_sent(profile, case, jurisdiction_of(profile), actor=autopilot.ACTOR)
            elif case.status is Status.REPLIED and _only_links_wait(profile, case):
                link_confirmed(profile, case, actor=autopilot.ACTOR)
            return True
        why = result.why
        if result.repeat in links.replayed:
            why = "the link was in an email from before Stealth was rebuilt, so it wasn't opened"
        events.append(
            conn,
            "verify_skipped",
            case_id=case.id,
            actor=autopilot.ACTOR,
            reason=why,
            hops=result.hops,
            pressed=result.pressed,
            held=result.held,
        )
        if untouched and case.status in AWAITING_REPLY:
            # The case has moved already: the history says so, as for any reply to read.
            events.append(
                conn,
                "status_changed",
                case_id=case.id,
                before=case.status.value,
                after=Status.REPLIED.value,
                reason="reply received",
            )
    return not untouched  # the person gets it, with the reason on the case


def _replies_since(profile: Profile, case: Case) -> list[tuple[int, str, str, Reading]]:
    """Each reply to the current request, oldest first: its row, file, checksum and reading."""
    rows = profile.conn.execute(
        "SELECT id, path, sha256, classification, rfc_message_id FROM message WHERE case_id = ? "
        "AND direction = 'in' AND kind = 'reply' AND occurred_at >= ? ORDER BY id",
        (case.id, _request_began(profile, case)[1]),
    ).fetchall()
    return [
        (row["id"], row["path"], row["sha256"], responses.reading_of(row))
        for row in rows
        if row["classification"]
    ]


def _files_itself(reading: Reading) -> bool:
    return reading.confident and reading.kind in (classifier.ACKNOWLEDGED, classifier.AUTO_REPLY)


def _only_links_wait(profile: Profile, case: Case) -> bool:
    """All the person has to read is a "click to confirm" email or two, now confirmed. The
    newest is the one that did it."""
    move = next(
        (
            e
            for e in reversed(events.for_case(profile.conn, case.id))
            if e["type"] == "status_changed"
        ),
        None,
    )
    if move is None or move["payload"].get("reason") not in ("reply received", LINK_WAITS):
        return False  # somebody else's move: not Stealth's to undo
    readings = [reading for *_rest, reading in _replies_since(profile, case)]
    return all(
        _files_itself(r) or (r.kind == classifier.VERIFY_LINK and r.confident) for r in readings
    )


def _try_again(
    profile: Profile,
    matcher: Matcher,
    report: InboxReport,
    get: verify.Get | None,
    own: str,
    authserv: Iterable[str],
    watch: Watch,
) -> None:
    """A confirmation email that came before Stealth knew the form had been sent was left for
    the person. Now that it knows, the link gets its one try, from the copy on file and under
    the same rules as any other."""
    earliest = clock.now() - timedelta(days=FORM_DAYS)
    for listed in all_cases(profile.conn):
        if listed.method != "form" or listed.status is not Status.REPLIED:
            continue
        since = _last_event(profile, listed, "verify_skipped", autopilot.EVENT, "link_repeated")
        if _form_recorded(profile, listed) <= since:
            continue
        waiting = [r for r in _replies_since(profile, listed) if not _files_itself(r[3])]
        if not waiting:
            continue
        row_id, path, sha256, reading = waiting[-1]
        when = profile.conn.execute("SELECT occurred_at FROM message WHERE id = ?", (row_id,))
        if (
            reading.kind != classifier.VERIFY_LINK
            or not reading.confident
            # As it was judged when it arrived, in the mailbox it was read from.
            or reading.origin.sender != senders.CONFIRMED
            or datetime.fromisoformat(when.fetchone()["occurred_at"]) < earliest
        ):
            continue
        if not watch.step():
            return
        addresses = _own_addresses(profile, own)
        try:
            raw = (profile.folder / path).read_bytes()
            if hashlib.sha256(raw).hexdigest() != sha256:
                continue
            message = parsing.parse(raw)
            sender = email.utils.parseaddr(senders.raw_header(message, "From"))[1].lower()
            found = Found(message, reading.rfc_message_id or "", sender)
            found = _read(matcher, found, addresses, authserv)
        except Exception as exc:
            log.warning("A stored email couldn't be read: %s", type(exc).__name__)
            continue
        if found.reading.kind != classifier.VERIFY_LINK or not found.reading.confident:
            continue
        case = get_case(profile.conn, listed.id)
        if case.status is not Status.REPLIED or case.id not in matcher.domains:
            continue
        origin = Origin(found.proven, _tied(profile, case, found.proven), found.known)
        try:
            _follow(profile, case, found, origin, matcher, get, report, authserv, addresses)
        except NOT_THE_EMAILS_FAULT:
            raise
        except Exception as exc:  # it stays with the person, and the other companies' go on
            log.warning("A stored email's link couldn't be dealt with: %s", type(exc).__name__)


def _last_event(profile: Profile, case: Case, *kinds: str) -> int:
    return max(
        (e["id"] for e in events.for_case(profile.conn, case.id) if e["type"] in kinds), default=0
    )


def _form_recorded(profile: Profile, case: Case) -> int:
    """The event that recorded this company's web form as sent, or 0."""
    return max(
        (
            e["id"]
            for e in events.for_case(profile.conn, case.id)
            if e["type"] == "status_changed"
            and e["payload"].get("before") == Status.AWAITING_FORM.value
            and e["payload"].get("after") == Status.SENT.value
        ),
        default=0,
    )


def _act_on(
    profile: Profile,
    case: Case,
    reading: Classification,
    origin: Origin,
    report: InboxReport,
    message_id: str,
    path: str,
    message: EmailMessage,
) -> None:
    """Record what a reply means, file it, or put it in front of the person. Nothing follows by
    itself from an email that may not be the company's (`Origin.counts`)."""
    if origin.counts and followups.file_repeat(profile, case, reading):
        report.acknowledged.append(case.broker_name)
        return
    forged = origin.sender == senders.FAILED
    if reading.needs_nothing and case.status in AWAITING_REPLY and not forged:
        report.acknowledged.append(case.broker_name)  # filed on the case; the clock keeps running
        return
    if (
        origin.counts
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
        stamp = email.utils.parsedate_to_datetime(senders.raw_header(message, "Date"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)  # as a rebuild reads it
        day = clock.to_local_date(stamp, tz)  # "31 Dec 9999 -2300" is past the last day there is
    except Exception:  # no date, or none anybody can make out
        return today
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
    found: Found,
    kind: str,
    origin: Origin | None = None,
) -> str:
    path = save_message(
        profile,
        case,
        direction="in",
        kind=kind,
        raw=raw,
        rfc_message_id=found.message_id,
        sender=found.sender,
        subject=senders.subject(found.message),
        classification=json.dumps(_stored(found.reading, origin)) if origin else None,
    )
    return str(path.relative_to(profile.folder))


def _stored(reading: Classification, origin: Origin) -> dict[str, object]:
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
        "expects_link": reading.expects_link,
        "marketing_only": reading.marketing_only,
        "cut": reading.cut,
        "unreadable": reading.unreadable,
        **origin.stored(),
    }
