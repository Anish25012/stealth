"""Sending letters and acting on what comes back.

Dry runs write `.eml` files and change nothing else. Only a live send creates or moves cases, so a
person can preview as often as they like without affecting a deadline.
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import logging
import secrets as pysecrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path

from stealth import autopilot
from stealth.cases import deadlines, deliveries, waiting
from stealth.cases.fence import keep_to
from stealth.cases.state import (
    TRANSITIONS,
    Case,
    MovedOnError,
    Status,
    all_cases,
    create_case,
    find_case,
    get_case,
    transition,
)
from stealth.core import clock
from stealth.core.errors import (
    MailAuthError,
    MailConnectionError,
    MailSendError,
    MayHaveGoneError,
    ProfileError,
)
from stealth.core.jurisdictions import Jurisdiction, for_country
from stealth.core.paths import ensure_private_dir
from stealth.core.watch import SEND_SECONDS, Watch
from stealth.custom import store as custom
from stealth.db import events
from stealth.db.connection import is_locked, one_step, patient
from stealth.mail.base import DIDNT_GO, Transport, compose, get_ready, hand_over, let_go
from stealth.profiles.models import MailAccount, Person
from stealth.profiles.store import Profile
from stealth.registry import details as allowed
from stealth.registry.loader import Broker, Selection, load_registry, select_brokers
from stealth.templates.render import format_date, identity_context, render

log = logging.getLogger(__name__)

Sleep = Callable[[float], None]


@dataclass
class SendReport:
    sent: list[str] = field(default_factory=list)
    written: list[Path] = field(default_factory=list)
    forms: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    held_back: int = 0  # due, but over today's sending limit


def new_ref() -> str:
    return f"STL-{pysecrets.token_hex(4).upper()}"


def jurisdiction_of(profile: Profile) -> Jurisdiction:
    return for_country(profile.person().country)


def _account(profile: Profile) -> MailAccount:
    account = profile.mail_account()
    if account is None:
        raise ProfileError("No email account connected yet.", hint="Run `stealth init`.")
    return account


# Letters ------------------------------------------------------------------------------------


def request_message(
    person: Person,
    account: MailAccount,
    jurisdiction: Jurisdiction,
    *,
    contact: str,
    tier: str,
    ref: str,
    today: date,
    details: allowed.Details,
    listing: str | None = None,
) -> EmailMessage:
    deadline = deadlines.response_deadline(today, jurisdiction)
    letter = render(
        jurisdiction,
        "erasure",
        ref=ref,
        deadline=format_date(deadline),
        listing=listing,
        **identity_context(person, account, extended=tier == "extended", details=details),
    )
    return compose(letter, account.address, contact)


def complaint_message(
    person: Person,
    account: MailAccount,
    jurisdiction: Jurisdiction,
    case: Case,
    *,
    grievance: str,
    details: allowed.Details,
) -> EmailMessage:
    assert case.contact and case.last_request_on
    context = identity_context(person, account, extended=False, details=details)
    letter = render(
        jurisdiction,
        "complaint",
        ref=case.ref,
        request_date=format_date(case.last_request_on),
        grievance=grievance,
        **context,
    )
    return compose(letter, account.address, case.contact)


# Evidence -----------------------------------------------------------------------------------


def _evidence_file(profile: Profile, broker_id: str, label: str) -> Path:
    folder = ensure_private_dir(profile.evidence / broker_id)
    stamp = clock.now().strftime("%Y%m%dT%H%M%SZ")
    path = folder / f"{stamp}-{label}.eml"
    counter = 1
    while path.exists():
        path = folder / f"{stamp}-{label}-{counter}.eml"
        counter += 1
    return path


def save_message(
    profile: Profile,
    case: Case,
    *,
    direction: str,
    kind: str,
    raw: bytes,
    rfc_message_id: str | None,
    sender: str | None,
    subject: str | None,
    classification: str | None = None,
    at: datetime | None = None,
) -> Path:
    path = _evidence_file(profile, case.broker_id, kind)
    path.write_bytes(raw)
    profile.conn.execute(
        "INSERT INTO message (case_id, direction, kind, rfc_message_id, sender, subject, "
        "occurred_at, path, sha256, classification) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            case.id,
            direction,
            kind,
            rfc_message_id,
            sender,
            subject,
            (at or clock.now()).isoformat(),
            str(path.relative_to(profile.folder)),
            hashlib.sha256(raw).hexdigest(),
            classification,
        ),
    )
    return path


def sent_today(profile: Profile, jurisdiction: Jurisdiction) -> int:
    """How many of the day's places are taken, by emails and by web forms. An email that may have
    gone has taken one, and keeps it whatever the person says: "It went" files its copy as of when
    it was sent, "Send it again anyway" leaves the first try in the history, and so does an outcome
    they record. So does a form: each try at sending it is in the history."""
    conn, today = profile.conn, clock.local_date(jurisdiction.tz)
    rows = conn.execute(
        "SELECT occurred_at FROM message WHERE direction = 'out' "
        "UNION ALL SELECT started_at FROM delivery "
        "UNION ALL SELECT sent_at FROM sender_request WHERE state = 'sending' "
        "UNION ALL SELECT at FROM event WHERE type = 'form_attempt' "
        # One of these emails can tell a company of several addresses.
        "UNION ALL SELECT sent_at FROM email_followup WHERE state = 'sending' "
        "GROUP BY case_id, sent_at "
        "UNION ALL SELECT json_extract(payload, '$.tried_at') FROM event "
        "WHERE type IN ('delivery_again', 'delivery_unsettled') AND NOT EXISTS ("
        # It was still on its way as its case moved on, and then it went.
        "SELECT 1 FROM message WHERE rfc_message_id = json_extract(payload, '$.message_id'))"
    )
    return sum(
        clock.to_local_date(datetime.fromisoformat(at), jurisdiction.tz) == today
        for (at,) in rows
        if at
    )


MayGo = Callable[[], bool]


def _go(
    profile: Profile,
    case: Case,
    message: EmailMessage,
    transport: Transport,
    account: MailAccount,
    *,
    put_back: Callable[[], object],
    may_go: MayGo | None,
) -> None:
    """Hand over an email that is noted as going. If it certainly didn't go, `put_back` undoes
    the note, so it can go at the next try. If nobody can say, the note stays and the person is
    asked. `may_go` is the last look at whether it still may, with nothing slow after it."""

    def undo() -> None:
        try:
            with patient(profile.conn), one_step(profile.conn):
                put_back()
        except Exception as exc:
            if not is_locked(exc):
                raise
            log.warning("couldn't note that an email didn't go: the person will be asked")

    with deliveries.in_hand(profile.id, case.id):
        try:
            called_off = may_go is not None and not may_go()
        except Exception:
            undo()
            raise
        if called_off:
            undo()
            raise deliveries.CalledOffError
        try:
            hand_over(transport, message, account.address if transport.wants_bcc else None)
        except DIDNT_GO:
            undo()
            raise


@contextmanager
def _recorded(profile: Profile) -> Iterator[None]:
    """What an email that has gone changes, saved in one step, waiting longer than usual for a
    turn. If it can't be saved at all, the note of the email stays, and the person is asked."""
    try:
        with patient(profile.conn), one_step(profile.conn):
            yield
    except Exception as exc:
        log.warning("an email went, and couldn't be recorded: %s", type(exc).__name__)
        raise MayHaveGoneError from exc


