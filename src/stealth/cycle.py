"""One full pass: replies, then follow-ups, then new and repeat requests.

The order matters. Reading replies first means nobody gets a complaint for a letter they answered
yesterday.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from email.message import EmailMessage
from pathlib import Path

from stealth import addresses, autopilot, emails, followups, reach, relevance, senders
from stealth.cases import deadlines, engine
from stealth.cases.engine import NO_REPLY, Sleep, jurisdiction_of
from stealth.cases.state import Case, Status, all_cases, find_case, transition
from stealth.core import clock
from stealth.core.errors import MailSendError, StealthError
from stealth.custom import store as custom
from stealth.forms import flow
from stealth.forms.window import FormWindow
from stealth.inbox.processor import InboxReport, process_inbox
from stealth.mail.base import Mailbox, Transport
from stealth.profiles.models import MailAccount, Settings
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker


@dataclass
class CycleReport:
    forms: flow.Report = field(default_factory=flow.Report)
    form_lines: list[str] = field(default_factory=list)
    inbox: InboxReport = field(default_factory=InboxReport)
    complaints: list[str] = field(default_factory=list)
    complaints_held: int = 0
    complaints_waiting: list[str] = field(default_factory=list)  # due, waiting for your OK
    autopilot_sent: list[str] = field(default_factory=list)  # requests Autopilot sent
    followups: list[str] = field(default_factory=list)  # Autopilot answered or chased them
    followups_failed: list[str] = field(default_factory=list)
    email_followups: list[str] = field(default_factory=list)
    email_followups_failed: list[str] = field(default_factory=list)
    email_followups_waiting: int = 0
    extra_mailboxes_failed: int = 0  # other addresses' mailboxes that couldn't be opened
    addresses: addresses.Report = field(default_factory=addresses.Report)
    reach: reach.Report = field(default_factory=reach.Report)
    ico_ready: list[str] = field(default_factory=list)
    needs_you: list[str] = field(default_factory=list)
    resends: list[str] = field(default_factory=list)
    send: engine.SendReport = field(default_factory=engine.SendReport)


def _overdue(case: Case, today: date) -> bool:
    return case.deadline_on is not None and case.deadline_on < today


def _late(case: Case, today: date) -> bool:
    return case.status in (Status.SENT, Status.EXTENDED) and _overdue(case, today)


def _complaint_due(case: Case, today: date) -> bool:
    """Late, and not yet complained to in this round: a company gets one formal complaint."""
    return _late(case, today) and not case.complained


def _complaint_has_had_its_time(case: Case, today: date, settings: Settings) -> bool:
    """This round's formal complaint went, the case isn't at "complaint sent", and the
    complaint has had as long as any other: the regulator is next.

    Waiting again and late again (it answered, took more time or was sent what it asked for);
    or still as it was when the complaint went, because Stealth stopped before it could move
    the case: late, or refused."""
    return (
        case.complaint_on is not None
        and (_late(case, today) or case.status is Status.REFUSED)
        and deadlines.ico_ready_on(case.complaint_on, settings) <= today
    )


def complaints_awaiting_approval(profile: Profile) -> list[Case]:
    """Companies past their deadline that a complaint can go to, oldest deadline first."""
    today = clock.local_date(jurisdiction_of(profile).tz)
    due = [c for c in all_cases(profile.conn) if _complaint_due(c, today) and c.contact]
    return sorted(due, key=lambda c: (c.deadline_on or today, c.broker_name))


def _due(case: Case, today: date) -> bool:
    return case.next_action_on is not None and case.next_action_on <= today


def _update_states(
    profile: Profile, brokers: dict[str, Broker], report: CycleReport, *, hold: bool
) -> None:
    """Moves that need no email. With `hold`, letters due again wait for approval as drafts."""
    today = clock.local_date(jurisdiction_of(profile).tz)
    conn = profile.conn
    settings = profile.settings()
    for case in all_cases(conn):
        if case.status is Status.REPLIED and _overdue(case, today):
            # They answered, but nobody has said what it meant. A complaint might be wrong.
            transition(conn, case, Status.NEEDS_YOU, reason="reply needs reading, deadline passed")
            report.needs_you.append(case.broker_name)
        elif _complaint_has_had_its_time(case, today, settings):
            # Never a second formal complaint: the regulator is next, and that is the person's.
            transition(conn, case, Status.ICO_READY, reason="complaint not put right in time")
            report.ico_ready.append(case.broker_name)
        elif _complaint_due(case, today) and not case.contact:
            # A web-form company with no email: only a person can chase it.
            transition(conn, case, Status.NEEDS_YOU, reason="deadline passed, no email address")
            report.needs_you.append(case.broker_name)
        elif case.status is Status.COMPLAINT_SENT and _due(case, today):
            transition(conn, case, Status.ICO_READY, reason="complaint period ended")
            report.ico_ready.append(case.broker_name)
        elif case.status in (Status.REMOVED, Status.NO_DATA) and _due(case, today):
            target = Status.AWAITING_FORM if case.method == "form" else _ready(hold)
            transition(conn, case, target, reason="repeat request due", next_action_on=None)
            report.resends.append(case.broker_name)
        elif case.status is Status.BOUNCED:
            _retry_if_contact_fixed(profile, case, brokers, hold=hold)


def _ready(hold: bool) -> Status:
    return Status.DRAFT if hold else Status.QUEUED


def _retry_if_contact_fixed(
    profile: Profile, case: Case, brokers: dict[str, Broker], *, hold: bool
) -> None:
    """A registry update may have replaced a dead address, which is how fixes reach everyone."""
    broker = brokers.get(case.broker_id)
    if (
        broker
        and broker.email
        and broker.email.lower() != (case.contact or "").lower()
        # Not back to an address that already bounced (after Autopilot found a new one).
        and broker.email.lower() not in addresses.bounced_before(profile, case)
    ):
        transition(
            profile.conn,
            case,
            _ready(hold),
            reason="new contact in broker list",
            contact=broker.email,
        )


def _send_complaints(
    profile: Profile, transport: Transport, sleep: Sleep, report: CycleReport
) -> None:
    """Complaints for missed deadlines: sent only if the person turned that on.

    Otherwise they wait for the person's OK (`stealth complain`, or the button in the app).
    """
    jurisdiction = jurisdiction_of(profile)
    settings = profile.settings()
    due = complaints_awaiting_approval(profile)
    if not autopilot.complaints_automatic(settings):
        report.complaints_waiting = [c.broker_name for c in due]
        return
    on_autopilot = autopilot.is_on(settings)
    if on_autopilot:
        # A refusal gets the same formal complaint, with the refusal as the grievance.
        refused = [
            c
            for c in all_cases(profile.conn)
            if c.status is Status.REFUSED and c.contact and not c.complained
        ]
        due = refused + due
    remaining = max(0, settings.daily_send_limit - engine.sent_today(profile, jurisdiction))
    report.complaints_held = max(0, len(due) - remaining)
    for index, case in enumerate(due[:remaining]):
        if index:
            sleep(settings.send_delay_seconds)
        case = find_case(profile.conn, case.broker_id)  # as it stands now, as the engine reads it
        grievance = engine.REFUSED if case.status is Status.REFUSED else NO_REPLY
        actor = autopilot.ACTOR if on_autopilot else "stealth"
        try:
            sent = engine.send_complaint(profile, case, transport, grievance=grievance, actor=actor)
        except MailSendError:
            report.complaints_held += 1
            continue
        except engine.ComplaintNotDueError:
            continue  # it changed since the list was made (sent or settled elsewhere): move on
        report.complaints.append(case.broker_name)
        if on_autopilot:
            reason = "they refused" if grievance == engine.REFUSED else "no reply by the deadline"
            autopilot.record(profile, sent, "complaint", reason)


MailFor = Callable[[Profile, MailAccount], tuple[Transport, Mailbox]]


def _extra_mail(
    profile: Profile,
    brokers: dict[str, Broker],
    mail_for: MailFor,
    sleep: Sleep,
    report: CycleReport,
    automatic: bool,
) -> None:
    accounts = senders.connected(profile)
    if not accounts:
        return
    working = []
    for account in accounts:
        # A mailbox that can't be opened (a changed app password, say) must not stop the
        # day's work: it is skipped, nothing is sent from it, and the person is told.
        try:
            _, mailbox = mail_for(profile, account)
            inbox = process_inbox(
                profile, mailbox, brokers, own=account.address, follow_links=automatic
            )
        except StealthError:
            report.extra_mailboxes_failed += 1
            continue
        working.append(account.address.lower())
        report.inbox.replies.extend(inbox.replies)
        report.inbox.bounces.extend(inbox.bounces)
        report.inbox.unmatched += inbox.unmatched
        report.inbox.resolved.extend(inbox.resolved)
        report.inbox.acknowledged.extend(inbox.acknowledged)
        report.inbox.verified.extend(inbox.verified)
    if not working:
        return
    if automatic:
        pairs = [
            (item.case.id, a)
            for item in senders.wanted(profile)
            for a in item.connected
            if a.lower() in working
        ]
        if pairs:
            senders.queue(profile, pairs, actor=autopilot.ACTOR)
    sent, failed, waiting = senders.send_queued(profile, lambda a: mail_for(profile, a)[0], sleep)
    report.email_followups.extend(sent)
    report.email_followups_failed.extend(failed)
    report.email_followups_waiting += waiting


def run_cycle(
    profile: Profile,
    brokers: dict[str, Broker],
    transport: Transport,
    mailbox: Mailbox,
    *,
    sleep: Sleep = time.sleep,
    hold_for_approval: bool = False,
    make_window: Callable[[], FormWindow] | None = None,
    lookups: addresses.Lookups | None = None,
    mail_for: MailFor = senders.open_mail,
) -> CycleReport:
    """A live cycle. See `engine.send_requests` for what `hold_for_approval` changes.

    With `lookups` (the desktop app), Autopilot also finds new addresses by itself: see
    `addresses`. Without them, bounces and named controllers wait for the person.
    """
    report = CycleReport()
    brokers = custom.with_custom(profile, brokers)
    on_autopilot = autopilot.is_on(profile.settings())
    report.inbox = process_inbox(profile, mailbox, brokers, follow_links=on_autopilot)
    _extra_mail(profile, brokers, mail_for, sleep, report, on_autopilot)
    if on_autopilot:
        report.followups, report.followups_failed = followups.send_due(profile, transport, sleep)
        if lookups is not None:
            report.addresses = addresses.run(profile, brokers, lookups)
            report.reach = reach.run(profile, brokers, lookups)
    sent_extra, failed, waiting = emails.send_queued(profile, transport, sleep)
    report.email_followups.extend(sent_extra)
    report.email_followups_failed.extend(failed)
    report.email_followups_waiting += waiting
    _update_states(profile, brokers, report, hold=hold_for_approval)
    _send_complaints(profile, transport, sleep, report)
    approved = _autopilot_batch(profile, brokers) if hold_for_approval else []
    report.send = engine.send_requests(
        profile, brokers, transport, sleep=sleep, hold_for_approval=hold_for_approval
    )
    for case in approved:
        sent = find_case(profile.conn, case.broker_id)
        if sent.status is Status.SENT and sent.last_request_on:
            what = "repeat" if sent.round > 1 else "request"
            autopilot.record(profile, sent, what, f"sent to {sent.contact}")
            report.autopilot_sent.append(sent.broker_name)
    settings = profile.settings()
    if flow.mode(settings) == "auto" and make_window is not None:
        report.forms = flow.run(
            profile,
            brokers,
            make_window,
            limit=max(
                0, settings.daily_send_limit - engine.sent_today(profile, jurisdiction_of(profile))
            ),
            skip=lambda case: (
                case.broker_id in brokers
                and relevance.unlikely(profile, case, brokers[case.broker_id])
            ),
        )
        for ids, message in [
            (report.forms.sent, "Form sent to {}."),
            (report.forms.blocked, "{}'s form needs you."),
        ]:
            report.form_lines.extend(
                message.format(find_case(profile.conn, key).broker_name) for key in ids
            )
    return report


def _autopilot_batch(profile: Profile, brokers: dict[str, Broker]) -> list[Case]:
    """On Autopilot, approve today's batch of core drafts: as many as today's limit has room for.

    Only that many, so turning Autopilot off leaves the rest waiting rather than already queued.
    """
    settings = profile.settings()
    jurisdiction = jurisdiction_of(profile)
    if not autopilot.sends_letters(settings, clock.local_date(jurisdiction.tz)):
        return []  # off, or before the start date the person chose
    engine.open_cases(profile, brokers, hold=True)
    queued = sum(1 for c in all_cases(profile.conn) if c.status is Status.QUEUED)
    room = settings.daily_send_limit - engine.sent_today(profile, jurisdiction) - queued
    drafts = [c for c in engine.drafts_waiting(profile) if autopilot.handles_draft(settings, c)]
    batch = drafts[: max(0, room)]
    engine.approve(
        profile, [c.broker_id for c in batch], actor=autopilot.ACTOR, reason="approved by Autopilot"
    )
    return batch


@dataclass
class CyclePreview:
    would_look_up: list[str] = field(default_factory=list)
    complaints: list[Path] = field(default_factory=list)
    complaints_waiting: list[str] = field(default_factory=list)
    send: engine.SendReport = field(default_factory=engine.SendReport)


def preview_cycle(profile: Profile, brokers: dict[str, Broker]) -> CyclePreview:
    """What a cycle would send, as `.eml` files. Touches no mailbox and no case."""
    jurisdiction = jurisdiction_of(profile)
    person, account = profile.person(), profile.mail_account()
    preview = CyclePreview(send=engine.preview_requests(profile, brokers))
    preview.would_look_up = [case.broker_name for case in reach.due(profile)]
    assert account
    due = complaints_awaiting_approval(profile)
    if not profile.settings().auto_complaints:
        preview.complaints_waiting = [c.broker_name for c in due]
        return preview
    for case in due:
        message: EmailMessage = engine.complaint_message(
            person,
            account,
            jurisdiction,
            case,
            grievance=NO_REPLY,
            details=engine.details_for(profile, case, brokers),
        )
        preview.complaints.append(
            engine.write_dry_run(profile, case.broker_id, message, "complaint")
        )
    return preview
