"""Rebuild from Gmail: recreate a lost profile's cases from the letters in the Sent folder.

Every Stealth letter carries its case reference ("[Ref STL-...]") in the subject, and Gmail keeps a
copy of each one. So after a fresh `stealth init` with Google sign-in, the cases can be put back:
one per reference, with the company found from the address the letter went to, then every letter
and reply replayed in date order. Each step runs with the clock set to when it happened, so the
sent dates, deadlines, complaint dates and repeat dates come out as they were.

Read-only on the mailbox, like everything else. Nothing is sent. The dry run does the whole
rebuild in a throwaway copy of the profile and reports what it would make, so what you check is
exactly what the real run would do.

Letters Stealth can't tie to a company in the broker list (usually ones to companies you added
yourself, or test letters to your own address) are listed, not guessed at.
"""

from __future__ import annotations

import email.utils
import hashlib
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from typing import Protocol

from stealth.cases import deadlines
from stealth.cases.engine import (
    _clock_restarted,
    jurisdiction_of,
    mark_sent,
    save_message,
)
from stealth.cases.state import (
    TRANSITIONS,
    Case,
    Status,
    all_cases,
    create_case,
    get_case,
    transition,
)
from stealth.core import clock, paths
from stealth.core.errors import ProfileError
from stealth.core.jurisdictions import Jurisdiction
from stealth.core.secrets import MemoryStore
from stealth.db import events
from stealth.inbox import parsing, processor, sender
from stealth.mail.base import IncomingMail
from stealth.profiles.store import Profile, ProfileStore
from stealth.registry.loader import Broker

log = logging.getLogger(__name__)

REASON = "rebuilt from Gmail"
REQUEST, COMPLAINT, FOLLOW_UP = "request", "complaint", "response"
# A day either side: Gmail's search is by day, and a reply can't come before its letter anyway.
_SLACK = timedelta(days=1)


class MailSource(Protocol):
    """What the rebuild reads. In the app, the Gmail mailbox (`GmailApiMailbox`)."""

    def sent_letters(self) -> list[IncomingMail]: ...

    def thread(self, thread_id: str) -> list[IncomingMail]: ...

    def replies_since(self, since: date, domains: list[str]) -> list[IncomingMail]: ...


@dataclass(frozen=True)
class Letter:
    """One Stealth letter found in the mailbox."""

    ref: str
    kind: str  # request, complaint or response
    sent_at: datetime
    to: str
    subject: str
    message_id: str
    raw: bytes
    thread_id: str = ""


@dataclass
class Planned:
    """One case to recreate: a reference, the company, and its letters, oldest first."""

    ref: str
    to: str
    broker: Broker | None
    letters: list[Letter] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)  # older references to the same company

    @property
    def first_sent(self) -> datetime:
        return self.letters[0].sent_at


@dataclass
class Outcome:
    """A recreated case, as it ended up."""

    company: str
    ref: str
    first_sent: date
    requests: int
    complaints: int
    follow_ups: int
    replies: int
    status: str
    deadline: date | None
    next_action: date | None


@dataclass
class Report:
    cases: list[Outcome] = field(default_factory=list)
    unmatched: list[Planned] = field(default_factory=list)  # no company in the broker list
    to_self: int = 0  # test letters to your own address
    already: list[str] = field(default_factory=list)  # companies already written to here
    replies_read: int = 0
    replies_unmatched: int = 0
    skipped_steps: list[str] = field(default_factory=list)  # letters that didn't fit the history


# Finding the letters ------------------------------------------------------------------------


def _kind(subject: str) -> str:
    """What a letter was, from its subject (see the templates' first lines)."""
    plain = subject.strip().lower()
    if plain.startswith("re:"):
        return FOLLOW_UP
    if "complaint" in plain or plain.startswith("follow-up:"):
        return COMPLAINT
    return REQUEST