def _deliver(
    profile: Profile,
    case: Case,
    message: EmailMessage,
    kind: str,
    transport: Transport,
    account: MailAccount,
    record: Callable[[], None] | None = None,
    *,
    put_back: Callable[[], object] = lambda: None,
    may_go: MayGo | None = None,
) -> None:
    """Send an email its caller has already noted as "sending", and keep a copy. `record` is
    the caller's own note that it went, saved in the same step as the copy, and `put_back` the
    one that it certainly didn't. Neither happens twice, if the person has said that it went."""
    _go(profile, case, message, transport, account, put_back=put_back, may_go=may_go)
    with _recorded(profile):
        if _filed(profile, case, str(message["Message-ID"])):
            return
        _file(profile, case, message, kind, account)
        if record is not None:
            record()


def send_once(
    profile: Profile,
    case: Case,
    message: EmailMessage,
    transport: Transport,
    *,
    kind: str,
    what: str,
    actor: str,
    went: Callable[[Case], Case],
    may_go: MayGo | None = None,
    still_due: Callable[[], bool] | None = None,
    room: Callable[[], bool] | None = None,
) -> Case:
    """Send one email about a case, and move the case on, never twice.

    The email is noted before it goes (`deliveries`), so a second sender that gets this far is
    refused. When it certainly didn't go (no connection, or the mail server said no), the note
    is taken away and it can go at the next try. If Stealth stops, the line drops or the server
    never answers, the note stays and the person is asked. `went` moves the case on once the
    email has gone, in the same step as the copy kept of it: however long the server took, and
    whatever Stealth has let go of meanwhile. `may_go`: see `_go`. `room`: whether the day has a
    place left, asked as the place is taken (`DayFullError`)."""
    account, conn = _account(profile), profile.conn
    try:
        get_ready(transport)  # the slow part, before anything is noted or looked at
        noted = deliveries.claim(
            conn,
            case,
            message,
            kind=kind,
            what=what,
            actor=actor,
            still_due=still_due,
            room=room,
        )
        _go(
            profile,
            case,
            message,
            transport,
            account,
            put_back=lambda: deliveries.forget(conn, noted),
            may_go=may_go,
        )
    finally:
        let_go(transport)
    with _recorded(profile):
        deliveries.forget(conn, noted)
        now = get_case(conn, case.id)
        if _filed(profile, case, noted.message_id):
            return now  # they have said that it went, and all of this was done then
        _file(profile, case, message, kind, account)
        # Otherwise it was dealt with another way while the email was on its way. A complaint
        # still counts as this round's one.
        fits = noted.still_fits(now) and deliveries.find(conn, case.id) is None
        if fits or (what == deliveries.COMPLAINT and now.round == noted.case_round):
            now = went(now)
    return now


def file_delivery(profile: Profile, case: Case, delivery: deliveries.Delivery) -> None:
    """Keep the copy of an email the person says went, as of when it was being sent."""
    if not _filed(profile, case, delivery.message_id):
        file_copy(profile, case, delivery.kind, delivery.raw, delivery.started_at)


def file_copy(profile: Profile, case: Case, kind: str, raw: bytes, at: datetime) -> None:
    """`at`: when it was being sent, or now, if the computer's clock was ahead at the time."""
    message = email.message_from_bytes(raw, policy=email.policy.default)
    message_id = str(message["Message-ID"])
    if not _filed(profile, case, message_id):
        save_message(
            profile,
            case,
            direction="out",
            kind=kind,
            raw=raw,
            rfc_message_id=message_id,
            sender=parseaddr(str(message["From"]))[1],
            subject=str(message["Subject"]),
            at=min(at, clock.now()),
        )


def written_to_since(profile: Profile, last_message: int) -> list[Case]:
    """The companies an email has gone to since the message with this id was filed."""
    rows = profile.conn.execute(
        "SELECT case_id FROM message WHERE id > ? AND direction = 'out' AND case_id IS NOT NULL "
        "ORDER BY id",
        (last_message,),
    ).fetchall()
    return [get_case(profile.conn, id_) for id_ in dict.fromkeys(id_ for (id_,) in rows)]


def last_message(profile: Profile) -> int:
    row = profile.conn.execute("SELECT COALESCE(MAX(id), 0) FROM message").fetchone()
    return int(row[0])


