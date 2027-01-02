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
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage, Message
from html import escape, unescape
from pathlib import Path
from typing import Any

import sqlcipher3

from stealth import autopilot, followups, unsure
from stealth.cases import deliveries, waiting
from stealth.cases.engine import (
    OUTCOMES,
    apply_outcome,
    arrived_after_all,
    jurisdiction_of,
    link_dealt_with,
    mark_sent,
    save_message,
)
from stealth.cases.state import (
    TRANSITIONS,
    Case,
    MovedOnError,
    Status,
    all_cases,
    find_case,
    get_case,
    put_back,
    set_aside,
    transition,
)
from stealth.core import clock
from stealth.core.errors import ProfileError, StealthError
from stealth.core.watch import Stopped, Watch
from stealth.db import events
from stealth.db.connection import is_locked, one_step
from stealth.inbox import classifier, parsing, stuck, verify
from stealth.inbox import sender as senders
from stealth.inbox.classifier import Classification
from stealth.inbox.sender import Origin
from stealth.mail import providers
from stealth.mail.base import Arrivals, IncomingMail, Mailbox, usable_id
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker

log = logging.getLogger(__name__)

REF_RE = re.compile(r"STL-[0-9A-F]{8}")
# With or without a tag ("postmaster+bounces@"), and with no domain at all, as some write it.
BOUNCE_SENDERS = re.compile(
    r"^(mailer-?daemon|postmaster|mail-daemon)(\+[^@]*)?(@|$)", re.IGNORECASE
)
# A DSN status of 5.x.x is permanent. 4.x.x is "still trying", which is not a dead contact.
# "Action: failed" is final whatever the status: Gmail gives up after days of 4.x.x.
PERMANENT_STATUS = re.compile(
    r"^(?:Status:\s*5\.\d+\.\d+|Action:[ \t]*failed\b)", re.IGNORECASE | re.MULTILINE
)
# One that isn't a report for machines says it in the other server's words: "550 5.1.1 ...".
PERMANENT_WORDS = re.compile(r"\b5\d\d[ -]#?5\.\d{1,3}\.\d{1,3}\b|This is a permanent error", re.I)
# What a mail system says of an email it hasn't delivered, or not yet, in plain words. From an
# address that only sends such notices it is one; from any other, it answers nothing.
NOT_DELIVERED = re.compile(
    r"\b4\d\d[ -]#?4\.\d{1,3}\.\d{1,3}\b"
    r"|\b(?:not|n[\'\u2019]t|never|cannot)(?: yet)?(?: be| been)? delivered\b"
    r"|\bun(?:deliver(?:ed|able)|able to deliver)\b|\bnon-?delivery\b"
    r"|\bdelivery (?:to \S{1,320} )?(?:has |have |is |was |been )*(?:fail|delay|incomplete|status)"
    r"|\b(?:message|e-?mail|mail) (?:has been |is |was )?(?:delayed|returned|bounced)\b"
    r"|\b(?:will|still) (?:be |being )?(?:retr(?:y|ie)|tr(?:y|ied|ying) again)"
    r"|\b(?:keep|continue) (?:to )?(?:re)?try(?:ing)?\b(?! to (?!(?:re)?(?:deliver|send)))"
    r"|\breturned to sender\b|\b(?:user|recipient|address|mailbox) (?:unknown|not found)\b",
    re.IGNORECASE,
)
# In a report for machines, each address it is about, and what became of the email there.
RECIPIENTS = re.compile(
    r"^(Final-Recipient|Original-Recipient|Action):[ \t]{0,10}(?:\n[ \t]{1,10})?"
    r"(?:[\w-]{1,30}[ \t]{0,10};[ \t]{0,10}(?:\n[ \t]{1,10})?)?<?([^\s<>;]{1,320})",
    re.IGNORECASE | re.MULTILINE,
)
FINAL_RECIPIENT = re.compile(
    r"^Final-Recipient:[^;\n]{0,100}(?:\n[ \t][^;\n]{0,100})?;\s{0,10}(\S{1,320})",
    re.IGNORECASE | re.MULTILINE,
)

AWAITING_REPLY = {Status.SENT, Status.EXTENDED, Status.ID_REQUESTED, Status.COMPLAINT_SENT}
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
# A reply kind, and the outcome it records. "Can only find people by a device ID" has its own: they
# can't tie anything to the name and email the letter gave (Article 11), which is no refusal, and
# nobody has said that they hold nothing.
OUTCOME_OF = {classifier.CANT_IDENTIFY: "cant_find"}


def outcome_of(kind: str) -> str:
    return OUTCOME_OF.get(kind, kind)