def parse_letters(found: list[IncomingMail], own: str) -> list[Letter]:
    """The Stealth letters among `found`: sent by you, with a case reference in the subject."""
    letters: dict[str, Letter] = {}
    for item in found:
        if not item.sent:
            continue  # it only says it's from you
        try:
            letter = _letter(item, own)
        except Exception as exc:  # nothing Stealth wrote: its own letters can all be read
            log.warning("A sent email couldn't be read: %s", type(exc).__name__)
            continue
        if letter is not None:
            letters[letter.message_id] = letter
    return sorted(letters.values(), key=lambda letter: letter.sent_at)


def _letter(item: IncomingMail, own: str) -> Letter | None:
    message = parsing.parse(item.raw)
    subject = sender.subject(message)
    ref = processor.REF_RE.search(subject)
    writer = email.utils.parseaddr(sender.raw_header(message, "From"))[1].lower()
    sent_at = _date_of(message)
    if ref is None or sent_at is None or (own and writer != own):
        return None
    message_id = sender.raw_header(message, "Message-ID") or hashlib.sha256(item.raw).hexdigest()
    to = email.utils.parseaddr(sender.raw_header(message, "To"))[1].lower()
    return Letter(
        ref.group(), _kind(subject), sent_at, to, subject, message_id, item.raw, item.thread_id
    )