def _filed(profile: Profile, case: Case, message_id: str) -> bool:
    return bool(
        profile.conn.execute(
            "SELECT 1 FROM message WHERE case_id = ? AND direction = 'out' AND rfc_message_id = ?",
            (case.id, message_id),
        ).fetchone()
    )


def _file(
    profile: Profile, case: Case, message: EmailMessage, kind: str, account: MailAccount
) -> None:
    """Keep a copy of an email that has gone."""
    save_message(
        profile,
        case,
        direction="out",
        kind=kind,
        raw=message.as_bytes(),
        rfc_message_id=str(message["Message-ID"]),
        sender=account.address,
        subject=str(message["Subject"]),
    )


# Requests -----------------------------------------------------------------------------------


def write_dry_run(profile: Profile, broker_id: str, message: EmailMessage, label: str) -> Path:
    path = profile.outbox / f"{broker_id}-{label}.eml"
    path.write_bytes(message.as_bytes())
    return path


def due_selections(profile: Profile, selections: list[Selection]) -> list[Selection]:
    """Brokers with no case yet: the people Stealth hasn't written to."""
    existing = {c.broker_id for c in all_cases(profile.conn)}
    return [s for s in selections if s.broker.id not in existing]


def preview_requests(profile: Profile, brokers: dict[str, Broker]) -> SendReport:
    """Dry run: one `.eml` per email broker due a letter, with no change to any case."""
    person, account, jurisdiction = profile.person(), _account(profile), jurisdiction_of(profile)
    brokers = custom.with_custom(profile, brokers)
    selections = select_brokers(brokers, jurisdiction, profile.settings())
    today = clock.local_date(jurisdiction.tz)
    report = SendReport()
    for selection in due_selections(profile, selections):
        broker = selection.broker
        if broker.method == "form" or not broker.email:
            report.forms.append(broker.name)
            continue
        message = request_message(
            person,
            account,
            jurisdiction,
            contact=broker.email,
            tier=selection.tier,
            ref=new_ref(),
            today=today,
            details=_details(profile, broker.id, broker, selection.tier),
        )
        report.written.append(write_dry_run(profile, broker.id, message, "request"))
    return report


def _create_for(
    profile: Profile,
    selection: Selection,
    *,
    hold: bool,
    actor: str = "stealth",
    reason: str = "new broker",
) -> Case:
    """Open a case for a broker. With `hold`, an email letter waits as a draft for approval."""
    broker = selection.broker
    listing = custom.get(profile, broker.id).listing_url if custom.is_custom(broker.id) else None
    case = create_case(
        profile.conn,
        broker_id=broker.id,
        broker_name=broker.name,
        broker_domain=broker.domain,
        category=broker.category,
        method=broker.method,
        contact=broker.email,
        tier=selection.tier,
        template="erasure",
        ref=new_ref(),
        custom_url=listing,
    )
    if broker.method == "form" or not broker.email:
        return transition(profile.conn, case, Status.AWAITING_FORM, reason="web form only")
    if hold:
        return case  # cases start as drafts
    return transition(profile.conn, case, Status.QUEUED, actor=actor, reason=reason)


def queue_one(profile: Profile, broker: Broker, *, actor: str, reason: str) -> Case:
    """Open and queue a case for just this company, without approval. Others are untouched.

    Only for letters Autopilot may send by itself to a company the person added (autosend).
    """
    if any(c.broker_id == broker.id for c in all_cases(profile.conn)):
        raise ProfileError(f"Stealth is already writing to {broker.name}.")
    return _create_for(profile, Selection(broker, "core"), hold=False, actor=actor, reason=reason)


def open_cases(profile: Profile, brokers: dict[str, Broker], *, hold: bool = True) -> list[str]:
    """Open a case for every broker not yet written to. Sends nothing.

    With `hold`, email letters wait as drafts for approval. Returns the web-form companies.
    """
    jurisdiction, settings = jurisdiction_of(profile), profile.settings()
    brokers = custom.with_custom(profile, brokers)
    forms = []
    for selection in due_selections(profile, select_brokers(brokers, jurisdiction, settings)):
        case = _create_for(profile, selection, hold=hold)
        if case.status is Status.AWAITING_FORM:
            forms.append(case.broker_name)
    return forms


def mark_sent(
    profile: Profile,
    case: Case,
    jurisdiction: Jurisdiction,
    *,
    actor: str,
    on: date | None = None,
) -> Case:
    """Start the clock on a request that has just gone out, or went out `on` an earlier day."""
    today = on or clock.local_date(jurisdiction.tz)
    deadline = deadlines.response_deadline(today, jurisdiction)
    sent = f"request sent on {today.isoformat()}" if on else "request sent"
    # The form isn't confirmed until a "click to confirm" email that came first is dealt with.
    waits = case.status is Status.AWAITING_FORM and any(
        email.link for email in waiting.replies(profile.conn, case)
    )
    with one_step(profile.conn):
        case = transition(
            profile.conn,
            case,
            Status.SENT,
            actor=actor,
            reason=f"{sent}, reply due {deadline.isoformat()}",
            round=case.round + 1,
            relevant_time=today,
            deadline_on=deadline,
            complaint_on=None,
            last_request_on=today,
            next_action_on=deadline,
            more_time_until=None,
        )
        if waits and actor in ("you", "stealth"):  # not when its link was what confirmed it
            case = transition(profile.conn, case, Status.REPLIED, reason=LINK_WAITS)
    return case


LINK_WAITS = "their email with a link to confirm your request is still waiting"


