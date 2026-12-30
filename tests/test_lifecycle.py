"""The whole life of a case, driven by moving the clock against real local mail servers."""

import email
import email.policy
import email.utils
import json
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage

import pytest

from stealth import cycle, unsure
from stealth.cases import engine
from stealth.cases.deliveries import AlreadyGoingError
from stealth.cases.state import Status, all_cases, find_case
from stealth.core import clock
from stealth.core.errors import MayHaveGoneError, ProfileError
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp, bounce_of, reply_to
from stealth.inbox import reread, responses
from stealth.inbox.processor import process_inbox
from stealth.mail.smtp_imap import ImapMailbox, SmtpTransport
from stealth.profiles.models import MailAccount
from stealth_app import views
from tests.helpers import (
    checked_by_gmail,
    email_broker,
    form_broker,
    read_with_gmail,
    registry,
)

START = date(2026, 1, 15)
NO_SLEEP = lambda _s: None  # noqa: E731


def at(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 10, tzinfo=UTC)


def go_to(day: date) -> None:
    clock.set_time(at(day))


class World:
    """A profile wired to local mail servers."""

    def __init__(self, profile, smtp, imap, brokers):
        self.profile, self.smtp, self.imap, self.brokers = profile, smtp, imap, brokers
        account = MailAccount(
            provider="smtp",
            address="test.person@example.org",
            smtp_host="127.0.0.1",
            smtp_port=smtp.port,
            smtp_security="none",
            imap_host="127.0.0.1",
            imap_port=imap.port,
            imap_security="none",
            username="test.person@example.org",
        )
        profile.save_mail_account(account, password="pw")
        # These tests follow the automatic path; complaints that wait are tested at the end.
        profile.save_settings(send_delay_seconds=0, auto_complaints=True)
        self.transport = SmtpTransport(account, "pw")
        self.mailbox = ImapMailbox(account, "pw")

    def cycle(self):
        return cycle.run_cycle(
            self.profile, self.brokers, self.transport, self.mailbox, sleep=NO_SLEEP
        )

    def case(self, broker="acme"):
        return find_case(self.profile.conn, broker)

    def sent_to(self, address):
        return next(d for d in reversed(self.smtp.delivered) if address in d.recipients)

    def reply(self, broker="acme", text="Thanks", day=None):
        address = f"privacy@{broker}.example"
        self.imap.add(reply_to(self.sent_to(address).data, address, text, day=at(day or START)))

    def imap_messages(self):
        return [
            email.message_from_bytes(m.raw, policy=email.policy.default)
            for m in self.imap.state.mail
        ]

    def bodies_to(self, address):
        return [
            d.message.get_body().get_content()
            for d in self.smtp.delivered
            if address in d.recipients
        ]