SPAM_UNREAD = "Stealth couldn't look in your spam folder. It will try again."
SET_ASIDE = "Stealth couldn't read an email. Needs you says which, so that you can look at it."
MORE_MAIL = "There was more email than Stealth could read in one go: the rest next time."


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
    set_aside: int = 0  # ...and the ones it has now given up on (`stuck`): the person is told
    left: int = 0  # emails there was no time for in this check: the next one carries on
    spam_unread: int = 0  # mailboxes whose spam folder couldn't be looked in
    repeated: list[str] = field(default_factory=list)  # filed: a link Stealth had confirmed
    verified: list[str] = field(default_factory=list)  # confirmation links Autopilot opened

    @property
    def all_read(self) -> bool:
        """Whether every email Stealth knows of has been read. Until it has, no company can be
        said not to have replied."""
        return not self.left and not self.unfinished and not self.spam_unread

    def add(self, other: InboxReport) -> None:
        """What another of the person's mailboxes held."""
        for each in fields(self):
            setattr(self, each.name, getattr(self, each.name) + getattr(other, each.name))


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
        self.profile = profile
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
        # A fingerprint of all that an email no letter of ours is named in can be matched
        # against. (One that does name a letter came after it, so it was matched when it came.
        # A letter that may have gone is looked for by itself: `unsure.shown_to_have_gone`.)
        known_by = [sorted(self.by_ref), sorted((i, sorted(d)) for i, d in self.domains.items())]
        self.known_by = hashlib.sha256(json.dumps(known_by).encode()).hexdigest()
        self._forms: dict[tuple[object, ...], bool] = {}
        self._began: dict[tuple[object, ...], str] = {}

    def request_began(self, profile: Profile, case: Case) -> str:
        """When the letter, or the web form, that the company is to answer now went. Read from
        the case's history once, as below."""
        stands = (case.id, case.status, case.round, case.last_request_on)
        if stands not in self._began:
            self._began[stands] = _letter_went(profile, case)
        return self._began[stands]

    def form_sent_lately(self, profile: Profile, case: Case) -> bool:
        """`_form_sent_lately`, read from the case's history once for as long as it stands where
        it is: a thousand emails from one company mustn't mean reading it a thousand times."""
        stands = (case.id, case.status, case.round, case.last_request_on)
        if stands not in self._forms:
            self._forms[stands] = _form_sent_lately(profile, case)
        return self._forms[stands]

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
        Message-ID, in its own headers or in what it returns of the letter. So does our reference
        while only one letter has gone to that address; with last round's letter carrying it too,
        nothing says which of them bounced (`_first_to_its_address`). An address proves nothing:
        anyone who knows the company's can write "it didn't arrive"."""
        for message_id in self.letters_named(message, text):
            return self.by_id[self.sent_ids[message_id]], True
        ref = REF_RE.search("\n".join([*map(senders.subject, message.walk()), text]))
        if ref and ref.group() in self.by_ref:
            case = self.by_ref[ref.group()]
            return case, _first_to_its_address(self.profile, _letters_to(self.profile, case))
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


def _is_bounce(message: EmailMessage, sender: str, text: str) -> bool:
    """A report that an email wasn't delivered, or not yet. The address that sends those is some
    companies' own too: when it writes about anything else, that is an email like any other."""
    if (
        message.get_content_type() == "multipart/report"
        and message.get_param("report-type") == "delivery-status"
    ):
        return True
    return bool(BOUNCE_SENDERS.match(sender)) and (
        _permanent(message, text) or _not_delivered(message, text)
    )


def _not_delivered(message: EmailMessage, text: str) -> bool:
    return bool(NOT_DELIVERED.search(f"{senders.subject(message)}\n{text}"))


def _permanent(message: EmailMessage, text: str) -> bool:
    if PERMANENT_STATUS.search(text):
        return True
    return message.get_content_type() != "multipart/report" and bool(PERMANENT_WORDS.search(text))


def _on_file(profile: Profile, digest: str) -> bool:
    """This very email, byte for byte, has been dealt with. Never judged by its Message-ID: its
    sender chose that, so somebody else's email could carry the ID of one still to come."""
    row = profile.conn.execute(
        "SELECT 1 FROM message WHERE direction = 'in' AND sha256 = ?", (digest,)
    ).fetchone()
    return row is not None


def _our_letter(profile: Profile, message_id: str, sender: str) -> bool:
    """A copy of a letter of ours, whichever of the person's mailboxes it turns up in."""
    row = profile.conn.execute(
        "SELECT 1 FROM message WHERE direction = 'out' AND rfc_message_id = ? "
        "AND lower(sender) = ?",
        (message_id, sender),
    ).fetchone()
    return row is not None


def _another_copy(profile: Profile, found: Found) -> bool:
    """The same email again, from another of the person's mailboxes say: same Message-ID, sender,
    date, subject and words, to the same people and in answer to the same letters. (One passed on
    by somebody else may come first, and doesn't count: the real one must still be read.) Not if
    this copy proves who sent it, and the one on file doesn't."""
    ids = {found.message_id}
    with suppress(Exception):  # as versions before 0.5.1 kept it: not the same for an odd one
        ids.add(str(found.message.get("Message-ID")))
    assert found.case is not None
    rows = profile.conn.execute(
        f"SELECT path, classification FROM message WHERE direction = 'in' AND (rfc_message_id "  # noqa: S608 - only question marks
        f"IN ({', '.join('?' * len(ids))}) OR (rfc_message_id IS NULL AND case_id = ? "
        "AND sender = ? AND subject = ?)) ORDER BY id DESC LIMIT ?",
        (*ids, found.case.id, found.sender, senders.subject(found.message), COPIES_LOOKED_AT),
    ).fetchall()
    return any(_is_copy(profile, row, found) for row in rows)


COPIES_LOOKED_AT = 10  # with no ID kept, as theirs wasn't one: the newest few like it