def link_confirmed(profile: Profile, case: Case, message: int | None = None) -> Case:
    """The person used the link in a company's "click to confirm" email: `message`, the one they
    were shown, or else the newest that waits. That deals with it, and with any other that has
    exactly the same link, and nothing else: see `link_dealt_with`.

    Until then the company had no request it could act on, so it gets at least 14 days from
    today before any formal complaint: once in a round, whatever else it sends."""
    from stealth.inbox import verify

    links = [email for email in waiting.replies(profile.conn, case) if email.link]
    if message is not None:
        links = [email for email in links if email.message_id == message]
    to_read = case.status in (Status.REPLIED, Status.NEEDS_YOU)
    if not (to_read and case.last_request_on and links):
        raise ProfileError(f"{case.broker_name} has no link waiting to be confirmed.")
    shown = links[-1]
    given = any(
        e["type"] == waiting.LINK_CONFIRMED
        and e["payload"].get("round") == case.round
        and "until" in e["payload"]
        for e in events.for_case(profile.conn, case.id)
    )
    noted: dict[str, object] = {}
    with one_step(profile.conn):
        if not case.complained and not given:
            today = clock.local_date(jurisdiction_of(profile).tz)
            case = _give_more_time(profile, case, deadlines.after_confirming(today))
            assert case.more_time_until
            noted["until"] = case.more_time_until.isoformat()
            noted["reason"] = (
                f"they have until {case.reply_by.isoformat()} to reply"
                if case.reply_by
                else f"no formal complaint goes to them until after {noted['until']}"
            )
        events.append(
            profile.conn,
            waiting.LINK_CONFIRMED,
            case_id=case.id,
            actor="you",
            # A copy may come later.
            links=sorted({verify.fingerprint(url) for url in shown.urls}),
            exact=sorted({waiting.exactly(url) for url in shown.urls}),
            message=shown.message_id,
            round=case.round,
            **noted,
        )
        return link_dealt_with(profile, case, actor="you")


def _give_more_time(profile: Profile, case: Case, until: date) -> Case:
    profile.conn.execute(
        "UPDATE cases SET more_time_until = ? WHERE id = ?", (until.isoformat(), case.id)
    )
    case = get_case(profile.conn, case.id)
    if case.has_more_time:
        profile.conn.execute(
            "UPDATE cases SET next_action_on = ? WHERE id = ?", (until.isoformat(), case.id)
        )
    return get_case(profile.conn, case.id)


def link_dealt_with(profile: Profile, case: Case, *, actor: str) -> Case:
    """A company's link has been used and the request confirmed. If another reply is waiting to
    be read, the case stays with the person for that one. Otherwise it goes back to waiting for
    whatever it was waiting for before. The deadline itself is unchanged: `Case.reply_by` is the
    day they have until, if the person's confirming gave them longer."""
    if waiting.replies(profile.conn, case):
        return case
    who = "you" if actor == "you" else "Stealth"
    now = "now" if case.has_more_time else "still"
    due = f", reply {now} due {case.reply_by.isoformat()}" if case.reply_by else ""
    back = Status.COMPLAINT_SENT if case.complained else Status.SENT
    if waiting.before_reply(profile.conn, case) is Status.ID_REQUESTED:
        back = Status.ID_REQUESTED
    return transition(
        profile.conn,
        case,
        back,
        actor=actor,
        reason=f"{who} confirmed the request with the link they emailed{due}",
    )


def send_requests(
    profile: Profile,
    brokers: dict[str, Broker],
    transport: Transport,
    *,
    sleep: Sleep,
    only: str | None = None,
    hold_for_approval: bool = False,
    watch: Watch | None = None,
    on_sent: Callable[[Case], None] | None = None,
    report: SendReport | None = None,
) -> SendReport:
    """Live send to new brokers and anything queued, within today's limit.

    With `only`, the rest of the queue is left alone, which is what makes a test send to
    your own inbox safe.

    With `hold_for_approval` (the desktop app), new letters become drafts and only letters the
    person has approved are sent. Without it (the command line, whose `--live --yes` is itself
    the approval), any waiting drafts are approved and sent too.

    `watch` may pause the run between letters and let the person change things, so everything
    is read again for each letter: one they have skipped, or that no longer fits today's limit,
    doesn't go. If `watch` says to stop, that is the last look before each letter too, whoever
    approved it: it stays queued. `on_sent` is told of each letter in the step that records it,
    so what is on record is right however the run ends, and `report` is the one to fill in, for
    a caller that wants to know what had gone when a run broke off.
    """
    watch = watch or Watch(sleep)
    account, jurisdiction, settings = (
        _account(profile),
        jurisdiction_of(profile),
        profile.settings(),
    )
    report = SendReport() if report is None else report

    report.forms = open_cases(profile, brokers, hold=hold_for_approval)
    if not hold_for_approval:
        drafts = [c.broker_id for c in drafts_waiting(profile) if only in (None, c.broker_id)]
        approve(profile, drafts, actor="stealth", reason="sent from the command line")

    going = {d.case_id for d in deliveries.under_way(profile.conn)}  # or may have gone
    queue = [
        c
        for c in all_cases(profile.conn)
        if c.status is Status.QUEUED and only in (None, c.broker_id) and c.id not in going
    ]
    remaining = settings.daily_send_limit - sent_today(profile, jurisdiction)
    report.held_back = max(0, len(queue) - max(0, remaining))

    todays = queue[: max(0, remaining)]
    for number, listed in enumerate(todays):
        delay = settings.send_delay_seconds
        watch.progress(number, len(todays), delay + SEND_SECONDS)
        if not watch.next_email(delay):
            break
        case = get_case(profile.conn, listed.id)
        settings, jurisdiction = profile.settings(), jurisdiction_of(profile)
        if case.status is not Status.QUEUED or deliveries.find(profile.conn, case.id):
            continue  # skipped, or sent another way, since the list was made
        person, today = profile.person(), clock.local_date(jurisdiction.tz)

        # Autopilot's idea, not the person's, goes only while it is on (and not put off).
        by_autopilot = hold_for_approval and autopilot.queued_it(profile, case)

        def may_go(its_own: bool = by_autopilot, today: date = today) -> bool:
            on = autopilot.sends_letters(profile.settings(), today) and not watch.autopilot_off()
            return on or not its_own

        def room(law: Jurisdiction = jurisdiction) -> bool:
            used = sent_today(profile, law) + len(report.failed)
            return used < profile.settings().daily_send_limit

        def went(now: Case, law: Jurisdiction = jurisdiction) -> Case:
            now = mark_sent(profile, now, law, actor="stealth")
            if on_sent is not None:
                on_sent(now)
            return now

        if not may_go():
            continue
        if _account(profile) != account:
            break  # the connection in hand belongs to the mailbox they used before
        if not room():
            report.held_back += len(todays) - number
            break
        try:
            assert case.contact
            message = request_message(
                person,
                account,
                jurisdiction,
                contact=case.contact,
                tier=case.tier,
                ref=case.ref,
                today=today,
                details=_details(profile, case.broker_id, brokers.get(case.broker_id), case.tier),
                listing=case.custom_url,
            )
            watch.sent()
            case = send_once(
                profile,
                case,
                message,
                transport,
                kind="request",
                what="request",
                actor="stealth",
                went=went,
                may_go=lambda may=may_go: watch.carry_on() and may(),  # type: ignore[misc]
                room=room,
            )
        except (MovedOnError, deliveries.AlreadyGoingError, deliveries.CalledOffError):
            continue  # somebody else got to it first, or Autopilot is off since the last look
        except deliveries.DayFullError:
            report.held_back += len(todays) - number
            break
        except MailSendError as exc:
            # One bad address must not stop the rest. Sign-in or network failures still propagate,
            # because they would fail every message after this one too.
            events.append(profile.conn, "send_failed", case_id=case.id, reason=exc.message)
            report.failed.append(case.broker_name)
            continue
        except (MailAuthError, MailConnectionError):
            raise
        except Exception as exc:
            keep_to(exc, "a letter couldn't be written")
            report.failed.append(case.broker_name)
            continue
        report.sent.append(case.broker_name)
    return report