@pytest.fixture
def world(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        yield World(profile, smtp, imap, registry(email_broker()))


def test_sent_case_starts_the_clock(world):
    world.cycle()
    case = world.case()
    assert case.status is Status.SENT
    assert case.relevant_time == START
    assert case.deadline_on == date(2026, 2, 15)
    assert case.round == 1


def test_nothing_happens_on_the_deadline_day_itself(world):
    world.cycle()
    go_to(date(2026, 2, 15))
    assert world.cycle().complaints == []
    assert world.case().status is Status.SENT


def test_complaint_goes_out_the_day_after_the_deadline(world):
    world.cycle()
    go_to(date(2026, 2, 16))
    assert world.cycle().complaints == ["acme Ltd"]
    case = world.case()
    assert case.status is Status.COMPLAINT_SENT
    assert case.complaint_on == date(2026, 2, 16)
    body = " ".join(world.bodies_to("privacy@acme.example")[-1].split())
    assert "section 164A" in body
    assert "15 January 2026" in body
    assert "within 30 days" in body


def test_ico_ready_after_30_days_not_14(world):
    world.cycle()
    go_to(date(2026, 2, 16))
    world.cycle()
    go_to(date(2026, 3, 2))  # 14 days on
    world.cycle()
    assert world.case().status is Status.COMPLAINT_SENT
    go_to(date(2026, 3, 18))  # 30 days on
    assert world.cycle().ico_ready == ["acme Ltd"]
    assert world.case().status is Status.ICO_READY


def test_ico_days_are_configurable(world):
    world.profile.save_settings(ico_ready_days=14)
    world.cycle()
    go_to(date(2026, 2, 16))
    world.cycle()
    go_to(date(2026, 3, 2))
    world.cycle()
    assert world.case().status is Status.ICO_READY


def test_a_clear_reply_to_our_letter_is_recorded_by_stealth(world):
    world.cycle()
    world.reply(text="Hello,\n\nYour data has been removed from our systems.\n\nThanks")
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.resolved == [("acme Ltd", "They've deleted your data")]
    assert report.replies == []
    case = world.case()
    assert case.status is Status.REMOVED
    assert case.next_action_on is not None  # the repeat request is still scheduled
    actors = world.profile.conn.execute(
        "SELECT actor FROM event WHERE type = 'status_changed' ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert actors == "stealth"


def _unthreaded(sender, text):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "test.person@example.org"
    message["Subject"] = "Your request"
    message["Date"] = email.utils.format_datetime(at(START))
    message["Message-ID"] = email.utils.make_msgid(domain="acme.example")
    message.set_content(text)
    return message.as_bytes()


def test_a_reply_matched_only_by_its_sender_is_never_acted_on(world):
    """Anyone can write "From: privacy@acme.example". Only a person can close the case then."""
    world.cycle()
    world.imap.add(_unthreaded("privacy@acme.example", "Your data has been removed."))
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.replies == ["acme Ltd"] and report.resolved == []
    assert world.case().status is Status.REPLIED
    stored = world.profile.conn.execute(
        "SELECT classification FROM message WHERE direction = 'in'"
    ).fetchone()[0]
    assert json.loads(stored)["kind"] == "removed"  # still offered as Stealth's best guess


def test_an_acknowledgement_is_filed_and_the_clock_keeps_running(world):
    world.cycle()
    world.reply(text="We have received your request and will respond within one month.")
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.acknowledged == ["acme Ltd"] and report.replies == []
    assert world.case().status is Status.SENT
    go_to(date(2026, 2, 16))
    assert world.cycle().complaints == ["acme Ltd"]  # "we got it" isn't an answer


def test_an_unclear_reply_waits_for_a_person(world):
    world.cycle()
    world.reply(text="Done.")
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.replies == ["acme Ltd"]
    assert world.case().status is Status.REPLIED


def test_an_extension_moves_the_deadline(world):
    world.cycle()
    world.reply(text="Due to the complexity of your request we need a further two months.")
    process_inbox(world.profile, world.mailbox, world.brokers)
    case = world.case()
    assert case.status is Status.EXTENDED
    assert case.deadline_on == date(2026, 4, 15)


def test_an_extension_claimed_after_the_deadline_is_not_taken_on_trust(world):
    """A company must say it needs longer within the first month. Saying so after the deadline
    has passed doesn't quietly buy it two more: the person sees the reply and decides."""
    world.cycle()
    go_to(date(2026, 2, 20))  # five days late
    text = "Due to the complexity of your request we need a further two months."
    world.reply(text=text, day=date(2026, 2, 20))
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    case = world.case()
    assert case.status is Status.REPLIED and report.replies == ["acme Ltd"]
    assert case.deadline_on == date(2026, 2, 15)  # not moved


def test_a_late_extension_goes_to_the_person_and_sends_nothing(world):
    world.cycle()
    go_to(date(2026, 2, 20))
    text = "Due to the complexity of your request we need a further two months."
    world.reply(text=text, day=date(2026, 2, 20))
    letters = len(world.smtp.delivered)
    report = world.cycle()
    assert world.case().status is Status.NEEDS_YOU
    assert report.complaints == [] and len(world.smtp.delivered) == letters


def test_an_extension_sent_on_the_last_day_counts(world):
    world.cycle()
    text = "Due to the complexity of your request we need a further two months."
    world.reply(text=text, day=date(2026, 2, 15))
    go_to(date(2026, 2, 15))
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case().status is Status.EXTENDED


def test_an_extension_sent_in_time_counts_even_if_stealth_reads_it_late(world):
    world.cycle()
    text = "Due to the complexity of your request we need a further two months."
    world.reply(text=text, day=date(2026, 2, 10))  # sent inside the month
    go_to(date(2026, 2, 20))  # the computer was off until after the deadline
    process_inbox(world.profile, world.mailbox, world.brokers)
    case = world.case()
    assert case.status is Status.EXTENDED
    assert case.deadline_on == date(2026, 4, 15)


def test_a_request_for_id_stops_the_clock(world):
    world.cycle()
    world.reply(text="Please send a copy of your passport so we can verify your identity.")
    process_inbox(world.profile, world.mailbox, world.brokers)
    case = world.case()
    assert case.status is Status.ID_REQUESTED and case.deadline_on is None


def test_inbox_handles_each_message_once(world):
    world.cycle()
    world.reply()
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert process_inbox(world.profile, world.mailbox, world.brokers).replies == []
    count = world.profile.conn.execute(
        "SELECT count(*) FROM message WHERE direction = 'in'"
    ).fetchone()[0]
    assert count == 1


def test_replied_case_past_deadline_asks_the_person_rather_than_complaining(world):
    world.cycle()
    world.reply()
    go_to(date(2026, 1, 20))
    world.cycle()
    go_to(date(2026, 2, 16))
    report = world.cycle()
    assert report.complaints == []
    assert report.needs_you == ["acme Ltd"]
    assert world.case().status is Status.NEEDS_YOU


def test_a_reply_read_first_prevents_a_complaint(world):
    """The cycle reads mail before complaining, whatever day the reply lands."""
    world.cycle()
    go_to(date(2026, 2, 16))
    world.reply(day=date(2026, 2, 16))
    report = world.cycle()
    assert report.complaints == []
    assert world.case().status is Status.NEEDS_YOU


def test_removed_then_resent_after_interval(world):
    world.cycle()
    world.reply()
    world.cycle()
    assert engine.confirm(world.profile, "acme", "removed").status is Status.REMOVED
    assert world.case().next_action_on == START + timedelta(days=90)
    go_to(START + timedelta(days=89))
    assert world.cycle().resends == []
    go_to(START + timedelta(days=90))
    report = world.cycle()
    assert report.resends == ["acme Ltd"]
    case = world.case()
    assert case.status is Status.SENT
    assert case.round == 2
    assert case.relevant_time == START + timedelta(days=90)


def test_people_search_resends_after_60_days(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        brokers = registry(email_broker("finder", category="people-search"))
        w = World(profile, smtp, imap, brokers)
        w.cycle()
        engine.confirm(profile, "finder", "no_data")
        go_to(START + timedelta(days=60))
        assert w.cycle().resends == ["finder Ltd"]


def test_resend_clears_old_complaint_date(world):
    world.cycle()
    go_to(date(2026, 2, 16))
    world.cycle()
    engine.confirm(world.profile, "acme", "removed")
    go_to(START + timedelta(days=90))
    world.cycle()
    assert world.case().complaint_on is None


def test_id_request_stops_the_clock_and_supplying_it_restarts_it(world):
    """Art 12A: time runs from when the company receives what it reasonably asked for."""
    world.cycle()
    engine.confirm(world.profile, "acme", "id_requested")
    assert world.case().deadline_on is None
    go_to(date(2026, 6, 1))
    assert world.cycle().complaints == []  # no deadline while it's stopped
    case = engine.confirm(world.profile, "acme", "info_supplied")
    assert case.status is Status.SENT
    assert case.relevant_time == date(2026, 6, 1)
    assert case.deadline_on == date(2026, 7, 1)


def test_extension_moves_the_deadline_two_months(world):
    world.cycle()
    case = engine.confirm(world.profile, "acme", "extended")
    assert case.deadline_on == date(2026, 4, 15)
    go_to(date(2026, 4, 15))
    assert world.cycle().complaints == []
    go_to(date(2026, 4, 16))
    assert world.cycle().complaints == ["acme Ltd"]


def test_refusal_after_complaint_is_ico_ready_immediately(world):
    world.cycle()
    engine.confirm(world.profile, "acme", "refused")
    engine.send_complaint(world.profile, world.case(), world.transport, grievance=engine.REFUSED)
    assert "refused" in world.bodies_to("privacy@acme.example")[-1]
    assert engine.confirm(world.profile, "acme", "refused").status is Status.ICO_READY


def test_a_complaint_is_never_sent_twice(world):
    """Asked twice (a double-click, two windows, a retry), the company gets one complaint: the
    case is checked as it stands now, before anything is sent."""
    world.cycle()
    engine.confirm(world.profile, "acme", "refused")
    before = world.case()  # as a second request would have read it, before the first one sent
    engine.send_complaint(world.profile, before, world.transport, grievance=engine.REFUSED)
    sent = len(world.smtp.delivered)
    for stale_or_fresh in (before, world.case()):
        with pytest.raises(ProfileError, match="already"):
            engine.send_complaint(
                world.profile, stale_or_fresh, world.transport, grievance=engine.REFUSED
            )
    assert len(world.smtp.delivered) == sent
    assert world.case().status is Status.COMPLAINT_SENT


# One formal complaint in a round, whatever happens to the case afterwards --------------------


def formal_complaints(world, address="privacy@acme.example"):
    return [b for b in world.bodies_to(address) if "formal complaint under" in " ".join(b.split())]


@pytest.fixture
def complained(world):
    """The letter went, the deadline passed, the formal complaint went, and then they wrote."""
    world.cycle()
    go_to(date(2026, 2, 16))
    assert world.cycle().complaints == ["acme Ltd"]
    go_to(date(2026, 2, 20))
    world.reply("acme", "We are looking into this.", day=date(2026, 2, 20))
    world.cycle()
    assert world.case().status in (Status.REPLIED, Status.NEEDS_YOU)
    return world


@pytest.mark.parametrize("outcome", ["extended", "info_supplied"])
def test_a_case_that_goes_back_to_waiting_after_a_complaint_gets_no_second_one(complained, outcome):
    """The person records that the company took more time, or that they sent what was asked
    for. The case waits again, with a new deadline, and that deadline passes too. The company
    has had its formal complaint this round: the next step is the regulator, not another."""
    world = complained
    first = world.case().complaint_on
    case = engine.confirm(world.profile, "acme", outcome)
    assert case.status in (Status.SENT, Status.EXTENDED) and case.deadline_on > date(2026, 2, 20)
    go_to(case.deadline_on)
    report = world.cycle()
    assert report.complaints == [] and report.complaints_waiting == [] and report.ico_ready == []
    assert world.case().status is case.status  # still within its time
    go_to(case.deadline_on + timedelta(days=1))
    report = world.cycle()
    assert report.complaints == [] and report.complaints_waiting == []
    assert report.ico_ready == ["acme Ltd"]
    assert world.case().status is Status.ICO_READY
    assert world.case().complaint_on == first  # the day it really went
    assert len(formal_complaints(world)) == 1
    go_to(case.deadline_on + timedelta(days=30))
    assert world.cycle().complaints == []
    assert len(formal_complaints(world)) == 1


def test_the_regulator_step_still_waits_for_the_complaint_to_have_had_its_time(complained):
    """A new deadline that passes sooner than the complaint's own time doesn't cut that short."""
    world = complained
    world.profile.save_settings(ico_ready_days=90)
    case = engine.confirm(world.profile, "acme", "info_supplied")
    ready = case.complaint_on + timedelta(days=90)
    assert case.deadline_on < ready
    go_to(case.deadline_on + timedelta(days=1))
    report = world.cycle()
    assert report.complaints == [] and report.ico_ready == []
    assert world.case().status is Status.SENT
    go_to(ready)
    assert world.cycle().ico_ready == ["acme Ltd"]
    assert len(formal_complaints(world)) == 1


def test_a_complaint_already_sent_this_round_cannot_be_sent_again_by_hand(complained):
    """From the app's button or `stealth complain`, in any state the case has reached since."""
    world = complained
    first = world.case().complaint_on
    states = [world.case()]
    states.append(engine.confirm(world.profile, "acme", "extended"))
    go_to(states[-1].deadline_on + timedelta(days=1))  # late again, and not yet looked at
    states.append(world.case())
    for case in states:
        for grievance in (engine.NO_REPLY, engine.REFUSED):
            with pytest.raises(engine.ComplaintNotDueError, match="already"):
                engine.send_complaint(world.profile, case, world.transport, grievance=grievance)
    assert len(formal_complaints(world)) == 1
    assert world.case().complaint_on == first
    assert cycle.complaints_awaiting_approval(world.profile) == []


def test_complaints_that_wait_for_an_ok_never_list_a_company_already_complained_to(complained):
    world = complained
    world.profile.save_settings(auto_complaints=False)
    case = engine.confirm(world.profile, "acme", "extended")
    go_to(case.deadline_on + timedelta(days=1))
    assert cycle.complaints_awaiting_approval(world.profile) == []
    report = world.cycle()
    assert report.complaints_waiting == [] and report.complaints == []
    assert world.case().status is Status.ICO_READY


@pytest.mark.parametrize("stopped_at", ["keeping a copy", "moving the case"])
@pytest.mark.parametrize("why", ["late", "refused"])
def test_a_complaint_that_went_and_couldnt_be_recorded_is_asked_about(
    world, monkeypatch, stopped_at, why
):
    """The email goes, and then keeping a copy or moving the case fails (a full disk, the
    program closed). It isn't sent again, nobody claims that it went, and once the person says
    so the case gets to the regulator step."""
    world.cycle()
    go_to(date(2026, 2, 16) if why == "late" else date(2026, 1, 20))
    if why == "refused":
        engine.confirm(world.profile, "acme", "refused")
    day = clock.local_date(engine.jurisdiction_of(world.profile).tz)
    before = world.case().status

    def stop(*args, **kwargs):
        raise OSError("no room left on the disk")

    monkeypatch.setattr(
        engine, "save_message" if stopped_at == "keeping a copy" else "transition", stop
    )
    with pytest.raises(MayHaveGoneError):
        engine.send_complaint(world.profile, world.case(), world.transport)
    monkeypatch.undo()
    assert len(formal_complaints(world)) == 1
    assert world.case().status is before and world.case().complaint_on is None
    world.profile.save_settings(autopilot=True)  # which complains about refusals by itself
    for later in (1, 4):
        go_to(day + timedelta(days=later))
        assert world.cycle().complaints == []
    with pytest.raises(AlreadyGoingError):
        engine.send_complaint(world.profile, world.case(), world.transport)
    assert len(formal_complaints(world)) == 1
    [email] = unsure.find(world.profile)
    assert email.what == "your formal complaint"
    unsure.it_went(world.profile, email)
    assert world.case().status is Status.COMPLAINT_SENT and world.case().complaint_on == day
    assert unsure.find(world.profile) == []
    go_to(day + timedelta(days=world.profile.settings().ico_ready_days))
    assert world.cycle().ico_ready == ["acme Ltd"]  # and it is not left waiting for ever
    assert len(formal_complaints(world)) == 1


def test_the_regulator_draft_for_a_complaint_made_early_claims_no_extra_time(world):
    """Up to 0.5.2 a complaint could be sent by hand before the deadline had passed. The deadline
    is then later than the complaint, and nobody was given more time."""
    world.cycle()
    go_to(date(2026, 1, 20))
    with pytest.raises(engine.ComplaintNotDueError, match="too soon"):
        engine.send_complaint(world.profile, world.case(), world.transport)
    engine.complained(world.profile, world.case(), was=Status.SENT, actor="you")
    go_to(date(2026, 3, 1))
    world.cycle()
    assert world.case().status is Status.ICO_READY
    draft = " ".join(engine.draft_ico_complaint(world.profile, "acme").read_text("utf-8").split())
    assert "given more time" not in draft
    assert "I did not receive a substantive response by that date." in draft


def test_two_senders_at_the_same_moment_send_one_complaint(world):
    """The app and the command line, or two windows: the second arrives while the first is
    still handing its email over, when the case doesn't yet say "complaint sent"."""
    world.cycle()
    go_to(date(2026, 2, 16))
    second = []

    class WhileSending:
        wants_bcc = world.transport.wants_bcc

        def send(self, message, bcc=None):
            try:
                engine.send_complaint(world.profile, world.case(), world.transport)
            except ProfileError as refused:
                second.append(refused)
            world.transport.send(message, bcc=bcc)

    sent = engine.send_complaint(world.profile, world.case(), WhileSending())
    assert sent.status is Status.COMPLAINT_SENT
    assert len(second) == 1 and "already" in second[0].message
    assert len(formal_complaints(world)) == 1


def test_a_complaint_that_could_not_be_sent_can_go_later(world):
    """No connection, or the server said no: nothing went, so the round's complaint isn't
    used up."""
    from stealth.core.errors import MailSendError

    world.cycle()
    go_to(date(2026, 2, 16))

    class Refuses:
        wants_bcc = False

        def send(self, message, bcc=None):
            raise MailSendError("The mail server refused the message.")

    with pytest.raises(MailSendError):
        engine.send_complaint(world.profile, world.case(), Refuses())
    case = world.case()
    assert case.status is Status.SENT and case.complaint_on is None
    assert formal_complaints(world) == []
    assert world.cycle().complaints == ["acme Ltd"]
    assert len(formal_complaints(world)) == 1


def test_the_regulator_draft_explains_a_deadline_set_after_the_complaint(complained):
    """Late again after more time: the draft's "due by" date is later than the complaint it
    then describes, and says why. Otherwise it reads as a complaint made before the deadline."""
    world = complained
    case = engine.confirm(world.profile, "acme", "info_supplied")
    go_to(max(case.deadline_on, case.complaint_on + timedelta(days=30)) + timedelta(days=1))
    world.cycle()
    assert world.case().status is Status.ICO_READY
    draft = " ".join(engine.draft_ico_complaint(world.profile, "acme").read_text("utf-8").split())
    assert "That date was set after my formal complaint below" in draft
    assert "I still did not receive a substantive response by it." in draft
    assert "On 16 February 2026 I made a formal complaint" in draft


def test_the_regulator_draft_for_an_unanswered_complaint_reads_as_before(world):
    world.cycle()
    go_to(date(2026, 2, 16))
    world.cycle()
    go_to(date(2026, 4, 1))
    world.cycle()
    assert world.case().status is Status.ICO_READY
    draft = " ".join(engine.draft_ico_complaint(world.profile, "acme").read_text("utf-8").split())
    assert "I did not receive a substantive response by that date." in draft
    assert "set after my formal complaint" not in draft


def test_a_refusal_after_the_complaint_can_be_recorded_from_any_state(complained):
    """They asked for ID after the complaint, then refused: recording that used to fail."""
    world = complained
    engine.confirm(world.profile, "acme", "id_requested")
    assert engine.confirm(world.profile, "acme", "refused").status is Status.ICO_READY
    assert len(formal_complaints(world)) == 1


def _draft(world):
    return " ".join(engine.draft_ico_complaint(world.profile, "acme").read_text("utf-8").split())


def test_the_regulator_draft_can_be_written_when_id_was_asked_for_after_the_complaint(complained):
    """Asking for ID stops the clock, so the case has no deadline; a refusal then makes it
    ready for the regulator. Writing the draft used to stop with an error."""
    world = complained
    engine.confirm(world.profile, "acme", "id_requested")
    assert engine.confirm(world.profile, "acme", "refused").status is Status.ICO_READY
    assert world.case().deadline_on is None
    draft = _draft(world)
    assert "The response was due by" not in draft
    assert "asked me for ID or more details, and then refused my request." in draft
    assert "On 16 February 2026 I made a formal complaint" in draft
    assert "None" not in draft


def test_the_regulator_draft_can_be_written_when_id_was_asked_for_and_then_refused(world):
    """The same before any complaint: asked for ID, refused, complained to, refused again."""
    world.cycle()
    engine.confirm(world.profile, "acme", "id_requested")
    engine.confirm(world.profile, "acme", "refused")
    engine.send_complaint(world.profile, world.case(), world.transport, grievance=engine.REFUSED)
    assert engine.confirm(world.profile, "acme", "refused").status is Status.ICO_READY
    assert world.case().deadline_on is None
    draft = _draft(world)
    assert "The response was due by" not in draft
    assert "asked me for ID or more details, and then refused my request." in draft
    assert "None" not in draft


def test_a_settled_case_is_told_plainly_that_it_takes_no_complaint(complained):
    world = complained
    engine.confirm(world.profile, "acme", "removed")
    with pytest.raises(engine.ComplaintNotDueError, match="isn't waiting on a complaint"):
        engine.send_complaint(world.profile, world.case(), world.transport)
    assert len(formal_complaints(world)) == 1


def test_a_new_round_can_be_complained_about_again(complained):
    """Once per round, not once for ever: the request goes again months later, is ignored
    again, and that round gets its own complaint."""
    world = complained
    engine.confirm(world.profile, "acme", "removed")
    again = world.case().next_action_on
    go_to(again)
    world.cycle()
    go_to(again + timedelta(days=1))
    world.cycle()
    case = world.case()
    assert case.status is Status.SENT and case.round == 2 and case.complaint_on is None
    go_to(case.deadline_on + timedelta(days=1))
    assert world.cycle().complaints == ["acme Ltd"]
    assert len(formal_complaints(world)) == 2


def test_a_complaint_after_a_refusal_never_says_they_did_not_reply(world):
    """The grievance follows the case as it stands, not what the caller last saw."""
    world.cycle()
    before = world.case()  # still waiting for an answer
    engine.confirm(world.profile, "acme", "refused")
    engine.send_complaint(world.profile, before, world.transport, grievance=engine.NO_REPLY)
    assert "refused" in world.bodies_to("privacy@acme.example")[-1]


def test_the_daily_check_carries_on_past_a_complaint_already_sent(profile, monkeypatch):
    """Two companies are overdue; the first one's complaint went from elsewhere after the list
    was made. The check moves on to the second instead of stopping."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(email_broker("one"), email_broker("two")))
        w.cycle()
        go_to(date(2026, 2, 16))
        profile.save_settings(auto_complaints=True)
        real = engine.send_complaint
        calls = []

        def gone_already(profile, case, transport, **kwargs):
            calls.append(case.broker_name)
            if len(calls) == 1:
                raise engine.ComplaintNotDueError("A formal complaint has already been sent.")
            return real(profile, case, transport, **kwargs)

        monkeypatch.setattr(engine, "send_complaint", gone_already)
        report = w.cycle()
        assert len(calls) == 2 and report.complaints == calls[1:]
        assert report.complaints_held == 0


def test_a_complaint_goes_only_to_a_case_that_can_take_one(world):
    """A settled company is never sent a complaint, however stale the request."""
    world.cycle()
    before = world.case()
    engine.confirm(world.profile, "acme", "removed")
    sent = len(world.smtp.delivered)
    with pytest.raises(ProfileError, match="nothing was sent"):
        engine.send_complaint(world.profile, before, world.transport)
    assert len(world.smtp.delivered) == sent
    assert world.case().status is Status.REMOVED


def test_ico_draft_refused_until_ready_and_says_when(world):
    world.cycle()
    go_to(date(2026, 2, 16))
    world.cycle()
    with pytest.raises(ProfileError, match="18 March 2026"):
        engine.draft_ico_complaint(world.profile, "acme")


def test_ico_draft_contains_the_facts(world):
    world.cycle()
    go_to(date(2026, 2, 16))
    world.cycle()
    go_to(date(2026, 3, 18))
    world.cycle()
    path = engine.draft_ico_complaint(world.profile, "acme")
    text = path.read_text("utf-8")
    assert "acme Ltd" in text
    assert "15 January 2026" in text
    assert "16 February 2026" in text
    assert "section 164A" in text
    assert "Erasure request sent" in text
    assert "Formal complaint sent" in text
    assert "I did not receive a substantive response" in text
    assert "DRAFT" in text
    engine.confirm(world.profile, "acme", "escalated")
    assert world.case().status is Status.ESCALATED


def test_bounce_flags_the_contact_and_stops_chasing(world):
    world.cycle()
    address = "privacy@acme.example"
    world.imap.add(bounce_of(world.sent_to(address).data, address, day=at(START)))
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.bounces == ["acme Ltd"]
    assert world.case().status is Status.BOUNCED
    flag = world.profile.conn.execute("SELECT * FROM broker_contact_flag").fetchone()
    assert (flag["contact"], flag["reason"]) == (address, "bounced")
    go_to(date(2026, 3, 1))
    assert world.cycle().complaints == []


def test_temporary_delay_is_not_a_bounce(world):
    world.cycle()
    address = "privacy@acme.example"
    raw = bounce_of(world.sent_to(address).data, address, day=at(START))
    raw = raw.replace(b"Status: 5.1.1", b"Status: 4.4.1")
    world.imap.add(raw.replace(b"Action: failed", b"Action: delayed"))
    assert process_inbox(world.profile, world.mailbox, world.brokers).bounces == []
    assert world.case().status is Status.SENT


def test_fixed_contact_in_registry_retries_a_bounced_case(world):
    world.cycle()
    address = "privacy@acme.example"
    world.imap.add(bounce_of(world.sent_to(address).data, address, day=at(START)))
    world.cycle()
    assert world.case().status is Status.BOUNCED
    fixed = email_broker()
    object.__setattr__(fixed, "email", "new-dpo@acme.example")
    world.brokers["acme"] = fixed
    world.cycle()
    case = world.case()
    assert case.status is Status.SENT
    assert case.contact == "new-dpo@acme.example"
    assert world.bodies_to("new-dpo@acme.example")


def test_own_bcc_copy_is_ignored(world):
    world.cycle()
    delivered = world.sent_to("privacy@acme.example")
    world.imap.add(delivered.data)
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.replies == []
    assert world.case().status is Status.SENT


def test_mail_from_strangers_is_left_alone(world):
    world.cycle()
    original = world.sent_to("privacy@acme.example").data
    stripped = original.replace(b"In-Reply-To", b"X-Other")
    raw = reply_to(stripped, "news@unrelated.example", "A newsletter", day=at(START))
    message = email.message_from_bytes(raw, policy=email.policy.SMTP)
    del message["In-Reply-To"]
    message.replace_header("Subject", "Weekly deals")
    world.imap.add(message.as_bytes())
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.replies == []
    assert report.unmatched == 1


def test_reply_matched_by_domain_without_threading_headers(world):
    world.cycle()
    original = world.sent_to("privacy@acme.example").data
    raw = reply_to(original, "support@mail.acme.example", "From a new thread", day=at(START))
    message = email.message_from_bytes(raw, policy=email.policy.SMTP)
    del message["In-Reply-To"]
    message.replace_header("Subject", "About your enquiry")
    world.imap.add(message.as_bytes())
    assert process_inbox(world.profile, world.mailbox, world.brokers).replies == ["acme Ltd"]


def test_reply_matched_by_reference_in_subject(world):
    world.cycle()
    ref = world.case().ref
    raw = reply_to(
        world.sent_to("privacy@acme.example").data, "agent@thirdparty.example", "x", day=at(START)
    )
    message = email.message_from_bytes(raw, policy=email.policy.SMTP)
    del message["In-Reply-To"]
    message.replace_header("Subject", f"Your case {ref}")
    world.imap.add(message.as_bytes())
    assert process_inbox(world.profile, world.mailbox, world.brokers).replies == ["acme Ltd"]


def test_daily_limit_holds_the_rest_for_tomorrow(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        brokers = registry(*(email_broker(f"b{i}") for i in range(5)))
        w = World(profile, smtp, imap, brokers)
        profile.save_settings(daily_send_limit=2)
        first = w.cycle()
        assert len(first.send.sent) == 2
        assert first.send.held_back == 3
        assert w.cycle().send.sent == []  # same day: nothing more
        go_to(START + timedelta(days=1))
        assert len(w.cycle().send.sent) == 2
        go_to(START + timedelta(days=2))
        assert len(w.cycle().send.sent) == 1
    assert {c.status for c in all_cases(profile.conn)} == {Status.SENT}


def test_complaints_count_towards_the_daily_limit(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(*(email_broker(f"b{i}") for i in range(3))))
        w.cycle()
        profile.save_settings(daily_send_limit=2)
        go_to(date(2026, 2, 16))
        report = w.cycle()
    assert len(report.complaints) == 2
    assert report.complaints_held == 1


def test_one_bad_address_does_not_stop_the_batch(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        smtp.reject.add("privacy@a.example")
        w = World(profile, smtp, imap, registry(email_broker("a"), email_broker("b")))
        report = w.cycle()
    assert report.send.failed == ["a Ltd"]
    assert report.send.sent == ["b Ltd"]
    assert w.case("a").status is Status.QUEUED


def test_pacing_waits_between_messages(profile):
    go_to(START)
    waits = []
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(*(email_broker(f"b{i}") for i in range(3))))
        profile.save_settings(send_delay_seconds=7)
        engine.send_requests(profile, w.brokers, w.transport, sleep=waits.append)
    assert waits == [7, 7]


def test_live_send_delivers_every_message_and_bccs_the_person(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(*(email_broker(f"b{i}") for i in range(4))))
        report = engine.send_requests(profile, w.brokers, w.transport, sleep=NO_SLEEP)
    assert len(report.sent) == 4
    assert len(smtp.delivered) == 4
    for delivered in smtp.delivered:
        assert "test.person@example.org" in delivered.recipients


def test_evidence_is_saved_for_every_message(world):
    world.cycle()
    world.reply()
    world.cycle()
    rows = world.profile.conn.execute("SELECT * FROM message ORDER BY id").fetchall()
    assert [r["direction"] for r in rows] == ["out", "in"]
    for row in rows:
        assert (world.profile.folder / row["path"]).exists()
        assert len(row["sha256"]) == 64
    assert events.verify_chain(world.profile.conn)


def test_dry_run_sends_nothing_and_changes_nothing(world):
    world.brokers["formco"] = form_broker()
    report = engine.preview_requests(world.profile, world.brokers)
    assert len(report.written) == 1
    assert report.forms == ["formco Ltd"]
    assert world.smtp.delivered == []
    assert all_cases(world.profile.conn) == []
    assert world.profile.conn.execute("SELECT count(*) FROM event").fetchone()[0] == 0


def test_dry_run_files_are_valid_email(world):
    report = engine.preview_requests(world.profile, world.brokers)
    parsed = email.message_from_bytes(report.written[0].read_bytes(), policy=email.policy.default)
    assert parsed["To"] == "privacy@acme.example"
    assert "Article 17" in parsed.get_body().get_content()


def test_dry_cycle_previews_due_complaints_without_sending(world):
    world.cycle()
    go_to(date(2026, 2, 16))
    delivered = len(world.smtp.delivered)
    preview = cycle.preview_cycle(world.profile, world.brokers)
    assert [p.name for p in preview.complaints] == ["acme-complaint.eml"]
    assert len(world.smtp.delivered) == delivered
    assert world.case().status is Status.SENT


def test_form_broker_lifecycle(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(form_broker()))
        assert w.cycle().send.forms == ["formco Ltd"]
        assert w.case("formco").status is Status.AWAITING_FORM
        assert smtp.delivered == []
        case = engine.form_done(profile, "formco")
        assert case.deadline_on == date(2026, 2, 15)
        go_to(date(2026, 2, 16))
        assert w.cycle().needs_you == ["formco Ltd"]  # no email address to complain to
        engine.confirm(profile, "formco", "removed")
        go_to(START + timedelta(days=60))
        assert w.cycle().resends == ["formco Ltd"]
        assert w.case("formco").status is Status.AWAITING_FORM


def test_form_done_rejected_for_other_cases(world):
    world.cycle()
    with pytest.raises(ProfileError, match="isn't waiting"):
        engine.form_done(world.profile, "acme")


def test_skip_and_unknown_outcome(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        brokers = registry(form_broker())
        w = World(profile, smtp, imap, brokers)
        w.cycle()
        assert engine.skip(profile, "formco").status is Status.SKIPPED
        with pytest.raises(ProfileError, match="Unknown outcome"):
            engine.confirm(profile, "formco", "maybe")


def test_complaint_needs_a_contact(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(form_broker()))
        w.cycle()
        with pytest.raises(ProfileError, match="no email address"):
            engine.send_complaint(profile, w.case("formco"), w.transport)


def test_extended_tier_only_when_opted_in(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        brokers = registry(email_broker("uk"), email_broker("us", laws=("ccpa",)))
        w = World(profile, smtp, imap, brokers)
        w.cycle()
        assert [c.broker_id for c in all_cases(profile.conn)] == ["uk"]
        profile.save_settings(include_extended=True)
        w.cycle()
        assert w.case("us").tier == "extended"
        body = w.bodies_to("privacy@us.example")[0]
    assert "Article 3(2)" in body
    assert "1 Example Road" not in body


def test_no_mail_account_is_explained(store, person):
    pid, _ = store.create()
    with store.open(pid) as p:
        p.save_person(person)
        with pytest.raises(ProfileError, match="No email account"):
            engine.preview_requests(p, registry(email_broker()))


# Approve before send ------------------------------------------------------------------------


def held_cycle(w):
    return cycle.run_cycle(
        w.profile, w.brokers, w.transport, w.mailbox, sleep=NO_SLEEP, hold_for_approval=True
    )


def test_held_letters_wait_as_drafts_and_nothing_is_sent(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(
            profile, smtp, imap, registry(email_broker("a"), email_broker("b"), form_broker())
        )
        report = held_cycle(w)
        assert smtp.delivered == []
    assert report.send.sent == []
    assert report.send.forms == ["formco Ltd"]
    assert {c.broker_id for c in engine.drafts_waiting(profile)} == {"a", "b"}
    assert find_case(profile.conn, "formco").status is Status.AWAITING_FORM


def test_only_approved_drafts_are_sent(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(email_broker("a"), email_broker("b")))
        held_cycle(w)
        engine.approve(profile, ["a"])
        report = held_cycle(w)
        assert [d.recipients[0] for d in smtp.delivered] == ["privacy@a.example"]
    assert report.send.sent == ["a Ltd"]
    assert find_case(profile.conn, "a").status is Status.SENT
    assert find_case(profile.conn, "b").status is Status.DRAFT
    approval = [
        e
        for e in events.for_case(profile.conn, find_case(profile.conn, "a").id)
        if e["payload"].get("after") == "queued"
    ]
    assert approval[0]["actor"] == "you"


def test_approving_a_letter_twice_is_refused(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(email_broker("a")))
        held_cycle(w)
    engine.approve(profile, ["a"])
    with pytest.raises(ProfileError, match="isn't waiting for approval"):
        engine.approve(profile, ["a"])


def test_a_command_line_send_approves_waiting_drafts(profile):
    """`stealth send --live --yes` is an explicit approval, so drafts made in the app go too."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(email_broker("a")))
        held_cycle(w)
        report = engine.send_requests(profile, w.brokers, w.transport, sleep=NO_SLEEP)
        assert len(smtp.delivered) == 1
    assert len(report.sent) == 1


def test_held_repeat_requests_wait_for_approval(world):
    world.cycle()
    world.reply(text="Erased.")
    go_to(START + timedelta(days=2))
    world.cycle()
    engine.confirm(world.profile, "acme", "removed")
    go_to(START + timedelta(days=91))
    report = held_cycle(world)
    assert report.resends == ["acme Ltd"]
    assert world.case().status is Status.DRAFT
    assert len(world.smtp.delivered) == 1  # only the original request


def test_draft_letter_is_the_letter_that_would_be_sent(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(email_broker("a")))
        held_cycle(w)
        case = find_case(profile.conn, "a")
        preview = engine.draft_letter(profile, case)
        engine.approve(profile, ["a"])
        held_cycle(w)
        sent = smtp.delivered[0].message
    assert preview["To"] == sent["To"] == "privacy@a.example"
    assert preview["Subject"] == sent["Subject"]
    assert case.ref in preview.get_body().get_content()


def test_the_answer_to_an_id_request_cites_the_law_and_restarts_the_clock(world):
    world.cycle()
    world.reply(text="Please send a copy of your passport so we can verify your identity.")
    process_inbox(world.profile, world.mailbox, world.brokers)
    their_reply = world.imap_messages()[-1]
    go_to(date(2026, 1, 25))
    case = responses.send_response(world.profile, world.case(), world.transport)
    assert case.status is Status.SENT
    assert case.relevant_time == date(2026, 1, 25)
    assert case.deadline_on == date(2026, 2, 25)
    sent = world.smtp.delivered[-1].message
    assert sent["In-Reply-To"] == their_reply["Message-ID"]
    body = sent.get_body().get_content()
    assert "Article 12(6)" in body
    assert "I do not consent to sending a copy of a passport" in body
    assert case.ref in sent["Subject"]


def test_an_answer_to_an_id_request_is_never_sent_twice(world):
    """Asked twice with the case as it was before the first answer went, nothing more is sent."""
    world.cycle()
    world.reply(text="Please send a copy of your passport so we can verify your identity.")
    process_inbox(world.profile, world.mailbox, world.brokers)
    go_to(date(2026, 1, 25))
    before = world.case()
    responses.send_response(world.profile, before, world.transport)
    sent = len(world.smtp.delivered)
    with pytest.raises(ProfileError, match="hasn't asked"):
        responses.send_response(world.profile, before, world.transport)
    assert len(world.smtp.delivered) == sent


def test_a_chase_is_never_sent_twice(world):
    world.cycle()
    world.reply(text="We have unsubscribed you from our newsletter.")
    process_inbox(world.profile, world.mailbox, world.brokers)
    before = world.case()
    if before.status is not Status.REPLIED:
        engine.confirm(world.profile, "acme", "replied")
        before = world.case()
    responses.send_chase(world.profile, before, world.transport, actor="stealth")
    sent = len(world.smtp.delivered)
    with pytest.raises(ProfileError, match="no reply to chase"):
        responses.send_chase(world.profile, before, world.transport, actor="stealth")
    assert len(world.smtp.delivered) == sent


def test_nothing_to_answer_is_refused(world):
    world.cycle()
    with pytest.raises(ProfileError):
        responses.send_response(world.profile, world.case(), world.transport)


def _form_reply(world, url, checks="acme.example", result="pass"):
    """`checks`: the domain Gmail says the reply is from, or None for a reply it says nothing of."""
    read_with_gmail(world.profile)
    world.cycle()
    letter = world.sent_to("privacy@acme.example").data
    text = f"Please use our online form at {url} to submit your request."
    raw = reply_to(letter, "privacy@acme.example", text, day=at(START))
    world.imap.add(checked_by_gmail(raw, checks, result) if checks else raw)
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case().status is Status.REPLIED  # a form needs the person
    return views.suggestion(world.profile, world.case(), {"acme.example"})


def test_a_form_link_on_the_companys_own_site_is_offered(world):
    suggestion = _form_reply(world, "https://privacy.acme.example/erase")
    assert suggestion.kind == "form_required"
    assert suggestion.link == "https://privacy.acme.example/erase"


def test_a_form_link_anywhere_else_is_not(world):
    suggestion = _form_reply(world, "https://acme-example.phish.test/erase")
    assert suggestion.kind == "form_required"
    assert suggestion.link is None


@pytest.mark.parametrize(
    ("checks", "result"),
    [(None, ""), ("evil.example", "pass"), ("acme.example", "fail"), ("acme.example", "none")],
)
def test_a_form_link_from_an_email_nobody_vouches_for_is_not_offered(world, checks, result):
    """On the company's own site, but a page there can send you on to anywhere."""
    url = "https://acme.example/redirect?to=https://evil.example/phish"
    suggestion = _form_reply(world, url, checks, result)
    assert suggestion.link is None and not suggestion.theirs  # only quoted, as the email's words


def test_a_form_link_in_an_email_that_answers_nothing_is_not_offered(world):
    """From the company, but not about anything Stealth asked."""
    read_with_gmail(world.profile)
    world.cycle()
    raw = (
        b"From: privacy@acme.example\r\nMessage-ID: <1@acme.example>\r\n"
        b"Date: Thu, 15 Jan 2026 12:00:00 +0000\r\nSubject: Our form\r\n\r\n"
        b"Please use our online form at https://acme.example/erase to submit your request.\r\n"
    )
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    process_inbox(world.profile, world.mailbox, world.brokers)
    suggestion = views.suggestion(world.profile, world.case(), {"acme.example"})
    assert suggestion.link is None


def test_reading_a_reply_again_keeps_what_was_known_about_its_sender(world):
    assert _form_reply(world, "https://acme.example/erase").link
    case = world.case()
    message_id, raw, stored, _came = reread._latest(world.profile, case)
    reread._keep(world.profile, message_id, reread._read(raw)[1], stored, reread.Report())
    assert views.suggestion(world.profile, case, {"acme.example"}).link


@pytest.mark.parametrize(
    "url",
    [
        # A browser reads "\\" as "/", so these two open evil-login.test, not the company.
        "https://evil-login.test\\@acme.example/erase",
        "https://evil-login.test\\.acme.example/erase",
        "https://acme.example@evil-login.test/erase",
        "https://user:pw@acme.example/erase",
        "https://acme.example:8443/erase",
        "http://acme.example/erase",
    ],
)
def test_a_link_dressed_up_as_the_companys_own_site_is_not_offered(world, url):
    suggestion = _form_reply(world, url)
    assert suggestion.kind == "form_required"
    assert suggestion.link is None


# Complaints that wait for the person's OK (the default) ---------------------------------------


def test_by_default_a_missed_deadline_waits_for_your_ok(world):
    world.profile.save_settings(auto_complaints=False)
    world.cycle()
    go_to(date(2026, 2, 16))
    report = world.cycle()
    assert report.complaints == [] and report.complaints_waiting == ["acme Ltd"]
    assert world.case().status is Status.SENT  # nothing changed, nothing sent
    assert len(world.bodies_to("privacy@acme.example")) == 1  # only the original letter
    assert [c.broker_id for c in cycle.complaints_awaiting_approval(world.profile)] == ["acme"]
    assert world.cycle().complaints_waiting == ["acme Ltd"]  # it keeps asking, and still waits
    row = next(r for r in views.rows(world.profile) if r.case.broker_id == "acme")
    assert row.info.group == "you" and row.info.label == "Deadline passed"
    assert "Stealth sends it when you say" in row.explanation
    assert views.can_complain(world.case(), date(2026, 2, 16))
    # The person's OK: the same complaint the automatic path would have sent.
    engine.send_complaint(world.profile, world.case(), world.transport, grievance=engine.NO_REPLY)
    assert world.case().status is Status.COMPLAINT_SENT
    assert "section 164A" in " ".join(world.bodies_to("privacy@acme.example")[-1].split())
    assert world.cycle().complaints_waiting == []


def test_by_default_a_dry_cycle_lists_waiting_complaints_and_writes_none(world):
    world.profile.save_settings(auto_complaints=False)
    world.cycle()
    go_to(date(2026, 2, 16))
    preview = cycle.preview_cycle(world.profile, world.brokers)
    assert preview.complaints == [] and preview.complaints_waiting == ["acme Ltd"]


def test_before_the_deadline_there_is_nothing_to_complain_about(world):
    world.profile.save_settings(auto_complaints=False)
    world.cycle()
    go_to(date(2026, 2, 15))
    assert world.cycle().complaints_waiting == []
    assert not views.can_complain(world.case(), date(2026, 2, 15))
    row = next(r for r in views.rows(world.profile) if r.case.broker_id == "acme")
    assert row.info.group == "progress"