def _date_of(message: Message) -> datetime | None:
    """When an email says it was sent. None if it doesn't, or if that can't be: a date still to
    come would put it after everything else, and everything it settles in the future too."""
    try:
        moment = email.utils.parsedate_to_datetime(sender.raw_header(message, "Date"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        moment = moment.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None
    return moment if moment <= clock.now() + timedelta(days=1) else None


def _broker_for(address: str, brokers: dict[str, Broker]) -> Broker | None:
    """The company a letter went to: by its exact address, else by a domain only it uses."""
    for broker in brokers.values():
        if broker.email and broker.email.lower() == address:
            return broker
    domain = address.rsplit("@", 1)[-1]
    hits = [
        b
        for b in brokers.values()
        if any(domain == d or domain.endswith(f".{d}") for d in b.all_domains)
    ]
    return hits[0] if len(hits) == 1 else None


def plan(letters: list[Letter], brokers: dict[str, Broker], own: str) -> tuple[list[Planned], int]:
    """Group letters into cases by reference. Returns (cases, letters to your own address)."""
    by_ref: dict[str, Planned] = {}
    to_self = 0
    for letter in letters:
        if letter.to == own:
            to_self += 1
            continue
        if letter.ref not in by_ref:
            by_ref[letter.ref] = Planned(letter.ref, letter.to, _broker_for(letter.to, brokers))
        by_ref[letter.ref].letters.append(letter)
    cases = [p for p in by_ref.values() if any(x.kind == REQUEST for x in p.letters)]
    # A reference with only follow-ups means the first letter is gone: not enough to rebuild.
    return sorted(_one_per_company(cases), key=lambda p: p.first_sent), to_self


def _one_per_company(cases: list[Planned]) -> list[Planned]:
    """Merge references that went to the same company into one case.

    That happens when a profile was set up twice: the company got a second first letter, under a
    new reference. A company has one case, so its letters are put together, oldest first, and
    the case takes the newest reference, the one the company saw last. Replies quoting an older
    one still match, through the letters kept on the case.
    """
    merged: dict[str, Planned] = {}
    kept: list[Planned] = []
    for item in sorted(cases, key=lambda p: p.first_sent):
        if item.broker is None:
            kept.append(item)  # listed for the person, never guessed at
            continue
        if item.broker.id not in merged:
            merged[item.broker.id] = item
            continue
        into = merged[item.broker.id]
        into.letters = sorted([*into.letters, *item.letters], key=lambda x: x.sent_at)
        into.aliases.append(into.ref)
        newest = max((x for x in into.letters if x.kind == REQUEST), key=lambda x: x.sent_at)
        into.ref, into.to = newest.ref, newest.to
    return kept + list(merged.values())


# Replaying ----------------------------------------------------------------------------------


@contextmanager
def _at(moment: datetime) -> Iterator[None]:
    with clock.frozen_at(moment):
        yield


def _sent_letters_on(profile: Profile, case: Case) -> int:
    row = profile.conn.execute(
        "SELECT count(*) AS n FROM message WHERE case_id = ? AND direction = 'out'", (case.id,)
    ).fetchone()
    return int(row["n"])


def _open_case(profile: Profile, item: Planned, report: Report) -> Case | None:
    """The case to rebuild into: a new one, or a letter set up here but never sent."""
    assert item.broker is not None
    broker = item.broker
    existing = next((c for c in all_cases(profile.conn) if c.broker_id == broker.id), None)
    if existing is not None:
        if existing.status not in (Status.DRAFT, Status.QUEUED) or _sent_letters_on(
            profile, existing
        ):
            report.already.append(broker.name)
            return None
        # Set up here, never sent: take over the old reference and address, so replies match.
        profile.conn.execute(
            "UPDATE cases SET ref = ?, contact = ?, created_at = ? WHERE id = ?",
            (item.ref, item.to, item.first_sent.isoformat(), existing.id),
        )
        events.append(profile.conn, "case_rebuilt", case_id=existing.id, ref=item.ref)
        case = get_case(profile.conn, existing.id)
    else:
        with _at(item.first_sent):
            case = create_case(
                profile.conn,
                broker_id=broker.id,
                broker_name=broker.name,
                broker_domain=broker.domain,
                category=broker.category,
                method=broker.method,
                contact=item.to,
                tier=broker.tier,
                template="erasure",
                ref=item.ref,
            )
    if case.status is Status.DRAFT:
        with _at(item.first_sent):
            case = transition(profile.conn, case, Status.QUEUED, reason=REASON)
    return case


def _save_letter(profile: Profile, case: Case, letter: Letter, own: str) -> None:
    with _at(letter.sent_at):
        save_message(
            profile,
            case,
            direction="out",
            kind=letter.kind,
            raw=letter.raw,
            rfc_message_id=letter.message_id,
            sender=own,
            subject=letter.subject,
        )


def _replay_letter(profile: Profile, case: Case, letter: Letter, report: Report) -> None:
    """Move a case as sending this letter did."""
    jurisdiction = jurisdiction_of(profile)
    case = get_case(profile.conn, case.id)
    with _at(letter.sent_at):
        if letter.kind == REQUEST:
            if case.status in (
                Status.REMOVED,
                Status.NO_DATA,
                Status.CANT_FIND,
                Status.BOUNCED,
                Status.SKIPPED,
            ):
                case = transition(profile.conn, case, Status.QUEUED, reason=REASON)
            if case.status in (Status.SENT, Status.EXTENDED):
                _sent_again(profile, case, jurisdiction)
                return
            if Status.SENT not in TRANSITIONS[case.status]:
                report.skipped_steps.append(f"{case.broker_name}: a letter while {case.status}")
                return
            mark_sent(profile, case, jurisdiction, actor="stealth")
        elif letter.kind == COMPLAINT:
            if Status.COMPLAINT_SENT not in TRANSITIONS[case.status]:
                report.skipped_steps.append(f"{case.broker_name}: a complaint while {case.status}")
                return
            today = clock.local_date(jurisdiction.tz)
            transition(
                profile.conn,
                case,
                Status.COMPLAINT_SENT,
                reason=f"formal complaint sent ({REASON})",
                complaint_on=today,
                next_action_on=deadlines.ico_ready_on(today, profile.settings()),
            )
        elif case.status in (Status.REPLIED, Status.ID_REQUESTED, Status.NEEDS_YOU):
            # A follow-up: an answer to what they asked, or a chase. Restarting the clock gives
            # the later of the two possible deadlines, so nothing is ever complained about early.
            _clock_restarted(profile, case, jurisdiction, reason=f"follow-up sent ({REASON})")


def _sent_again(profile: Profile, case: Case, jurisdiction: Jurisdiction) -> None:
    """A second first letter while the company was still due to answer the first (a profile set
    up twice). The clock runs from the newer letter: the later deadline, so nothing is ever
    complained about early. The status stays "sent"; only the dates move."""
    today = clock.local_date(jurisdiction.tz)
    deadline = deadlines.response_deadline(today, jurisdiction)
    profile.conn.execute(
        "UPDATE cases SET status = ?, relevant_time = ?, deadline_on = ?, last_request_on = ?, "
        "next_action_on = ?, complaint_on = NULL, more_time_until = NULL WHERE id = ?",
        (
            Status.SENT.value,
            today.isoformat(),
            deadline.isoformat(),
            today.isoformat(),
            deadline.isoformat(),
            case.id,
        ),
    )
    events.append(
        profile.conn,
        "status_changed",
        case_id=case.id,
        actor="stealth",
        before=case.status.value,
        after=Status.SENT.value,
        reason=f"request sent again ({REASON}), reply due {deadline.isoformat()}",
    )


def _reply_time(raw: bytes) -> datetime | None:
    try:
        return _date_of(parsing.parse(raw))
    except Exception as exc:  # it is left out, as one with no date is
        log.warning("An email couldn't be read: %s", type(exc).__name__)
        return None


def replay(
    profile: Profile,
    planned: list[Planned],
    replies: list[IncomingMail],
    brokers: dict[str, Broker],
    report: Report,
) -> None:
    """Recreate the cases in `planned` on `profile`, then replay letters and replies in order."""
    account = profile.mail_account()
    own = account.address.lower() if account else ""
    made: dict[str, Case] = {}
    for item in planned:
        if item.broker is None:
            report.unmatched.append(item)
            continue
        case = _open_case(profile, item, report)
        if case is None:
            continue
        made[item.ref] = case
        for letter in item.letters:
            _save_letter(profile, case, letter, own)

    # Every letter is on file now, so replies threaded to any of them can be matched.
    matcher = processor.Matcher(profile, brokers)
    timeline: list[tuple[datetime, int, IncomingMail | tuple[Case, Letter]]] = []
    for item in planned:
        if item.ref in made:
            timeline.extend((x.sent_at, 0, (made[item.ref], x)) for x in item.letters)
    starts = min((entry[0] for entry in timeline), default=None)
    for reply in replies:
        moment = _reply_time(reply.raw)
        # Mail from a company before any letter went to it can't be an answer (Gmail's search is
        # by day, so a little from the day before can turn up).
        if moment is not None and starts is not None and moment >= starts:
            timeline.append((moment, 1, reply))
    timeline.sort(key=lambda entry: (entry[0], entry[1]))

    inbox = processor.InboxReport()
    for moment, _order, entry in timeline:
        if isinstance(entry, IncomingMail):
            try:
                with _at(moment):
                    processor.handle(profile, matcher, entry.raw, inbox, replayed=True)
            except Exception as exc:  # one email mustn't cost the person the rest
                log.warning("An email couldn't be dealt with: %s", type(exc).__name__)
                inbox.unfinished += 1
        else:
            owner, letter = entry
            _replay_letter(profile, owner, letter, report)
    report.replies_read = len(inbox.replies) + len(inbox.resolved) + len(inbox.acknowledged)
    report.replies_read += len(inbox.bounces)
    report.replies_unmatched = inbox.unmatched + inbox.unreadable + inbox.unfinished

    for ref, case in made.items():
        report.cases.append(_outcome(profile, get_case(profile.conn, case.id), ref, planned))


def _outcome(profile: Profile, case: Case, ref: str, planned: list[Planned]) -> Outcome:
    item = next(p for p in planned if p.ref == ref)
    tz = jurisdiction_of(profile).tz
    replies = profile.conn.execute(
        "SELECT count(*) AS n FROM message WHERE case_id = ? AND direction = 'in' "
        "AND kind != 'unmatched_bounce'",
        (case.id,),
    ).fetchone()["n"]
    return Outcome(
        company=case.broker_name,
        ref=ref,
        first_sent=clock.to_local_date(item.first_sent, tz),
        requests=sum(1 for x in item.letters if x.kind == REQUEST),
        complaints=sum(1 for x in item.letters if x.kind == COMPLAINT),
        follow_ups=sum(1 for x in item.letters if x.kind == FOLLOW_UP),
        replies=int(replies),
        status=case.status.value,
        deadline=case.deadline_on,
        next_action=case.next_action_on,
    )


# Running it ---------------------------------------------------------------------------------


def _letters(profile: Profile, mail: MailSource) -> tuple[list[Letter], str]:
    account = profile.mail_account()
    if account is None:
        raise ProfileError("No email account connected yet.", hint="Run `stealth init`.")
    own = account.address.lower()
    return parse_letters(mail.sent_letters(), own), own


def _replies(
    profile: Profile, mail: MailSource, planned: list[Planned], letters: list[Letter]
) -> list[IncomingMail]:
    """Everything that might answer these letters: their own Gmail conversations, anything
    quoting a reference, and mail from the companies' domains since the first letter."""
    if not planned:
        return []
    found: dict[bytes, IncomingMail] = {}
    for thread_id in dict.fromkeys(x.thread_id for x in letters if x.thread_id):
        for mail_item in mail.thread(thread_id):
            found.setdefault(mail_item.raw, mail_item)
    domains: set[str] = set()
    for item in planned:
        domains.add(item.to.rsplit("@", 1)[-1])
        if item.broker:
            domains.update(item.broker.all_domains)
    since = clock.to_local_date(planned[0].first_sent, jurisdiction_of(profile).tz) - _SLACK
    for mail_item in mail.replies_since(since, sorted(domains)):
        found.setdefault(mail_item.raw, mail_item)
    return list(found.values())


def rebuild(profile: Profile, mail: MailSource, brokers: dict[str, Broker]) -> Report:
    """The real thing: recreate the cases on this profile. Autopilot is paused afterwards, so
    you can check the result before anything is sent."""
    letters, own = _letters(profile, mail)
    planned, to_self = plan(letters, brokers, own)
    replies = _replies(profile, mail, planned, letters)
    report = Report(to_self=to_self)
    events.append(profile.conn, "profile_rebuilt", actor="you", letters=len(letters))
    replay(profile, planned, replies, brokers, report)
    if report.cases:
        profile.save_settings(autopilot=False)
    return report


def preview(profile: Profile, mail: MailSource, brokers: dict[str, Broker]) -> Report:
    """A dry run: the whole rebuild in a throwaway copy of this profile. Nothing here changes."""
    letters, own = _letters(profile, mail)
    planned, to_self = plan(letters, brokers, own)
    replies = _replies(profile, mail, planned, letters)
    report = Report(to_self=to_self)
    with paths.temp_folder("stealth-rebuild-") as folder:
        scratch = ProfileStore(MemoryStore(), home=folder)
        scratch_id, _code = scratch.create()
        with scratch.open(scratch_id) as copy:
            copy.save_person(profile.person())
            account = profile.mail_account()
            assert account is not None
            copy.save_mail_account(account)
            settings = profile.settings()
            copy.save_settings(
                ico_ready_days=settings.ico_ready_days,
                resend_days_people_search=settings.resend_days_people_search,
                resend_days_other=settings.resend_days_other,
            )
            # Companies already written to on the real profile are left alone there too.
            for case in all_cases(profile.conn):
                if case.status not in (Status.DRAFT, Status.QUEUED) or _sent_letters_on(
                    profile, case
                ):
                    report.already.append(case.broker_name)
            busy = set(report.already)
            kept = [p for p in planned if not (p.broker and p.broker.name in busy)]
            replay(copy, kept, replies, brokers, report)
    return report