# Approval -----------------------------------------------------------------------------------


def drafts_waiting(profile: Profile) -> list[Case]:
    """Letters ready to go that the person hasn't approved yet."""
    return [c for c in all_cases(profile.conn) if c.status is Status.DRAFT]


def approve(
    profile: Profile,
    broker_ids: list[str],
    *,
    actor: str = "you",
    reason: str = "approved by you",
) -> list[Case]:
    """Let drafts be sent. They join the queue, which still respects the daily limit.

    A letter the person unticked on the approve page is left as it is, whoever asks: Autopilot,
    the command line, or a page that was open before they unticked it. It goes only once they
    have ticked it again (`hold_back`). What is held is read in the same step that lets each
    letter go, so a tick taken off a moment before counts."""
    approved = []
    for broker_id in broker_ids:
        with one_step(profile.conn):
            case = find_case(profile.conn, broker_id)
            if case.status is not Status.DRAFT:
                raise ProfileError(f"The letter to {case.broker_name} isn't waiting for approval.")
            if case.broker_id in profile.settings().held_back:
                continue
            try:
                case = transition(profile.conn, case, Status.QUEUED, actor=actor, reason=reason)
            except MovedOnError:
                if actor == "you":
                    raise
                continue  # the person dealt with it this instant: that stands
            approved.append(case)
    return approved


def hold_back(profile: Profile, broker_id: str, held: bool) -> None:
    """The person took the tick off a letter that waits for their OK, or put it back.

    An unticked letter stays unticked on the approve page, and nothing approves it (`approve`),
    until they tick it again. Only a letter that is waiting can be held: any other is forgotten
    here, and a new letter to a company always starts ticked (`state._not_held`)."""
    with one_step(profile.conn):  # read and written as one, whatever else is saving a tick
        waiting = {case.broker_id for case in drafts_waiting(profile)}
        before = profile.settings().held_back
        after = [each for each in before if each in waiting and each != broker_id]
        if held and broker_id in waiting:
            after.append(broker_id)
        if after != before:
            profile.save_settings(held_back=after)


def _details(profile: Profile, broker_id: str, broker: Broker | None, tier: str) -> allowed.Details:
    """Every letter's details are chosen here, so one rule can't be skipped by another path."""
    return _details_given(custom.minimal_details(profile, broker_id), broker, tier)


def _details_given(minimal: bool, broker: Broker | None, tier: str) -> allowed.Details:
    if minimal:
        return allowed.NAME_EMAIL  # Stealth wrote to them by itself: the least it can send
    return allowed.for_broker(broker, tier)


def details_for(
    profile: Profile, case: Case, brokers: dict[str, Broker] | None = None
) -> allowed.Details:
    """The details letters to this case's company may carry: its category's minimum."""
    known = custom.with_custom(profile, load_registry() if brokers is None else brokers)
    return _details(profile, case.broker_id, known.get(case.broker_id), case.tier)


def draft_letter(profile: Profile, case: Case) -> EmailMessage:
    """The letter a case would send today, for the person to read before approving it."""
    return draft_letters(profile, [case])[0]


def draft_letters(profile: Profile, cases: list[Case]) -> list[EmailMessage]:
    """The letter each case would send today. What they share is looked up once."""
    if not cases:
        return []
    person, account, jurisdiction = profile.person(), _account(profile), jurisdiction_of(profile)
    today = clock.local_date(jurisdiction.tz)
    known = custom.with_custom(profile, load_registry())
    by_itself = {company.id for company in custom.sent_automatically(profile)}
    letters = []
    for case in cases:
        if not case.contact:
            raise ProfileError(f"Stealth has no email address for {case.broker_name}.")
        letters.append(
            request_message(
                person,
                account,
                jurisdiction,
                contact=case.contact,
                tier=case.tier,
                ref=case.ref,
                today=today,
                details=_details_given(
                    case.broker_id in by_itself, known.get(case.broker_id), case.tier
                ),
                listing=case.custom_url,
            )
        )
    return letters