def _is_copy(profile: Profile, row: sqlcipher3.Row, found: Found) -> bool:
    try:
        filed = parsing.parse((profile.folder / row["path"]).read_bytes())
        same = _says(filed) == _says(found.message)
    except Exception as exc:
        log.warning("An email on file couldn't be read: %s", type(exc).__name__)
        return False
    vouched = json.loads(row["classification"] or "{}").get("sender", senders.CONFIRMED)
    return same and (vouched == senders.CONFIRMED or found.known != senders.CONFIRMED)


def _says(message: EmailMessage) -> tuple[str, ...]:
    headers = [senders.raw_header(message, name) for name in ("From", "Date", "Subject")]
    for name in ("To", "In-Reply-To", "References"):
        headers.append(" ".join(" ".join(senders.raw_headers(message, name)).split()))
    return (*headers, " ".join(_body_text(message).split()))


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
    account = profile.mail_account()
    box = (own or (account.address if account else "")).lower()
    failed: list[stuck.Failed] = []
    read, tried_before = 0, stuck.names(profile.conn)
    arrived = mailbox.fetch_since(_earliest_date(profile, today))
    try:
        for item, name in _to_read(profile, arrived, box, report, matcher.known_by, failed):
            if not watch.step():
                break  # not marked as seen, so the next check reads the rest
            for again in (True, False):
                try:
                    handle(
                        profile,
                        matcher,
                        item.raw,
                        report,
                        follow_links=follow_links,
                        get=get,
                        own=own,
                        mailbox_id=name,
                    )
                except Stopped:
                    raise
                except Exception as exc:  # whatever it is, the rest of the mail is still read
                    if is_locked(exc):
                        raise
                    if again and isinstance(exc, MovedOnError):
                        continue  # its case was dealt with that very moment: as it is now
                    log.warning("An email couldn't be dealt with: %s", type(exc).__name__)
                    failed.append(_failed(matcher, item.raw, name, box))
                else:
                    read += 1
                    if tried_before:
                        stuck.dealt_with(profile.conn, name, item.raw)
                break
    finally:
        if isinstance(arrived, Arrivals):
            arrived.close()
    report.unfinished, report.set_aside = stuck.count(profile, box, failed, read)
    return report


def _failed(matcher: Matcher, raw: bytes, name: str, box: str) -> stuck.Failed:
    sender = parsing.top_sender(raw)
    case = None if sender == box else matcher.match_unread(raw, sender)
    return stuck.failed(name, raw, case.id if case else None)


LONGEST = 600.0  # seconds on one mailbox in one check
AGAIN_AT_MOST = 20  # emails set aside that one check tries once more
AGAIN_MISSES = 3  # of those, how many may fail before it stops trying at this check


def _to_read(
    profile: Profile,
    arrived: Sequence[IncomingMail],
    box: str,
    report: InboxReport,
    known_by: str,
    failed: list[stuck.Failed],
) -> Iterator[tuple[IncomingMail, str]]:
    """The emails no check has read yet, oldest first, each with the mailbox's name for it.

    Anybody can send a thousand emails, so there is a limit to what one check downloads and how
    long it takes. Whatever is left is counted (`InboxReport.left`), and the next check carries
    on from there: a real reply is read in its turn, however much came after it.

    After those come the ones that were about no company, if what they could be matched against
    (`Matcher.known_by`) has changed: the ones looked at longest ago first, so that each has its
    turn. One of them may be a company's reply, so they count as left until then.

    Last come a few of those set aside (`stuck`), which count for nothing either way."""
    if not isinstance(arrived, Arrivals):
        for item in arrived:
            yield item, item.mailbox_id
        return
    report.spam_unread += arrived.spam_unread
    names = {f"{box}|{name}": name for name in arrived.ids}
    known = {
        row["mailbox_id"]: row["matched_against"] in (None, known_by)
        for row in profile.conn.execute(
            "SELECT mailbox_id, matched_against FROM unreadable_mail "
            "WHERE substr(mailbox_id, 1, ?) = ? ORDER BY seen_at, id",
            (len(box) + 1, f"{box}|"),
        )
    }
    with one_step(profile.conn):  # no longer in the mailbox: nothing to remember
        profile.conn.executemany(
            "DELETE FROM unreadable_mail WHERE mailbox_id = ?",
            [(n,) for n in known if n not in names],
        )
    if not arrived.spam_unread:  # else some may only be out of sight
        stuck.gone(profile.conn, box, set(names))
    aside = stuck.passed_by(profile.conn)
    new = [name for name in names if name not in known and name not in aside]
    new += [name for name, done in known.items() if not done and name in names]
    began = time.monotonic()
    for number, name in enumerate(new):
        report.left = len(new) - number
        if number >= arrived.at_most or time.monotonic() - began > LONGEST:
            return
        try:
            mail = arrived.fetch(names[name])
        except StealthError:
            raise  # the mailbox can't be read, and says why
        except Exception as exc:  # something odd about this one
            log.warning("An email couldn't be fetched: %s", type(exc).__name__)
            failed.append(stuck.Failed(name))
            continue
        if mail is not None:
            yield mail, name if mail.mailbox_id else ""
    report.left = 0
    # Set aside, and still in the mailbox: tried once more at every check, in case whatever was
    # wrong has passed (a mailbox that said "later" for three days). They don't count as unread,
    # and failing again counts for nothing. A few at a time, starting with different ones each
    # day, and no further once the mailbox itself says no or a few have failed: a mailbox in
    # trouble isn't asked twenty times over.
    again = [n for n in names if n in aside and n not in known]
    start = clock.now().toordinal() * AGAIN_MISSES % len(again) if again else 0
    misses = 0
    for name in (again[start:] + again[:start])[:AGAIN_AT_MOST]:
        if time.monotonic() - began > LONGEST or misses >= AGAIN_MISSES:
            return
        try:
            mail = arrived.fetch(names[name])
        except Stopped:
            raise
        except StealthError:
            return  # sign-in refused, no connection: the next check says so if it lasts
        except Exception as exc:
            if is_locked(exc):
                raise
            log.warning("An email set aside still can't be fetched: %s", type(exc).__name__)
            misses += 1
            continue
        if mail is not None:
            yield mail, name if mail.mailbox_id else ""


