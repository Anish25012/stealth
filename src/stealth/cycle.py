"""One full pass: replies, then follow-ups, then new and repeat requests.

The order matters. Reading replies first means nobody gets a complaint for a letter they answered
yesterday.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from email.message import EmailMessage
from pathlib import Path

import sqlcipher3

from stealth import addresses, autopilot, emails, followups, reach, relevance, senders, unsure
from stealth.cases import deadlines, deliveries, engine, waiting
from stealth.cases.engine import NO_REPLY, Sleep, jurisdiction_of
from stealth.cases.state import (
    Case,
    MovedOnError,
    Status,
    all_cases,
    find_case,
    get_case,
    transition,
)
from stealth.core import clock
from stealth.core.errors import MailSendError, StealthError
from stealth.core.watch import READING, SEND_SECONDS, SENDING, Stopped, Watch
from stealth.custom import store as custom
from stealth.forms import flow
from stealth.forms.window import FormWindow
from stealth.guard import AUTOPILOT_OFF, Guard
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
    may_have_gone: list[str] = field(default_factory=list)  # nobody can say: the person is asked
    stopped: str | None = None  # why it ended before doing everything, in words to show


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
    going = {d.case_id for d in deliveries.under_way(profile.conn)}  # or may have gone
    due = [
        c
        for c in all_cases(profile.conn)
        if _complaint_due(c, today)
        and c.contact
        and c.id not in going
        and waiting.unsure_bounce(profile.conn, c) is None  # the letter may never have arrived
    ]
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
    for listed in all_cases(conn):
        case = get_case(conn, listed.id)
        if waiting.unsure_bounce(conn, case) is not None:
            continue  # its letter may never have arrived: the person says first
        with contextlib.suppress(MovedOnError):  # dealt with this instant: that stands
            _update_state(profile, case, brokers, report, today, settings, hold=hold)


def _update_state(
    profile: Profile,
    case: Case,
    brokers: dict[str, Broker],
    report: CycleReport,
    today: date,
    settings: Settings,
    *,
    hold: bool,
) -> None:
    conn = profile.conn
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


def _still_due(profile: Profile, case: Case, on_autopilot: bool) -> bool:
    if case.status is Status.REFUSED:  # only Autopilot complains about a refusal by itself
        return on_autopilot and not case.complained
    if waiting.unsure_bounce(profile.conn, case) is not None:
        return False
    return _complaint_due(case, clock.local_date(jurisdiction_of(profile).tz))


def _send_complaints(
    profile: Profile, transport: Transport, watch: Guard, report: CycleReport, on_autopilot: bool
) -> None:
    """Complaints for missed deadlines: sent only if the person turned that on.

    Otherwise they wait for the person's OK (`stealth complain`, or the button in the app).
    `on_autopilot` is how the check began: switched on part-way, it starts at the next one.
    """

    def automatic(settings: Settings) -> bool:
        if on_autopilot:
            return autopilot.complaints_automatic(settings)
        return settings.auto_complaints

    jurisdiction = jurisdiction_of(profile)
    settings = profile.settings()
    due = complaints_awaiting_approval(profile)
    if not automatic(settings):
        report.complaints_waiting = [c.broker_name for c in due]
        return
    if on_autopilot:
        # A refusal gets the same formal complaint, with the refusal as the grievance.
        refused = [
            c
            for c in all_cases(profile.conn)
            if c.status is Status.REFUSED
            and c.contact
            and not c.complained
            and deliveries.find(profile.conn, c.id) is None
        ]
        due = refused + due
    remaining = max(0, settings.daily_send_limit - engine.sent_today(profile, jurisdiction))
    report.complaints_held = max(0, len(due) - remaining)
    failed = 0

    def has_room() -> bool:
        used = engine.sent_today(profile, jurisdiction) + failed
        return used < profile.settings().daily_send_limit

    todays = due[:remaining]
    for number, listed in enumerate(todays):
        delay = settings.send_delay_seconds
        watch.progress(number, len(todays), delay + SEND_SECONDS)
        if not watch.next_email(delay):
            return
        # The person may have changed the setting, or dealt with the company, meanwhile.
        settings = profile.settings()
        if not automatic(settings):
            report.complaints_waiting = [
                c.broker_name for c in complaints_awaiting_approval(profile)
            ]
            report.complaints_held = 0
            return
        case = find_case(profile.conn, listed.broker_id)  # as it stands now, as the engine reads it
        if (
            not _still_due(profile, case, on_autopilot)
            or deliveries.find(profile.conn, case.id) is not None
        ):
            continue
        if not has_room():
            report.complaints_held += len(todays) - number
            return
        watch.sent()
        grievance = engine.REFUSED if case.status is Status.REFUSED else NO_REPLY
        actor = autopilot.ACTOR if on_autopilot else "stealth"

        def on_sent(case: Case, grievance: str = grievance) -> None:
            if on_autopilot:
                refused = grievance == engine.REFUSED
                why = "they refused" if refused else "no reply by the deadline"
                autopilot.record(profile, case, "complaint", why)

        try:
            engine.send_complaint(
                profile,
                case,
                transport,
                grievance=grievance,
                actor=actor,
                may_go=lambda: watch.carry_on() and automatic(profile.settings()),
                room=has_room,
                on_sent=on_sent,
            )
        except deliveries.DayFullError:
            report.complaints_held += len(todays) - number
            return
        except MailSendError:
            failed += 1
            report.complaints_held += 1
            continue
        except (
            engine.ComplaintNotDueError,
            deliveries.AlreadyGoingError,
            deliveries.CalledOffError,
        ):
            continue  # it changed since the list was made (sent or settled elsewhere): move on
        report.complaints.append(case.broker_name)


MailFor = Callable[[Profile, MailAccount], tuple[Transport, Mailbox]]


def _extra_mail(
    profile: Profile,
    brokers: dict[str, Broker],
    mail_for: MailFor,
    watch: Guard,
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
                profile,
                mailbox,
                brokers,
                own=account.address,
                follow_links=automatic,
                watch=watch,
            )
        except Stopped:
            raise
        except StealthError:
            report.extra_mailboxes_failed += 1
            continue
        working.append(account.address.lower())
        report.inbox.replies.extend(inbox.replies)
        report.inbox.bounces.extend(inbox.bounces)
        report.inbox.doubtful.extend(inbox.doubtful)
        report.inbox.repeated.extend(inbox.repeated)
        report.inbox.unmatched += inbox.unmatched
        report.inbox.unreadable += inbox.unreadable
        report.inbox.unfinished += inbox.unfinished
        report.inbox.resolved.extend(inbox.resolved)
        report.inbox.acknowledged.extend(inbox.acknowledged)
        report.inbox.verified.extend(inbox.verified)
    if not working or not watch.carry_on():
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
    if profile.conn.execute("SELECT 1 FROM sender_request WHERE state = 'queued'").fetchone():
        watch.say(SENDING)
    sent, failed, waiting = senders.send_queued(
        profile, lambda a: mail_for(profile, a)[0], watch.pause, watch
    )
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
    watch: Watch | None = None,
) -> CycleReport:
    """A live cycle. See `engine.send_requests` for what `hold_for_approval` changes.

    With `lookups` (the desktop app), Autopilot also finds new addresses by itself: see
    `addresses`. Without them, bounces and named controllers wait for the person.

    With `watch` (the desktop app too), it says what it is doing, lets the person's own changes
    in between emails, and waits the way the app does, not with `sleep`. If Autopilot is
    switched off part-way, nothing more is sent, of any kind: what Autopilot had lined up goes
    back to the person, what the person approved goes at the next check, and
    `CycleReport.stopped` says so.
    """
    report = CycleReport()
    watch = watch or Watch(sleep)
    if profile.autopilot_held_off():  # switched off, and the saving of it was held up
        with contextlib.suppress(sqlcipher3.OperationalError):  # still held up: off all the same
            profile.settle_autopilot_off()
    on_autopilot = autopilot.is_on(profile.settings()) and not watch.autopilot_off()
    if not on_autopilot:
        autopilot.stand_down(profile)
    guard = Guard(watch, profile, on_autopilot=on_autopilot)
    guard.say(READING)
    already = {case.id for case in unsure.everywhere(profile)}
    _run(
        profile,
        custom.with_custom(profile, brokers),
        transport,
        mailbox,
        guard,
        report,
        on_autopilot=on_autopilot,
        hold_for_approval=hold_for_approval,
        make_window=make_window,
        lookups=lookups,
        mail_for=mail_for,
    )
    report.may_have_gone = [
        case.broker_name for case in unsure.everywhere(profile) if case.id not in already
    ]
    if guard.stopped:
        report.stopped = guard.stopped
        if guard.stopped == AUTOPILOT_OFF:
            _forget_unsent(report, autopilot.stand_down(profile))
    return report


def _forget_unsent(report: CycleReport, held: list[str]) -> None:
    """Letters lined up earlier in this check didn't go after all, so they aren't reported."""
    for names in (report.addresses.readdressed, report.addresses.redirected, report.reach.switched):
        names[:] = [name for name in names if name not in held]


def _run(
    profile: Profile,
    brokers: dict[str, Broker],
    transport: Transport,
    mailbox: Mailbox,
    watch: Guard,
    report: CycleReport,
    *,
    on_autopilot: bool,
    hold_for_approval: bool,
    make_window: Callable[[], FormWindow] | None,
    lookups: addresses.Lookups | None,
    mail_for: MailFor,
) -> None:
    """The steps of a cycle, in order. Each may find it has been told to stop."""
    report.inbox = process_inbox(profile, mailbox, brokers, follow_links=on_autopilot, watch=watch)
    if not watch.carry_on():
        return
    _extra_mail(profile, brokers, mail_for, watch, report, on_autopilot)
    if not watch.carry_on():
        return
    watch.say(SENDING)
    if on_autopilot:
        report.followups, report.followups_failed = followups.send_due(
            profile, transport, watch.pause, watch
        )
        if lookups is not None:
            report.addresses = addresses.run(profile, brokers, lookups, watch)
            report.reach = reach.run(profile, brokers, lookups, watch)
    sent_extra, failed, waiting = emails.send_queued(profile, transport, watch.pause, watch)
    report.email_followups.extend(sent_extra)
    report.email_followups_failed.extend(failed)
    report.email_followups_waiting += waiting
    if not watch.carry_on():
        return
    _update_states(profile, brokers, report, hold=hold_for_approval)
    _send_complaints(profile, transport, watch, report, on_autopilot)
    if not watch.carry_on():
        return
    batch = _autopilot_batch(profile, brokers) if hold_for_approval and on_autopilot else []
    approved = {case.id for case in batch}

    def on_sent(case: Case) -> None:
        if case.id in approved:
            what = "repeat" if case.round > 1 else "request"
            autopilot.record(profile, case, what, f"sent to {case.contact}")

    report.send = engine.send_requests(
        profile,
        brokers,
        transport,
        sleep=watch.pause,
        hold_for_approval=hold_for_approval,
        watch=watch,
        on_sent=on_sent,
    )
    by_autopilot = {case.broker_name for case in batch}
    report.autopilot_sent = [name for name in report.send.sent if name in by_autopilot]
    if not watch.carry_on():
        return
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
            watch=watch,
        )
        for ids, message in [
            (report.forms.sent, "Form sent to {}."),
            (report.forms.blocked, "{}'s form needs you."),
        ]:
            report.form_lines.extend(
                message.format(find_case(profile.conn, key).broker_name) for key in ids
            )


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