# Decisions the person makes -----------------------------------------------------------------


OUTCOMES = {
    "removed": Status.REMOVED,
    "no_data": Status.NO_DATA,
    "cant_find": Status.CANT_FIND,
    "refused": Status.REFUSED,
    "id_requested": Status.ID_REQUESTED,
    "extended": Status.EXTENDED,
    "escalated": Status.ESCALATED,
}


def confirm(profile: Profile, broker: str, outcome: str, *, message: int | None = None) -> Case:
    """Record what a reply meant, as the person read it. `message`: the email with the link
    they used, for "link_confirmed"."""
    case = find_case(profile.conn, broker)
    if outcome == "info_supplied":
        return _clock_restarted(profile, case, jurisdiction_of(profile))
    if outcome == "link_confirmed":
        return link_confirmed(profile, case, message)
    if case.status is Status.BOUNCED and case.id in waiting.later_replies(profile.conn):
        with one_step(profile.conn):  # it says something, so the letter it answers arrived
            return _said(profile, arrived_after_all(profile, case, actor="you"), outcome)
    return _said(profile, case, outcome)


def arrived_after_all(profile: Profile, case: Case, *, actor: str = "stealth") -> Case:
    """The company answered the letter that was said not to have reached it: the case is waiting
    for a reply again, with the deadline it had."""
    with one_step(profile.conn):
        profile.conn.execute(
            "DELETE FROM broker_contact_flag WHERE broker_id = ?", (case.broker_id,)
        )
        reason = "they answered, so your letter arrived"
        return transition(profile.conn, case, Status.SENT, actor=actor, reason=reason)


def _said(profile: Profile, case: Case, outcome: str) -> Case:
    if outcome not in OUTCOMES:
        choices = ", ".join([*OUTCOMES, "info_supplied", "link_confirmed"])
        raise ProfileError(f"Unknown outcome '{outcome}'.", hint=f"Choose from: {choices}.")
    return apply_outcome(profile, case, outcome, actor="you")


def apply_outcome(
    profile: Profile, case: Case, outcome: str, *, actor: str, reason: str = "confirmed"
) -> Case:
    """Move a case to what a reply meant. `actor` is "you", or "stealth" for a clear reply."""
    jurisdiction = jurisdiction_of(profile)
    settings = profile.settings()
    conn = profile.conn

    target = OUTCOMES[outcome]
    if target is Status.REFUSED and case.complaint_on:
        # They have refused after a formal complaint, so there's nothing left to wait for.
        return transition(
            conn, case, Status.ICO_READY, actor=actor, reason="refused after complaint"
        )
    if target in (Status.REMOVED, Status.NO_DATA):
        assert case.last_request_on
        return transition(
            conn,
            case,
            target,
            actor=actor,
            reason=reason,
            next_action_on=deadlines.resend_on(case.last_request_on, case.category, settings),
        )
    if target is Status.CANT_FIND:
        return transition(
            conn,
            case,
            target,
            actor=actor,
            reason=reason,
            deadline_on=None,
            next_action_on=None,
            more_time_until=None,
        )
    if target is Status.ID_REQUESTED:
        # Art 12A: the period runs from when the company gets what it reasonably asked for.
        return transition(
            conn,
            case,
            target,
            actor=actor,
            reason="clock stopped until ID is supplied",
            deadline_on=None,
            next_action_on=None,
        )
    if target is Status.EXTENDED:
        assert case.relevant_time
        deadline = deadlines.extended_deadline(case.relevant_time, jurisdiction)
        return transition(
            conn,
            case,
            target,
            actor=actor,
            reason="company took its extension",
            deadline_on=deadline,
            next_action_on=deadline,
        )
    return transition(conn, case, target, actor=actor, reason=reason, next_action_on=None)


def _clock_restarted(
    profile: Profile,
    case: Case,
    jurisdiction: Jurisdiction,
    *,
    reason: str = "ID supplied",
    actor: str = "you",
    on: date | None = None,
) -> Case:
    today = on or clock.local_date(jurisdiction.tz)
    deadline = deadlines.response_deadline(today, jurisdiction)
    return transition(
        profile.conn,
        case,
        Status.SENT,
        actor=actor,
        reason=f"{reason}, clock restarted, reply due {deadline.isoformat()}",
        relevant_time=today,
        deadline_on=deadline,
        next_action_on=deadline,
    )


def form_done(profile: Profile, broker: str, on: date | None = None) -> Case:
    """The person submitted a broker's web form, so its legal clock starts: today, or `on` the
    day they sent it, if they're recording it later."""
    case = find_case(profile.conn, broker)
    if case.status is not Status.AWAITING_FORM:
        raise ProfileError(f"{case.broker_name} isn't waiting for a web form.")
    jurisdiction = jurisdiction_of(profile)
    today = clock.local_date(jurisdiction.tz)
    if on is not None and on > today:
        raise ProfileError("That date is in the future.", hint="Use the day you sent the form.")
    if on is not None and on < today - timedelta(days=366):
        raise ProfileError(
            "That's more than a year ago.", hint="Check the date, or send the form again."
        )
    return mark_sent(profile, case, jurisdiction, actor="you", on=None if on == today else on)


def add_note(profile: Profile, case: Case, note: str) -> None:
    """Something the person wants kept in the case's history, such as what they found."""
    text = " ".join(note.split())
    if text:
        events.append(profile.conn, "note", case_id=case.id, actor="you", reason=text)


def skip(profile: Profile, broker: str) -> Case:
    case = find_case(profile.conn, broker)
    with one_step(profile.conn):  # or an email could be noted as going between the two
        if deliveries.find(profile.conn, case.id) is not None:
            raise deliveries.AlreadyGoingError(case)
        return transition(profile.conn, case, Status.SKIPPED, actor="you", reason="skipped by you")


# Complaints ---------------------------------------------------------------------------------