# The check being stopped, or the profile's own files being out of reach: the email itself may be
# fine, so it isn't given up on.
NOT_THE_EMAILS_FAULT = (Stopped, sqlcipher3.OperationalError, OSError)
KEPT_FINGERPRINTS = 5_000  # of emails the mailbox has no lasting name for


def _remember(profile: Profile, digest: str, mailbox_id: str, against: str | None = None) -> None:
    """This email has been read, or can't be: no later check opens it again, nor downloads it if
    the mailbox has a lasting name for it. Those are kept for as long as it is in the mailbox
    (`_to_read`). Of the others only the newest `KEPT_FINGERPRINTS` are: one forgotten that is
    still there is read once more, comes to the same, and is remembered again.

    `against`: it was about no company, going by this (`Matcher.known_by`). Once that changes it
    is read again."""
    profile.conn.execute(
        "INSERT INTO unreadable_mail (sha256, mailbox_id, seen_at, matched_against) "
        "VALUES (?, ?, ?, ?) ON CONFLICT (sha256) DO UPDATE SET "
        "mailbox_id = coalesce(nullif(excluded.mailbox_id, ''), mailbox_id), "
        "seen_at = excluded.seen_at, matched_against = excluded.matched_against",
        (digest, mailbox_id, clock.now().isoformat(), against),
    )
    if not mailbox_id:
        profile.conn.execute(
            "DELETE FROM unreadable_mail WHERE mailbox_id = '' "
            "AND id <= (SELECT max(id) FROM unreadable_mail) - ?",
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
        _remember(profile, digest, mailbox_id)
        if case is None or _on_file(profile, digest):
            report.unreadable += case is None and sender != own
            return
        case = get_case(profile.conn, case.id)
        save_message(
            profile,
            case,
            direction="in",
            kind="reply",
            raw=raw,
            rfc_message_id=None,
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
    undelivered: bool = False  # it says an email wasn't delivered, whoever sent it
    earlier: bool = False  # it was sent before the letter the company is to answer now
    latest: bool = True  # it answers the newest letter: `_answers_the_latest`
    named: bool = False  # it carries that letter's own Message-ID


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

    Anyone can send an email, so nothing one does to Python stops the others being read. One
    that can't be read, or that nothing was filed from, is remembered by its fingerprint and
    passed by from then on, whatever shape it has: some take seconds to read. One that was about
    no company is read again if that may have changed (`Matcher.known_by`)."""
    if own is None:
        account = profile.mail_account()
        own = account.address if account else ""
    own = own.lower()
    digest = hashlib.sha256(raw).hexdigest()
    on_file = _on_file(profile, digest)
    before = profile.conn.execute(
        "SELECT matched_against FROM unreadable_mail WHERE sha256 = ?", (digest,)
    ).fetchone()
    if on_file or (before and before["matched_against"] in (None, matcher.known_by)):
        if mailbox_id:
            against = None if on_file else before["matched_against"]
            _remember(profile, digest, mailbox_id, against)
        return  # known before anything reads it
    try:
        about_one = _handle(profile, matcher, raw, digest, report, follow_links, get, own, replayed)
    except NOT_THE_EMAILS_FAULT:
        raise
    except Exception as exc:  # RecursionError is one of these as well
        log.warning("An email couldn't be read: %s", type(exc).__name__)
        _cant_read(profile, matcher, raw, digest, own, mailbox_id, report)
        return
    if mailbox_id or not _on_file(profile, digest):
        _remember(profile, digest, mailbox_id, None if about_one else matcher.known_by)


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
) -> bool:
    """False if the email is about no company, as far as anybody can say now. (A report that an
    email wasn't delivered never counts: no letter that went after it can be what it's about.)"""
    # Which provider's checks to believe goes with the mailbox the message was read from. An
    # extra mailbox is only ever iCloud or Yahoo, and neither can be relied on for this.
    main = profile.mail_account()
    authserv = providers.authserv_ids(main if main and main.address.lower() == own else None)
    message = parsing.parse(raw)
    message_id = senders.raw_header(message, "Message-ID") or digest
    sender = email.utils.parseaddr(senders.raw_header(message, "From"))[1].lower()
    if _our_letter(profile, message_id, sender):
        return True
    unsure.shown_to_have_gone(profile, matcher, raw, sender, message, authserv)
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
        if senders.checks_failed(message, matcher.domains[case.id], authserv):
            found = replace(found, known=senders.FAILED)

    if found.case is not None and _another_copy(profile, found):
        return True
    if found.bounced:
        _bounced(profile, matcher, raw, found, report)
        return True
    if sender == own:
        return True  # our own BCC copy
    if found.case is None:
        report.unmatched += 1
        return False
    case = get_case(profile.conn, found.case.id)  # it may have moved since the matcher looked
    found = replace(
        found, earlier=_sent_before(matcher.request_began(profile, case), case, message)
    )
    latest, named = answers_the_latest(profile, matcher, case, found.message)
    found = replace(found, latest=latest, named=named)
    tied = _tied(profile, matcher, case, found.proven)
    origin = Origin(found.proven, tied, found.known, found.addressed, found.earlier, latest, named)
    case = _arrived_after_all(profile, case, found, origin)
    reading = found.reading
    link = (
        follow_links
        and not replayed
        and reading.kind == classifier.VERIFY_LINK
        and reading.confident
        and not found.earlier
        and case.status in CAN_VERIFY
    )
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
            return True
        if case.status in AWAITING_REPLY:
            set_aside(profile.conn, case)
    # The case is the person's from here, and comes back only if the visit works.
    if not _follow(profile, case, found, origin, matcher, get, report, authserv, addresses):
        now = get_case(profile.conn, case.id)
        _act_on(profile, now, reading, origin, report, message_id, path, message)
    return True


def classify(
    message: EmailMessage,
    text: str,
    links: list[str],
    company: str = "",
    own_details: Iterable[str] = (),
    letters: Callable[[], str] | None = None,
) -> Classification:
    """What an email says, never sure of one that could only be read in part, or of one from an
    address that mail systems write from. That one may be the company's own answer, and it may
    be a notice in words nobody listed ("this account has been deleted"), which must never
    settle a request by itself, when it arrives or when it is read again: the person reads it.
    `company`, `own_details` and `letters`: as for `classifier.classify`."""
    subject = senders.subject(message)
    reading = classifier.classify(subject, text, message, links, company, own_details, letters)
    if getattr(message, "left_out", False):
        reading = replace(reading, confident=False, cut=True)
    whole = (classifier.REMOVED, classifier.NO_DATA, classifier.CANT_IDENTIFY)
    if reading.confident and (reading.kind in whole or reading.needs_nothing):
        # The two versions of one email, plain and HTML, can say different things, and the end of
        # one may finish a sentence that the other leaves open. So each has to say the same alone.
        versions = [words for kind, words in parsing.texts(message) if kind.startswith("text/")]
        for words in versions if len(versions) > 1 else []:
            alone = classifier.classify(
                subject, words, message, links, company, own_details, letters
            )
            if words.strip() and (alone.kind, alone.confident) != (reading.kind, True):
                reading = replace(reading, confident=False)
                break
    # A From that can't be made out ("postmaster@x <postmaster@x>", two addresses, none) counts
    # as one too: nothing says it isn't.
    sender = email.utils.parseaddr(senders.raw_header(message, "From"))[1].replace('"', "")
    if not sender or BOUNCE_SENDERS.match(sender):
        reading = replace(reading, confident=False, notice=True)
    return reading


def _read(
    matcher: Matcher, found: Found, addresses: Iterable[str], authserv: Iterable[str]
) -> Found:
    """What an email is and says. Raises if any part of it can't be made out."""
    message = found.message
    text = _body_text(message)
    if _is_bounce(message, found.sender, text):
        found = replace(found, bounced=True)
        if not _permanent(message, text):
            return found
        case, proven = matcher.match_bounce(message, text)
        known = senders.check(message, matcher.domains[case.id], authserv) if case else ""
        # Whatever it carries, one that failed its checks changes nothing without the person.
        return replace(found, case=case, proven=proven and known != senders.FAILED, known=known)
    case, proven = matcher.match(message, found.sender, text)
    if case is None:
        return found
    links = _html_links(message)
    reading = classify(message, text, links, *what_is_known(matcher.profile, case))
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
        undelivered=_not_delivered(message, text),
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
    why, matched = bounce_decision(profile, matcher, case, found.message, text, found.proven)
    contact = (case.contact or "").lower()
    if why:
        with one_step(profile.conn):
            _record(profile, case, raw, found, "bounce")
            if case.status in waiting.CAN_BOUNCE:  # else nobody would expect it to change anything
                events.append(profile.conn, waiting.BOUNCE_FILED, case_id=case.id, reason=why)
        return
    if not matched:
        # It may be real, or anyone's: on file for the person to see, and nothing else changes.
        if case.last_request_on is not None:
            with one_step(profile.conn):
                _record(profile, case, raw, found, "unmatched_bounce", Origin(sender=found.known))
                failed = FINAL_RECIPIENT.search(text)
                known = waiting.bounces(profile.conn, case)
                # One question, however many come: the others add nothing to the history, or a
                # flood of them would make each one slower to read than the last.
                if (
                    known.asked is None
                    and not known.settled
                    and _names((failed.group(1) if failed else text).lower(), contact)
                ):
                    events.append(
                        profile.conn,
                        waiting.BOUNCE_UNSURE,
                        case_id=case.id,
                        contact=contact,
                        message=_newest_message(profile, case),
                    )
                old = _drop_old_doubtful(profile, case, keep=known.asked)
            for path in old:
                with suppress(OSError):  # still in use: a stray file, and nothing points to it
                    path.unlink(missing_ok=True)
            if (
                waiting.unsure_bounce(profile.conn, case)
                and case.broker_name not in report.doubtful
            ):
                report.doubtful.append(case.broker_name)
        return
    with one_step(profile.conn):
        _record(profile, case, raw, found, "bounce")
        _flag_contact(profile, case)
        if case.status in waiting.CAN_BOUNCE:
            transition(profile.conn, case, Status.BOUNCED, reason="email bounced")
    report.bounces.append(case.broker_name)


def bounce_decision(
    profile: Profile, matcher: Matcher, case: Case, message: EmailMessage, text: str, proven: bool
) -> tuple[str, bool]:
    """Why to ignore a bounce, and whether it can be matched to our letter and address."""
    letters = matcher.letters_named(message, text) if proven else []
    written_to = {_letter_to(profile, message_id) for message_id in letters} - {""}
    contact = (case.contact or "").lower()
    why = _changes_nothing(profile, case, text, letters, written_to) if proven else ""
    return why, proven and (bool(written_to) or _names(text.lower(), contact))


def _changes_nothing(
    profile: Profile, case: Case, text: str, letters: list[str], written_to: set[str]
) -> str:
    """Why a bounce that is about our letter says nothing about the request, or "" if it may.
    One address can stand for several people, and a mail system can take days to give up."""
    contact = (case.contact or "").lower()
    if written_to and contact not in written_to:
        return "it was about an address Stealth doesn't write to any more"
    newest = _newest_letter(profile, case)
    if letters and (newest is None or newest["rfc_message_id"] not in letters):
        return "it was about an earlier letter"
    if contact and _for_somebody_else(text, contact):
        return "it was for another address, not the one Stealth wrote to"
    if newest is not None and waiting.answered_since(profile.conn, case, newest):
        return "they had already answered your letter, so it arrived"
    return ""


def _for_somebody_else(text: str, contact: str) -> bool:
    """A report for machines that names who the email couldn't be delivered to, none of them the
    address we wrote to: that one passes what it gets on to them."""
    failed, address = set(), ""
    final = "final-recipient" in text.lower()
    for name, value in RECIPIENTS.findall(text):
        if name.lower() == "action":
            if value.lower() in ("delivered", "relayed", "expanded", "delayed"):
                failed.discard(address)
        elif "@" in value and name.lower().startswith("final" if final else "original"):
            address = value.lower()
            failed.add(address)
    return bool(failed) and contact not in failed


def _newest_letter(profile: Profile, case: Case) -> dict[str, Any] | None:
    """The last letter to the company's present address."""
    contact = (case.contact or "").lower()
    for row in profile.conn.execute(
        "SELECT id, occurred_at, rfc_message_id FROM message WHERE case_id = ? "
        "AND direction = 'out' "
        "ORDER BY occurred_at DESC, id DESC",
        (case.id,),
    ).fetchall():
        # One whose copy is gone may be it: better to take the bounce for real.
        if _letter_to(profile, row["rfc_message_id"]) in (contact, ""):
            return dict(row)
    return None


CLOCKS_DIFFER = timedelta(minutes=5)


def _letter_went(profile: Profile, case: Case) -> str:
    """When the current request began, going by the letter's own date. One that Stealth was
    stopped in the middle of sending is only known to have gone once somebody answers it."""
    number, began = _request_began(profile, case)
    row = profile.conn.execute(
        "SELECT path FROM message WHERE case_id = ? AND kind = 'request' ORDER BY id DESC LIMIT 1",
        (case.id,),
    ).fetchone()
    event = next((e for e in events.for_case(profile.conn, case.id) if e["id"] == number), None)
    if row is None or event is None or event["payload"].get("after") != Status.SENT.value:
        return began  # this time it's their web form, and any letter was last time's
    try:
        letter = parsing.parse((profile.folder / row["path"]).read_bytes())
        return min(datetime.fromisoformat(began), _dated(letter)).isoformat()
    except Exception:  # its file is gone, or it has no date
        return began


def _dated(message: EmailMessage) -> datetime:
    stamp = email.utils.parsedate_to_datetime(senders.raw_header(message, "Date"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _sent_before(began: str, case: Case, message: EmailMessage) -> bool:
    """The email says it was sent before the letter, or the web form, that the company is to
    answer now. It may answer the one before, and must not settle this one."""
    if case.status in (Status.DRAFT, Status.QUEUED) or case.last_request_on is None:
        return False
    try:
        return bool(began) and _dated(message) < datetime.fromisoformat(began) - CLOCKS_DIFFER
    except Exception:  # no date, or none anybody can make out
        return False


def answers_the_latest(
    profile: Profile,
    matcher: Matcher,
    case: Case,
    message: EmailMessage,
    until: str | None = None,
) -> tuple[bool, bool]:
    """Whether a reply can only come from somebody our newest letter reached: it is on that
    letter's thread, or quotes a reference that no letter before it took to the same address.
    Every letter to a company carries the same reference, so whoever has an old one knows it.
    And whether it is the first of the two: it carries that letter's own Message-ID.
    `until`: when it came, for a reply on file: the newest letter then."""
    letters = _letters_to(profile, case, until)
    if until and not letters:
        return False, False  # nobody can say what it answers
    threaded = senders.raw_headers(message, "In-Reply-To")
    threaded += senders.raw_headers(message, "References")
    named = {i for i in " ".join(threaded).split() if i in matcher.sent_ids}
    if named:
        return (letters[0] in named,) * 2 if letters else (True, False)
    return _first_to_its_address(profile, letters), False


def _letters_to(profile: Profile, case: Case, until: str | None = None) -> list[str]:
    """The Message-IDs of everything sent to a company (`until` then), the newest first."""
    rows = profile.conn.execute(
        "SELECT rfc_message_id, occurred_at FROM message WHERE case_id = ? AND direction = 'out' "
        "ORDER BY occurred_at DESC, id DESC",
        (case.id,),
    )
    last = datetime.fromisoformat(until) if until else None
    return [
        row["rfc_message_id"]
        for row in rows
        if last is None or datetime.fromisoformat(row["occurred_at"]) <= last
    ]


def _first_to_its_address(profile: Profile, letters: list[str]) -> bool:
    """Whether the newest letter is the only one to have gone to its address, so that whoever
    there has our reference has it from that letter. Where a copy on file can't be read, nobody
    can say where that letter went: then no."""
    if len(letters) < 2:
        return True
    newest = _letter_to(profile, letters[0])
    return bool(newest) and all(
        _letter_to(profile, letter) not in (newest, "") for letter in letters[1:]
    )


def _arrived_after_all(profile: Profile, case: Case, found: Found, origin: Origin) -> Case:
    """An answer to our letter from a company it was said not to have reached: the letter
    arrived, so the case is waiting for a reply again, with the deadline it had. A letter lined
    up since then for another address is called off: the company has answered the first one.

    Only for an email that shows it (`Origin.shows_it_arrived`), and not for an out-of-office
    one, or one that says itself that an email wasn't delivered: a mail system that turns a
    letter away can send those as well."""
    if (
        not origin.shows_it_arrived
        or found.reading.kind == classifier.AUTO_REPLY
        or found.undelivered
        or case.last_request_on is None
        or deliveries.find(profile.conn, case.id) is not None  # the new one is on its way
    ):
        return case
    with one_step(profile.conn):
        if case.status in (Status.DRAFT, Status.QUEUED) and waiting.bounced(profile.conn, case):
            reason = "they answered the first letter, so the new one isn't needed"
            case = transition(profile.conn, case, Status.BOUNCED, reason=reason)
        if case.status is Status.BOUNCED:
            case = arrived_after_all(profile, case)
    return case


def _newest_message(profile: Profile, case: Case) -> int:
    row = profile.conn.execute("SELECT max(id) AS id FROM message WHERE case_id = ?", (case.id,))
    return int(row.fetchone()["id"])


def answered_already(profile: Profile, case: Case, bounced: bool) -> bool:
    """Whether the person's last word on such an email was this very answer: a second press."""
    asked = (waiting.BOUNCE_UNSURE, waiting.BOUNCE_ANSWERED)
    last = [e for e in events.for_case(profile.conn, case.id) if e["type"] in asked][-1:]
    return bool(
        last
        and last[0]["type"] == waiting.BOUNCE_ANSWERED
        and last[0]["payload"].get("bounced") is bounced
    )


def answer_bounce(profile: Profile, broker: str, *, bounced: bool) -> Case:
    """The person's answer about an email that says their letter didn't arrive. "Yes" does what
    a bounce that Stealth can match does. "No" leaves the case as it was."""
    case = find_case(profile.conn, broker)
    message = waiting.unsure_bounce(profile.conn, case)
    if message is None and answered_already(profile, case, bounced):
        return case  # a second click on the same button
    if message is None:
        raise ProfileError(f"There is nothing to answer about your letter to {case.broker_name}.")
    with one_step(profile.conn):
        events.append(
            profile.conn, waiting.BOUNCE_ANSWERED, case_id=case.id, actor="you", bounced=bounced
        )
        if not bounced:
            return case  # on file, and nothing changes
        profile.conn.execute("UPDATE message SET kind = 'bounce' WHERE id = ?", (message,))
        _flag_contact(profile, case)
        return transition(
            profile.conn, case, Status.BOUNCED, actor="you", reason="you said the email bounced"
        )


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


def _drop_old_doubtful(profile: Profile, case: Case, keep: int | None) -> list[Path]:
    """Anyone can send an email that says a letter didn't arrive, so only the newest few that
    can't be matched are kept, and the one the person is asked about. The older ones' files are
    the caller's to delete."""
    rows = profile.conn.execute(
        "SELECT id, path, sha256 FROM message WHERE case_id = ? AND kind = 'unmatched_bounce' "
        "AND id IS NOT ? ORDER BY id DESC LIMIT -1 OFFSET ?",
        (case.id, keep, KEPT_DOUBTFUL - (keep is not None)),
    ).fetchall()
    for row in rows:
        _remember(profile, row["sha256"], "")  # still in the mailbox, and not filed again
        profile.conn.execute("DELETE FROM message WHERE id = ?", (row["id"],))
    return [profile.folder / row["path"] for row in rows]


def _tied(profile: Profile, matcher: Matcher, case: Case, proven: bool) -> bool:
    """The email is about the request. While a company's web form is still to be filled in there
    is no letter to answer, and quoting a reference doesn't mean the form went."""
    if case.status is Status.AWAITING_FORM:
        return matcher.form_sent_lately(profile, case)
    return proven or matcher.form_sent_lately(profile, case)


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
            texts.append(f"Subject: {letter.get('Subject', '')}")  # known as such
            for part in letter.walk():
                payload = part.get_payload(decode=True)
                if part.get_content_type() == "text/plain" and isinstance(payload, bytes):
                    texts.append(payload.decode(errors="replace"))
    return "\n".join(map(str, texts))


def what_is_known(profile: Profile, case: Case) -> tuple[str, tuple[str, ...], Callable[[], str]]:
    """What a reply is read against (see `classify`)."""
    person, account = profile.person(), profile.mail_account()
    own = (*person.emails, account.address if account else "", *person.names, person.display_name)
    return case.broker_name, own, lambda: _letters(profile, case)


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
    confirmed: set[str] = field(default_factory=set)  # and the page, or the person, said so
    replayed: set[str] = field(default_factory=set)  # in an email read again for a rebuild
    # Those the person said they had used: the pages, and each link as it was (`waiting.exactly`).
    pages: set[str] = field(default_factory=set)
    exact: set[str] = field(default_factory=set)

    @property
    def never_open(self) -> set[str]:
        return self.opened | self.replayed | self.confirmed | self.pages

    def settled(self, result: verify.Result) -> bool:
        """It is a link that was confirmed before. One to the same page as a link the person
        used, with something else after its "#", isn't: it can be for another request."""
        if result.repeat is None:
            return False
        if result.repeat in self.confirmed:
            return True
        link = result.url or ""
        direct = verify.fingerprint(link) == result.repeat
        used = waiting.exactly(link) if direct else waiting.at_place(result.repeat)
        return result.repeat in self.pages and used in self.exact


def _links(profile: Profile, case: Case) -> Links:
    links = Links()
    for row in profile.conn.execute(
        "SELECT type, payload FROM event WHERE id > ? AND type IN (?, ?, ?, ?)",
        (
            _request_began(profile, case)[0],
            "link_opening",
            "link_replayed",
            waiting.LINK_CONFIRMED,
            autopilot.EVENT,
        ),
    ):
        payload = json.loads(row["payload"])
        if row["type"] == "link_opening":
            links.opened.add(str(payload.get("link_sha256")))
        elif row["type"] == "link_replayed":
            links.replayed.update(payload.get("links", ()))
        elif "exact" in payload:
            links.pages.update(payload.get("links", ()))
            links.exact.update(payload["exact"])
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
        opened=links.never_open,
        opening=opening,
        own=own,
    )
    with one_step(conn):
        # The person may have dealt with the case during the visit. Then their answer stands.
        now = get_case(conn, case.id)
        untouched = now.status is (Status.REPLIED if case.status in AWAITING_REPLY else case.status)
        if result.done or links.settled(result):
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
                    reason=result.why
                    if result.repeat in links.opened
                    else "you had already used this link",
                )
                report.repeated.append(case.broker_name)
            if not untouched:
                return True
            if case.status in AWAITING_REPLY:
                put_back(conn, case)
            elif case.status is Status.AWAITING_FORM and result.done:
                mark_sent(profile, case, jurisdiction_of(profile), actor=autopilot.ACTOR)
            elif case.status is Status.REPLIED:
                link_dealt_with(profile, case, actor=autopilot.ACTOR)
            return True
        why = result.why
        if result.repeat in links.replayed:
            why = "the link was in an email from before Stealth was rebuilt, so it wasn't opened"
        elif result.repeat in links.pages - links.opened:
            why = "it has a new link to a page you have used before"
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
    if reading.needs_nothing and case.status.value not in waiting.HEARD:
        return  # filed: nothing was waiting for it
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
    if (
        target is Status.EXTENDED
        and case.deadline_on is not None
        and sent_on > (case.reply_by or case.deadline_on)
    ):
        # A company has to say it needs longer within the first month (or the time it has been
        # given since the person confirmed the request with its link). Said after the deadline
        # has passed, it isn't taken on trust: the person reads it and decides.
        return False
    if target is Status.REFUSED and case.complaint_on:
        return False  # refused after a complaint means the ICO: a person takes that step
    if (
        target in (Status.REMOVED, Status.NO_DATA, Status.CANT_FIND)
        and case.last_request_on is None
    ):
        return False
    if target is Status.CANT_FIND and case.status is Status.NO_DATA:
        return False  # recorded as holding nothing already: only the person changes that
    return target in TRANSITIONS[case.status] and target is not case.status


def _id_to_keep(profile: Profile, message_id: str) -> str | None:
    """An email's own Message-ID, for answers to go under, unless it isn't one or another email
    on file has it."""
    taken = profile.conn.execute("SELECT 1 FROM message WHERE rfc_message_id = ?", (message_id,))
    return usable_id(message_id) if usable_id(message_id) and not taken.fetchone() else None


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
        rfc_message_id=_id_to_keep(profile, found.message_id),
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
        "notice": reading.notice,
        "unreadable": reading.unreadable,
        **origin.stored(),
    }