NO_REPLY = "The time limit has passed and I have not received a substantive response."
REFUSED = "You have refused my request, and I do not accept your reasons for doing so."


class ComplaintNotDueError(ProfileError):
    """The case, as it stands now, can't take a complaint: one has gone, or it's settled."""


def why_no_complaint(
    profile: Profile, case: Case, today: date, mail: waiting.Mail | None = None
) -> ComplaintNotDueError | None:
    """Why a formal complaint can't go to this company as things stand, or None if it can.

    The one answer for the page's button, its route and its job, the daily check and the CLI."""
    name = case.broker_name
    if case.status is Status.COMPLAINT_SENT:
        return ComplaintNotDueError(
            f"A formal complaint has already been sent to {name}.",
            hint="Nothing more was sent. They have until the date on the company's page to answer.",
        )
    if waiting.unsure_bounce(profile.conn, case, mail) is not None:
        return ComplaintNotDueError(
            f"An email says your letter to {name} didn't arrive. Nothing was sent.",
            hint="Say whether that's right first, under Needs you.",
        )
    if case.can_complain(today):
        from stealth.inbox import stuck  # it uses this module

        if case.id not in stuck.companies(profile):
            return None
        return ComplaintNotDueError(
            f"Stealth couldn't read an email that may be from {name}. Nothing was sent.",
            hint="Look for it in your mailbox first, then say so under Needs you.",
        )
    if not case.contact:
        return ComplaintNotDueError(
            f"Stealth has no email address for {name}.",
            hint="Use the contact details on the company's own privacy page.",
        )
    if Status.COMPLAINT_SENT not in TRANSITIONS[case.status]:
        return ComplaintNotDueError(
            f"{name} isn't waiting on a complaint: nothing was sent.",
            hint="Open the company's page to see where it stands now.",
        )
    if case.complained:
        # It has answered, been given more time or been chased since, and may be late again.
        # It still gets one formal complaint in a round: after that comes the regulator.
        return _already_complained(case, jurisdiction_of(profile))
    if case.status is Status.ID_REQUESTED:
        return ComplaintNotDueError(
            f"{name} has asked for ID or more details, so nothing was sent.",
            hint="Answer them first, or say what else they told you.",
        )
    if case.status is Status.NEEDS_YOU and not waiting.replies(profile.conn, case, mail):
        return ComplaintNotDueError(
            f"{name} is waiting for you, so nothing was sent.",
            hint="Open the company's page and say what they told you.",
        )
    if case.status in (Status.REPLIED, Status.NEEDS_YOU):
        # The complaint would say that they never answered, over a reply nobody has read.
        return ComplaintNotDueError(
            f"{name} has replied, so nothing was sent.",
            hint="Read their reply first, and say what it means.",
        )
    if case.more_time_until and case.too_soon_to_complain(today):
        until = format_date(case.more_time_until)
        hint = f"You confirmed your request with their link: they have until {until} to act on it."
    elif case.reply_by:
        hint = f"They have until {format_date(case.reply_by)} to answer."
    else:
        hint = "They still have time to answer."
    return ComplaintNotDueError(
        f"It's too soon to complain to {name}. Nothing was sent.", hint=hint
    )


def send_complaint(
    profile: Profile,
    case: Case,
    transport: Transport,
    *,
    grievance: str = NO_REPLY,
    actor: str = "stealth",
    may_go: MayGo | None = None,
    room: Callable[[], bool] | None = None,
    on_sent: Callable[[Case], None] | None = None,
) -> Case:
    """Send the company a formal complaint, once.

    The case is read again first: whoever asked may hold it as it was a moment ago (a second
    press of the button, another window, a retry), and a complaint already sent must not go
    again. Nothing is sent unless the case, as it stands now, can take a complaint. `on_sent` is
    told in the step that records that it went.
    """
    case = find_case(profile.conn, case.broker_id)
    if case.status is Status.REFUSED:
        grievance = REFUSED  # never "you didn't reply" to a company that did, and refused
    from stealth.inbox import reread  # it uses this module

    if reread.check_filed(profile, case):
        raise ComplaintNotDueError(
            f"An earlier reply from {case.broker_name} may ask you for something. Nothing was "
            "sent.",
            hint="Read it first: it's under Needs you.",
        )
    jurisdiction = jurisdiction_of(profile)
    refusal = why_no_complaint(profile, case, clock.local_date(jurisdiction.tz))
    if refusal is not None:
        raise refusal
    person, account = profile.person(), _account(profile)
    message = complaint_message(
        person, account, jurisdiction, case, grievance=grievance, details=details_for(profile, case)
    )

    def went(now: Case) -> Case:
        now = complained(profile, now, was=case.status, actor=actor)
        if on_sent is not None:
            on_sent(now)
        return now

    try:
        return send_once(
            profile,
            case,
            message,
            transport,
            kind="complaint",
            what=deliveries.COMPLAINT,
            actor=actor,
            went=went,
            may_go=may_go,
            room=room,
        )
    except deliveries.AlreadyGoingError:
        now = find_case(profile.conn, case.broker_id)
        if now.complaint_on or now.status is Status.COMPLAINT_SENT:  # a second press, say
            raise _already_complained(now, jurisdiction) from None
        raise


def complained(
    profile: Profile, case: Case, *, was: Status, actor: str, on: date | None = None
) -> Case:
    """This round's one formal complaint has gone, today or `on` an earlier day, from a case
    that was at `was`. If the case has been dealt with another way since, only that is noted."""
    day = on or clock.local_date(jurisdiction_of(profile).tz)
    if case.status is not was:
        profile.conn.execute(
            "UPDATE cases SET complaint_on = ? WHERE id = ? AND complaint_on IS NULL",
            (day.isoformat(), case.id),
        )
        return get_case(profile.conn, case.id)
    return transition(
        profile.conn,
        case,
        Status.COMPLAINT_SENT,
        actor=actor,
        reason="formal complaint sent",
        complaint_on=day,
        next_action_on=deadlines.ico_ready_on(day, profile.settings()),
    )


def _already_complained(case: Case, jurisdiction: Jurisdiction) -> ComplaintNotDueError:
    on = f", on {format_date(case.complaint_on)}" if case.complaint_on else ""
    return ComplaintNotDueError(
        f"A formal complaint has already been sent to {case.broker_name}{on}.",
        hint="Nothing more was sent. A company gets one formal complaint for each request. "
        f"If it still isn't put right, the next step is {jurisdiction.regulator_short}.",
    )


def draft_ico_complaint(profile: Profile, broker: str) -> Path:
    """Write a complaint for the person to send the regulator (the ICO in the UK) themselves."""
    case = find_case(profile.conn, broker)
    jurisdiction = jurisdiction_of(profile)
    if case.status not in (Status.ICO_READY, Status.ESCALATED):
        wait = ""
        if case.status is Status.COMPLAINT_SENT and case.next_action_on:
            wait = f" It will be ready on {format_date(case.next_action_on)}."
        raise ProfileError(
            f"{case.broker_name} isn't ready for a complaint to "
            f"{jurisdiction.regulator_short} yet.{wait}",
            hint=f"{jurisdiction.regulator_short[0].upper()}{jurisdiction.regulator_short[1:]} "
            "expects a company to have had the chance to answer a complaint first.",
        )
    assert case.last_request_on
    person, account = profile.person(), _account(profile)
    request_date = format_date(case.last_request_on)
    complaint_date = format_date(case.complaint_on) if case.complaint_on else "(not sent)"
    letter = render(
        jurisdiction,
        "regulator",
        person_name=person.display_name,
        contact_email=account.address,
        broker_name=case.broker_name,
        broker_domain=case.broker_domain,
        ref=case.ref,
        request_date=request_date,
        # No date while the clock is stopped: the company asked for ID or more details and
        # no new deadline has been set since. The letter then leaves the sentence out.
        deadline=format_date(case.deadline_on) if case.deadline_on else "",
        complaint_date=complaint_date,
        outcome=(
            _no_deadline(profile, case)
            if case.deadline_on is None
            else "The organisation refused my request."
            if _was_refused(profile, case)
            # Given more time after the complaint (an extension, or details it asked for),
            # and late again: the date above is the later one, so say how that can be.
            else "That date was set after my formal complaint below, when the organisation "
            "was given more time to answer. I still did not receive a substantive response "
            "by it."
            if _more_time_after_complaint(profile, case)
            else "I later confirmed the request with the link the organisation had emailed, and "
            f"gave it until {format_date(case.more_time_until)} to act on it. I did not receive a "
            "substantive response by then."
            if case.more_time_until and case.deadline_on and case.more_time_until > case.deadline_on
            else "I did not receive a substantive response by that date."
        ),
        complaint_outcome=(
            "The organisation refused to put this right."
            if _was_refused(profile, case)
            else "I have not received a satisfactory response to my complaint."
        ),
        timeline=_timeline(profile, case, jurisdiction),
        sign_off=person.display_name,
    )
    path = ensure_private_dir(profile.evidence / case.broker_id) / "ico-complaint-draft.txt"
    path.write_text(f"{letter.subject}\n\n{letter.body}", encoding="utf-8")
    events.append(profile.conn, "ico_complaint_drafted", case_id=case.id)
    return path


def _no_deadline(profile: Profile, case: Case) -> str:
    """What happened, for a case with no deadline: only asking for ID takes one away."""
    asked = any(
        e["type"] == "status_changed" and e["payload"].get("after") == Status.ID_REQUESTED.value
        for e in events.for_case(profile.conn, case.id)
    )
    refused = _was_refused(profile, case)
    if asked and refused:
        return "The organisation asked me for ID or more details, and then refused my request."
    if refused:
        return "The organisation refused my request."
    if asked:
        return (
            "The organisation asked me for ID or more details. I have not received a substantive "
            "response."
        )
    return "I have not received a substantive response."


def _more_time_after_complaint(profile: Profile, case: Case) -> bool:
    """Whether the deadline on the case was set after this round's complaint: the company
    took its extension, or its clock was started again, on or after that day. Going by the
    record of it, not by the dates alone: a complaint can be sent before a deadline has passed."""
    if not (case.complaint_on and case.deadline_on and case.deadline_on > case.complaint_on):
        return False
    return any(
        e["type"] == "status_changed"
        and (
            e["payload"].get("after") == Status.EXTENDED.value
            or "clock restarted" in e["payload"].get("reason", "")
        )
        and date.fromisoformat(str(e["at"])[:10]) >= case.complaint_on
        for e in events.for_case(profile.conn, case.id)
    )


def _was_refused(profile: Profile, case: Case) -> bool:
    return any(
        e["payload"].get("reason") == "refused after complaint"
        or e["payload"].get("after") == Status.REFUSED.value
        for e in events.for_case(profile.conn, case.id)
        if e["type"] == "status_changed"
    )


def _timeline(profile: Profile, case: Case, jurisdiction: Jurisdiction) -> list[str]:
    rows = profile.conn.execute(
        "SELECT direction, kind, occurred_at, subject FROM message WHERE case_id = ? ORDER BY id",
        (case.id,),
    )
    labels = {
        ("out", "request"): "Erasure request sent",
        ("out", "complaint"): "Formal complaint sent",
        ("in", "reply"): "Reply received",
        ("in", "bounce"): "Email bounced",
        ("in", "unmatched_bounce"): "Email saying the letter didn't arrive (not confirmed)",
    }
    lines = []
    for row in rows:
        day = clock.to_local_date(datetime.fromisoformat(row["occurred_at"]), jurisdiction.tz)
        label = labels.get((row["direction"], row["kind"]), row["kind"])
        lines.append(f"{format_date(day)}: {label}")
    return lines
