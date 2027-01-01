"""What Stealth says about sending is true, and every email keeps its question, its copy and its
place in the day's limit: the last part of `test_busy` and `test_busy_more`.

Then the small rules underneath, each with a test that fails without it. Made-up data and mail
servers on this computer only.
"""

import asyncio
import re
import threading
import time
import webbrowser
from dataclasses import replace
from datetime import timedelta
from email.message import EmailMessage

import pytest

pytest.importorskip("fastapi")

from stealth import autopilot, cycle, emails, followups, senders, unsure
from stealth.cases import deliveries, engine
from stealth.cases.state import Status, find_case, transition
from stealth.core import clock
from stealth.core.errors import MailSendError, MayHaveGoneError
from stealth.core.watch import READING, SENDING, Watch
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp
from stealth.inbox import responses
from stealth.inbox.processor import Matcher
from stealth.mail import google_oauth
from stealth.profiles.models import PROVIDERS, provider_account
from stealth.profiles.store import Profile
from stealth_app import dashboard, views
from stealth_app.turn import STUCK_AFTER, WANT_AT_MOST, Turn
from tests.helpers import email_broker, form_on, registry
from tests.test_busy import (
    COMPANIES,
    Letters,
    _forget_scrub_values,  # noqa: F401 - a fixture
    browser,  # noqa: F401 - a fixture
    live,  # noqa: F401 - a fixture
    one_look,
    world,  # noqa: F401 - a fixture
)
from tests.test_busy_more import (
    LATER,
    NOTHING,
    NOTHING_ELSE,
    CutOff,
    Drops,
    HungOnce,
    PowerCut,
    Quiet,
    claim,
    four,  # noqa: F401 - a fixture
    from_another_address,  # noqa: F401 - a fixture
    hang,
    letter_for,
    off_page,
    outgoing,
    queued,
    tell_acme_about_another_address,
    words,
)
from tests.test_lifecycle import START, go_to
from tests.test_reply_types import ONLY_THE_NUMBER, AutoWorld
from tests.test_senders import ADDRESS, OTHER, inbox, reply

MORE_DETAILS = (
    "Please provide more details so that we can locate your records: your full name, address "
    "and date of birth."
)


class TakesAndDrops:
    """The real mail server takes the email, and the line drops before it can say so."""

    wants_bcc = True

    def __init__(self, real):
        self.real = real

    def send(self, message, bcc=None):
        self.real.send(message, bcc)
        raise ConnectionResetError("the line dropped")


class Connects(Letters):
    """Does something while Stealth is connecting for its first email, which is the slow part."""

    def __init__(self, action):
        super().__init__()
        self.action = action

    def connect(self):
        action, self.action = self.action, None
        if action:
            action()

    def close(self):
        pass


class Refuses(Letters):
    def send(self, message, bcc=None):
        super().send(message, bcc)
        raise MailSendError("Your email provider refused to send to x.")


def may_have_gone(world):  # noqa: F811
    """An email about acme's extra address was cut short, five minutes ago."""
    tell_acme_about_another_address(world)
    with world.store.open(world.id) as profile, pytest.raises(PowerCut):
        emails.send_queued(profile, CutOff(), NOTHING)
    clock.set_time(clock.now() + LATER)


def used(profile):
    return engine.sent_today(profile, engine.jurisdiction_of(profile))


def job_of(world, response):  # noqa: F811
    return world.state.jobs.wait(response.headers["location"].rsplit("/", 1)[1])


# 1. A question never vanishes, and an answer never goes twice ------------------------------------


@pytest.fixture
def auto(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = AutoWorld(profile, smtp, imap, registry(email_broker("acme")))
        profile.save_settings(autopilot=True, auto_complaints=False)
        w.cycle()
        yield w


def answers(w):
    return len(w.bodies_to("privacy@acme.example")) - 1  # besides the first letter


def answered_in_doubt(w, text, kind):
    w.reply("acme", text)
    real, w.transport = w.transport, TakesAndDrops(w.transport)
    w.cycle()
    w.transport = real
    clock.set_time(clock.now() + LATER)
    assert answers(w) == 1 and [u.kind for u in unsure.find(w.profile)] == [kind]


@pytest.mark.parametrize("outcome", ["no_data", "removed"])
def test_the_phone_number_never_goes_twice_though_the_case_is_settled(auto, outcome):
    answered_in_doubt(auto, ONLY_THE_NUMBER, "phone")
    engine.confirm(auto.profile, "acme", outcome)
    assert [u.kind for u in unsure.find(auto.profile)] == ["phone"]  # still asked about
    for day in (1, 2):
        go_to(START + timedelta(days=day))
        auto.cycle()
    assert answers(auto) == 1


def test_an_answer_in_doubt_is_asked_about_though_the_person_says_what_they_wanted(auto):
    answered_in_doubt(auto, MORE_DETAILS, "info")
    engine.confirm(auto.profile, "acme", "id_requested")
    assert [u.kind for u in unsure.find(auto.profile)] == ["info"]


def test_a_question_that_goes_leaves_its_trace_and_stops_a_second_answer(auto):
    """When the case has moved on for good the question goes, but not silently."""
    answered_in_doubt(auto, MORE_DETAILS, "info")
    profile = auto.profile
    engine.confirm(profile, "acme", "removed")
    assert unsure.find(profile) == []
    [event] = [
        e
        for e in events.for_case(profile.conn, auto.case().id)
        if e["type"] == deliveries.UNSETTLED
    ]
    assert event["payload"]["what"] == "info"
    assert "Nobody said whether" in " ".join(
        entry.text for entry in views.timeline(profile, auto.case())
    )
    assert followups._already(profile, auto.case(), "info")


# 2. "Stealth stopped before sending anything else" -----------------------------------------------


@pytest.mark.parametrize("kind", ["a letter they approved", "an extra address"])
def test_off_while_connecting_stops_what_the_person_approved_too(world, monkeypatch, kind):  # noqa: F811
    if kind == "an extra address":
        tell_acme_about_another_address(world)
    else:
        with world.store.open(world.id) as profile:
            engine.approve(profile, ["acme"])
    said = []
    mail = Connects(lambda: said.append(off_page(world)))
    hang(world, monkeypatch, mail)
    world.save(autopilot=True)
    world.check()
    world.finish()
    assert NOTHING_ELSE in said[0] and mail.to == []
    assert "1 email you approved yourself is still waiting" in said[0]
    world.check()
    world.finish()
    assert mail.to == ["privacy@acme.example"]  # not lost: it went at the next check


def test_on_then_off_stops_a_check_that_began_off(world):  # noqa: F811
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme", "bolt", "crane"])
    world.check_until_between_letters()
    assert world.post("/settings/autopilot", autopilot="yes").status_code == 303
    page = off_page(world)
    world.finish()
    assert NOTHING_ELSE in page and len(world.sent_to()) == 1
    assert "2 emails you approved yourself are still waiting" in page
    world.check()
    world.finish()
    assert sorted(world.sent_to()) == ["acme", "bolt", "crane"]


def test_off_when_it_was_off_already_claims_nothing(world):  # noqa: F811
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme", "bolt", "crane"])
    world.check_until_between_letters()
    page = off_page(world)
    world.finish()
    assert NOTHING_ELSE not in page and len(world.sent_to()) == 3


def test_off_stops_letters_the_person_is_sending(world):  # noqa: F811
    """The same for the job behind "Send", and its page says what happened."""
    world.save(autopilot=True)
    world.ws.go.clear()
    sending = world.post("/approve", action="approve", broker=["acme", "bolt"])
    assert world.ws.waiting.wait(30)
    page = off_page(world)
    world.ws.go.set()
    job = job_of(world, sending)
    assert NOTHING_ELSE in page and len(world.sent_to()) == 1
    assert any(
        "still waiting, to go from the next check, within your daily limit" in line
        for line in job.lines
    )


def test_off_says_that_a_hung_email_is_on_its_way(world, monkeypatch):  # noqa: F811
    """However long the mail server has had it."""
    letters = HungOnce()
    hang(world, monkeypatch, letters)
    world.save(autopilot=True)
    world.check()
    assert letters.inside.wait(30)
    clock.set_time(clock.now() + LATER)
    page = off_page(world)
    letters.wake.set()
    world.finish()
    assert "One email to acme Ltd was already on its way." in page and NOTHING_ELSE not in page
    assert letters.to == ["privacy@acme.example"]


def test_off_says_nothing_of_somebody_elses_check(world):  # noqa: F811
    world.save(autopilot=True)
    with world.ws.lock.take(READING) as hold:
        hold.whose = "somebody else"
        assert NOTHING_ELSE not in off_page(world)
    world.save(autopilot=True)
    with world.ws.lock.take(READING) as hold:
        hold.whose = world.id
        assert NOTHING_ELSE in off_page(world)


# 3. "It went" keeps the day's place, and a copy ---------------------------------------------------


def test_an_extra_email_that_went_keeps_its_place_and_its_copy(world):  # noqa: F811
    may_have_gone(world)
    before = outgoing(world, "acme")
    with world.store.open(world.id) as profile:
        assert used(profile) == 2
    world.save(daily_send_limit=2)
    assert world.post("/cases/acme/unsure", went="yes", email=world.unsure()).status_code == 303
    assert outgoing(world, "acme") == before + 1
    with world.store.open(world.id) as profile:
        assert used(profile) == 2
        engine.approve(profile, ["bolt"])
    world.check()
    world.finish()
    assert world.sent_to() == []  # the day was full


def test_a_request_from_another_address_that_went_keeps_both_too(from_another_address):  # noqa: F811
    profile, case = from_another_address
    senders.send_queued(profile, lambda _a: Drops(), NOTHING)
    clock.set_time(clock.now() + LATER)
    before = used(profile)
    assert before == 2  # one in doubt has its place
    [email] = unsure.find(profile)
    unsure.it_went(profile, email)
    assert used(profile) == before
    [kind] = profile.conn.execute(
        "SELECT kind FROM message WHERE case_id = ? AND sender = ?", (case.id, ADDRESS)
    ).fetchall()[-1]
    assert kind == unsure.OTHER_ADDRESS
    left = profile.conn.execute("SELECT raw FROM sender_request").fetchall()
    assert [row[0] for row in left] == [None]  # its text is kept once, not twice


def test_sending_again_keeps_the_place_of_the_first_try(profile):
    on = queued(profile)
    with pytest.raises(PowerCut):
        engine.send_requests(profile, registry(email_broker()), CutOff(), sleep=NOTHING)
    clock.set_time(clock.now() + LATER)
    [email] = unsure.find(profile)
    assert unsure.send_again(profile, email) and find_case(profile.conn, "acme").round == on.round
    assert used(profile) == 1
    engine.send_requests(profile, registry(email_broker()), Letters(), sleep=NOTHING)
    assert used(profile) == 2


def test_a_note_from_a_clock_that_was_ahead_starts_the_deadline_today(profile):
    queued(profile)
    clock.set_time(clock.now() + timedelta(days=365))
    with pytest.raises(PowerCut):
        engine.send_requests(profile, registry(email_broker()), CutOff(), sleep=NOTHING)
    go_to(START)
    [email] = unsure.find(profile)
    unsure.it_went(profile, email)
    case = find_case(profile.conn, "acme")
    assert case.last_request_on == START and case.deadline_on.year == START.year
    assert used(profile) == 1


def test_two_programs_never_share_the_days_last_place(profile):
    go_to(START)
    brokers = registry(email_broker("acme"), email_broker("bolt"))
    engine.open_cases(profile, brokers, hold=False)
    profile.save_settings(daily_send_limit=1, send_delay_seconds=0)
    other = Letters()
    mine = Connects(
        lambda: engine.send_requests(profile, brokers, other, sleep=NOTHING, only="bolt")
    )
    report = engine.send_requests(profile, brokers, mine, sleep=NOTHING, only="acme")
    assert (len(other.to), mine.to, report.held_back) == (1, [], 1)
    assert deliveries.noted(profile.conn) == []


# 4. What is said about each email ----------------------------------------------------------------


def follow_up(world):  # noqa: F811
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
        engine.send_requests(
            profile, world.ws.brokers(), Letters(), sleep=NOTHING, only="acme",
            hold_for_approval=True,
        )  # fmt: skip
    world.post("/details/add", kind="email", value="other@example.org")
    with world.store.open(world.id) as profile:
        pair = f"{find_case(profile.conn, 'acme').id}|other@example.org"
    return job_of(world, world.post("/details/follow-up", choice="send", pair=[pair], shown=[pair]))


@pytest.mark.parametrize(
    ("mail", "says"),
    [(Refuses, "was turned away, so it didn't go"), (Drops, "it may or may not have gone")],
)
def test_a_follow_up_that_was_refused_isnt_called_doubtful(world, monkeypatch, mail, says):  # noqa: F811
    monkeypatch.setattr(world.ws, "mail", lambda _p: (mail(), Quiet()))
    said = " ".join(follow_up(world).lines)
    assert says in said
    assert ("won't send it again unless you say so" in said) is (mail is Drops)


def test_check_now_says_who_was_told_of_another_address(world, monkeypatch):  # noqa: F811
    tell_acme_about_another_address(world)
    monkeypatch.setattr(world.ws, "mail", lambda _p: (Letters(), Quiet()))
    with world.store.open(world.id) as profile:
        for company in ("bolt", "crane", "delta", "formco"):
            engine.skip(profile, company)
    job = job_of(world, world.post("/cycle"))
    assert "Written to about your other addresses: acme Ltd." in job.lines
    assert "Nothing needed doing today." not in job.lines


def test_the_daily_check_says_so_too(world, monkeypatch):  # noqa: F811
    tell_acme_about_another_address(world)
    monkeypatch.setattr(world.ws, "mail", lambda _p: (Letters(), Quiet()))
    world.check()
    world.finish()
    assert "1 email sent about your other addresses" in world.outcomes[0].result


def test_a_check_that_broke_off_says_who_was_written_to(world, monkeypatch):  # noqa: F811
    class Third(Letters):
        def send(self, message, bcc=None):
            super().send(message, bcc)
            if len(self.to) == 3:
                raise MayHaveGoneError

    mail = Third()
    monkeypatch.setattr(world.ws, "mail", lambda _p: (mail, Quiet()))
    world.save(autopilot=True)
    job = job_of(world, world.post("/cycle"))
    assert job.state == "failed"
    assert "Before it stopped, emails went to: acme Ltd, bolt Ltd." in job.lines
    assert any("can't tell whether its email went to: crane Ltd" in line for line in job.lines)


def test_an_old_page_never_answers_about_another_email(world):  # noqa: F811
    may_have_gone(world)
    page = world.client.get("/cases/acme").text
    [mark] = re.findall(r'name="email" value="([^"]+)"', page)
    with world.store.open(world.id) as profile:
        case = find_case(profile.conn, "acme")
        case = transition(profile.conn, case, Status.ID_REQUESTED, reason="test")
        with pytest.raises(PowerCut):
            responses.send_response(profile, case, CutOff())
    clock.set_time(clock.now() + LATER)

    def asked():
        with world.store.open(world.id) as profile:
            return sorted(u.kind for u in unsure.every(profile))

    assert asked() == [unsure.EXTRA_ADDRESS, "id"]
    # A page that doesn't say which, or names one that is settled, changes nothing.
    for email in ("", "gone"):
        got = world.post("/cases/acme/unsure", went="yes", email=email)
        assert got.headers["location"].startswith("/cases/acme")
        assert asked() == [unsure.EXTRA_ADDRESS, "id"]
    world.post("/cases/acme/unsure", went="yes", email=mark)
    assert asked() == ["id"]
    world.post("/cases/acme/unsure", went="yes", email=mark)  # a second press of the old page
    assert asked() == ["id"]


def test_your_details_sends_again_only_what_it_asked_about(world):  # noqa: F811
    may_have_gone(world)
    page = world.client.get("/details").text
    [mark] = re.findall(r'name="email" value="(extra_[^"]+)"', page)
    job_of(world, world.post("/details/follow-up/again", email="extra_email another"))
    assert world.sent_to() == []
    job_of(world, world.post("/details/follow-up/again", email=mark))
    assert world.sent_to() == ["acme"]


def test_sent_automatically_lists_a_late_letter_once(world, monkeypatch):  # noqa: F811
    letters = HungOnce()
    hang(world, monkeypatch, letters)
    world.save(autopilot=True)
    world.check()
    assert letters.inside.wait(30)
    clock.set_time(clock.now() + LATER)
    with world.store.open(world.id) as profile:
        [email] = unsure.find(profile)
        unsure.it_went(profile, email)
    letters.wake.set()
    world.finish()
    with world.store.open(world.id) as profile:
        listed = [d.case.broker_id for d in autopilot.sent_automatically(profile)]
    assert sorted(listed) == sorted(COMPANIES)


def test_a_dropped_line_isnt_called_sending_now(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(world.ws, "mail", lambda _p: (Drops(), Quiet()))
    job_of(world, world.post("/approve", action="approve", broker=["acme"]))
    page = words(world.client.get("/cases/acme"))
    assert "Stealth is sending them an email now" not in page
    assert "Stealth was sending them an email moments ago" in page


def test_a_check_let_go_of_while_connecting_sends_nothing(world, monkeypatch):  # noqa: F811
    inside, wake = threading.Event(), threading.Event()
    letters = Connects(lambda: (inside.set(), wake.wait(60)))
    now = hang(world, monkeypatch, letters)
    world.save(autopilot=True)
    world.check()
    assert inside.wait(30)
    now.now += STUCK_AFTER + 1
    assert world.ws.lock.take() is not None  # somebody else has the turn now
    wake.set()
    world.finish()
    assert letters.to == []


def test_one_outage_asks_one_question(profile):
    go_to(START)
    names = [f"c{n:02}" for n in range(6)]
    brokers = registry(*[email_broker(n) for n in names])
    engine.send_requests(profile, brokers, Letters(), sleep=NOTHING)
    profile.save_person(replace(profile.person(), emails=[*profile.person().emails, OTHER]))
    emails.queue_pairs(
        profile, [(find_case(profile.conn, n).id, OTHER) for n in names], actor="you"
    )
    go_to(START + timedelta(days=1))
    mail = Drops()
    assert emails.send_queued(profile, mail, NOTHING) == ([], [], 5)
    assert len(mail.to) == 1


def test_one_outage_stops_autopilots_answers_too(four):  # noqa: F811
    for company in COMPANIES:
        four.reply(company, MORE_DETAILS)
    four.transport, mail = Drops(), None
    mail = four.transport
    four.cycle()
    assert len(mail.to) == 1


def test_an_error_page_never_says_that_nothing_was_sent(world, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient

    monkeypatch.setattr(views, "summary", lambda *_a, **_k: 1 / 0)
    calm = TestClient(
        world.client.app, base_url=world.client.base_url, raise_server_exceptions=False
    )
    calm.cookies = world.client.cookies
    page = calm.get("/")
    assert page.status_code == 500 and "expect" in page.text
    assert "nothing was sent" not in page.text


def test_no_form_opens_a_browser_or_a_line_on_the_apps_own_loop(world, monkeypatch):  # noqa: F811
    """Every page waits while something slow runs there."""
    seen = []

    def noted(_url, *_a, **_k):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            seen.append("elsewhere")
        else:
            seen.append("on the loop")
        return True

    monkeypatch.setattr(webbrowser, "open", noted)
    monkeypatch.setattr("stealth_app.phone.start", noted)
    monkeypatch.setattr(google_oauth, "client", lambda: google_oauth.Client("id", "secret"))
    for url in ("/settings/google", "/setup/restore/google", "/phone/start"):
        assert world.post(url).status_code == 303, url
    assert seen == ["elsewhere"] * 3


# 5. The rules underneath, one by one -------------------------------------------------------------


def test_a_daily_check_never_begins_in_a_gap(world):  # noqa: F811
    """Two lots of letters would go at once."""
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
    outcomes = []
    with world.ws.lock.take(READING) as hold:
        hold.pause(0.1, lambda _s: outcomes.extend(world.scheduler.tick()))
    assert [o.ran for o in outcomes] == [False] and world.sent_to() == []


def test_a_check_let_go_of_at_the_very_end_isnt_todays(world, monkeypatch):  # noqa: F811
    now = hang(world, monkeypatch, Letters())

    def slow(*_a, **_k):
        now.now += STUCK_AFTER + 1
        world.ws.lock.take().release()
        return cycle.CycleReport()

    monkeypatch.setattr(cycle, "run_cycle", slow)
    [outcome] = world.scheduler.tick()
    assert not outcome.ran and world.settings().last_auto_run is None


@pytest.mark.parametrize("action", ["approve", "skip"])
def test_a_letter_under_way_is_left_out_of_what_was_ticked(world, action):  # noqa: F811
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
        claim(profile, find_case(profile.conn, "acme"))
    got = world.post("/approve", action=action, broker=["acme"])
    assert "/jobs/" not in got.headers["location"]  # nothing left to do, and the page says why
    assert "acme" in got.headers["location"]
    assert world.statuses()["acme"] is Status.QUEUED
    if action == "approve":
        job = job_of(world, world.post("/approve", action=action, broker=["acme", "bolt"]))
        assert job.lines[0] == "Sending 1 approved letter..." and world.sent_to() == ["bolt"]


class InTheGap(Watch):
    """Something happens in the first wait between two emails; nothing else says to stop."""

    def __init__(self, action):
        super().__init__()
        self.action = action

    def pause(self, seconds=None):
        if seconds is not None and self.action:
            action, self.action = self.action, None
            action()


def four_letters(profile):
    go_to(START)
    brokers = registry(*[email_broker(c) for c in COMPANIES])
    engine.open_cases(profile, brokers, hold=False)
    return brokers


def test_letters_stop_when_the_mailbox_changes(profile):
    """The connection in hand is the old mailbox's: the command line has no guard but this."""
    brokers, mail = four_letters(profile), Letters()

    def change():
        account = replace(profile.mail_account(), address="new@example.org")
        profile.save_mail_account(account, password="pw")

    engine.send_requests(profile, brokers, mail, sleep=NOTHING, watch=InTheGap(change))
    assert len(mail.to) == 1


def test_a_refused_letter_uses_a_place(profile):
    brokers, mail = four_letters(profile), Refuses()
    smaller = InTheGap(lambda: profile.save_settings(daily_send_limit=1))
    report = engine.send_requests(profile, brokers, mail, sleep=NOTHING, watch=smaller)
    assert (len(mail.to), report.held_back) == (1, 3)


def test_a_refused_email_about_an_extra_address_uses_a_place(four):  # noqa: F811
    profile = four.profile
    profile.save_person(replace(profile.person(), emails=[*profile.person().emails, OTHER]))
    emails.queue_pairs(profile, [(four.case(c).id, OTHER) for c in COMPANIES], actor="you")
    go_to(START + timedelta(days=1))
    profile.save_settings(daily_send_limit=2)
    mail = Refuses()
    _sent, failed, waiting = emails.send_queued(profile, mail, NOTHING)
    assert (len(mail.to), len(failed), waiting) == (2, 2, 4)


@pytest.mark.parametrize("kind", ["extra address", "other address"])
def test_nothing_is_marked_as_going_while_connecting(from_another_address, kind):  # noqa: F811
    """Stopped there, it certainly didn't go: nobody need be asked."""
    profile, case = from_another_address
    table = "email_followup" if kind == "extra address" else "sender_request"
    marked = []
    mail = Connects(
        lambda: marked.append(
            profile.conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE state = 'sending'"
            ).fetchone()[0]
        )
    )
    if kind == "extra address":
        case = transition(profile.conn, find_case(profile.conn, "acme"), Status.SENT, reason="t")
        profile.save_person(replace(profile.person(), emails=[*profile.person().emails, OTHER]))
        emails.queue_pairs(profile, [(case.id, OTHER)], actor="you")
        emails.send_queued(profile, mail, NOTHING)
    else:
        senders.send_queued(profile, lambda _a: mail, NOTHING)
    assert marked == [0] and len(mail.to) == 1


def test_off_while_connecting_stops_autopilots_request_from_another_address(profile):
    go_to(START)
    brokers = registry(email_broker())
    engine.send_requests(profile, brokers, Letters(), sleep=NOTHING)
    profile.save_person(replace(profile.person(), emails=[*profile.person().emails, ADDRESS]))
    account = provider_account(PROVIDERS["icloud"], ADDRESS, is_own_mailbox=True)
    senders.connect(profile, account, "pw")
    case = find_case(profile.conn, "acme")
    cycle.process_inbox(profile, inbox(reply(case)), brokers)
    profile.save_settings(autopilot=True)
    senders.queue(profile, [(case.id, ADDRESS)], actor=autopilot.ACTOR)
    mail = Connects(lambda: profile.save_settings(autopilot=False))
    assert senders.send_queued(profile, lambda _a: mail, NOTHING)[0] == [] and mail.to == []
    assert senders.unsure(profile, on_the_way=True) == []


def test_a_case_settled_while_connecting_gets_no_request_from_another_address(
    from_another_address,  # noqa: F811
):
    profile, _case = from_another_address
    mail = Connects(lambda: engine.confirm(profile, "acme", "removed"))
    senders.send_queued(profile, lambda _a: mail, NOTHING)
    assert mail.to == []


def test_one_email_about_several_addresses_takes_one_place(four):  # noqa: F811
    profile, case = four.profile, four.case()
    profile.save_person(
        replace(profile.person(), emails=[*profile.person().emails, OTHER, ADDRESS])
    )
    emails.queue_pairs(profile, [(case.id, OTHER), (case.id, ADDRESS)], actor="you")
    before = used(profile)
    emails.send_queued(profile, Drops(), NOTHING)
    assert used(profile) == before + 1  # in doubt
    clock.set_time(clock.now() + LATER)
    [email] = unsure.find(profile)
    unsure.it_went(profile, email)
    assert used(profile) == before + 1  # and settled


def test_a_last_look_that_fails_leaves_no_question(profile):
    case = queued(profile)

    def broken():
        raise RuntimeError("made up")

    with pytest.raises(RuntimeError):
        engine.send_once(
            profile, case, letter_for(profile, case), Letters(), kind="request", what="request",
            actor="you", went=lambda now: now, may_go=broken,
        )  # fmt: skip
    assert deliveries.noted(profile.conn) == []


def test_recording_that_an_email_went_waits_patiently(profile, store):
    """Something else is writing for longer than a page would wait."""
    case = queued(profile)
    profile.conn.execute("PRAGMA busy_timeout = 50")
    with store.open(profile.id) as other:
        lent = threading.Event()

        class Held(Letters):
            def send(self, message, bcc=None):
                super().send(message, bcc)
                threading.Thread(target=hold).start()
                assert lent.wait(10)

        def hold():
            with store.open(profile.id) as third:
                third.conn.execute("BEGIN IMMEDIATE")
                lent.set()
                time.sleep(1)
                third.conn.execute("ROLLBACK")

        engine.send_requests(profile, registry(email_broker()), Held(), sleep=NOTHING)
        assert find_case(other.conn, "acme").status is Status.SENT
    assert deliveries.noted(profile.conn) == [] and case.round == 0


def test_a_late_complaint_still_counts_as_the_one(profile):
    """The person records an answer while it is being sent: the complaint went all the same."""
    go_to(START)
    engine.send_requests(profile, registry(email_broker()), Letters(), sleep=NOTHING)
    go_to(START + timedelta(days=60))

    class Answered(Letters):
        def send(self, message, bcc=None):
            super().send(message, bcc)
            engine.confirm(profile, "acme", "removed")

    engine.send_complaint(profile, find_case(profile.conn, "acme"), Answered())
    case = find_case(profile.conn, "acme")
    assert case.status is Status.REMOVED and case.complaint_on == START + timedelta(days=60)


def test_complaints_switched_off_part_way_wait_for_the_person(four):  # noqa: F811
    profile = four.profile
    profile.save_settings(autopilot=False, auto_complaints=True)
    go_to(START + timedelta(days=60))
    watch = InTheGap(lambda: profile.save_settings(auto_complaints=False))
    report = cycle.run_cycle(
        profile, four.brokers, four.transport, four.mailbox, hold_for_approval=True, watch=watch
    )
    assert len(report.complaints) == 1 and len(report.complaints_waiting) == 3
    assert report.complaints_held == 0


def test_a_holder_gets_back_in_however_often_pages_ask():
    """Pages that keep asking hold it up for half a minute at most."""

    class Asked(Turn):
        clock = 0.0

        def wanted(self):
            return True

    turn = Asked()

    def now():
        turn.clock += 1
        return turn.clock

    turn.now = now
    hold = turn.take("Something")
    turn.changed.wait = lambda _s: None
    done = threading.Thread(target=hold.pause, daemon=True)
    done.start()
    done.join(10)
    back, turn.wanted = not done.is_alive(), lambda: False
    done.join(10)
    assert back and WANT_AT_MOST < turn.clock < WANT_AT_MOST * 4


def test_a_job_that_ends_late_isnt_late_any_more(world, monkeypatch):  # noqa: F811
    letters = HungOnce()
    now = hang(world, monkeypatch, letters)
    url = world.post("/approve", action="approve", broker=["acme"]).headers["location"]
    assert letters.inside.wait(30)
    now.now += STUCK_AFTER + 1
    assert world.state.jobs.running() is None
    job = world.state.jobs.get(url.rsplit("/", 1)[1])
    assert job.late
    letters.wake.set()
    until = time.monotonic() + 30
    while job.late and time.monotonic() < until:
        time.sleep(0.02)
    assert (job.late, job.state) == (False, "done")


# 6. In a browser --------------------------------------------------------------------------------


def boxes(live, kind):  # noqa: F811
    live.evaluate("document.querySelectorAll('details').forEach((d) => (d.open = true))")
    return live.locator(
        f'form[action="/details/add"]:has(input[name=kind][value={kind}]) [name=value]'
    )


def test_what_was_typed_in_another_box_is_still_there(live):  # noqa: F811
    live.goto(live.base + "/details")
    with live.lock.take(READING):
        boxes(live, "address").press_sequentially("1 Test")
        boxes(live, "phone").fill("020 7946 0123")
        boxes(live, "phone").press("Enter")
        live.locator(".waiting-turn").wait_for()
        boxes(live, "address").fill("1 Test Street, Leeds")
    live.wait_for_url("**/details?note=added")
    assert "020 7946 0123" in live.inner_text("main")
    assert boxes(live, "address").input_value() == "1 Test Street, Leeds"
    assert boxes(live, "phone").input_value() == ""  # that one was saved
    live.goto(live.base + "/details")
    assert boxes(live, "address").input_value() == ""  # put back once, not for ever
    assert live.evaluate("sessionStorage.getItem('stealth-typed')") is None


@pytest.mark.parametrize("saved", ["automation", "autopilot"])
def test_saving_one_form_in_settings_keeps_what_was_chosen_in_another(live, saved):  # noqa: F811
    """These two are saved at once, whatever is under way: that is no reason to lose the rest."""
    live.goto(live.base + "/settings")
    if saved == "autopilot":
        live.select_option("#f-hour", "7")
    else:
        live.fill("#f-autopilot_from", "2027-03-01")
    live.click(f'form[action="/settings/{saved}"] button[type=submit]')
    live.wait_for_url("**/settings?saved=**")
    if saved == "autopilot":
        assert live.input_value("#f-hour") == "7"
    else:
        assert live.input_value("#f-autopilot_from") == "2027-03-01"


def test_a_second_press_is_dropped(live):  # noqa: F811
    live.goto(live.base + "/details")
    boxes(live, "phone").fill("020 7946 0123")
    live.route("**/details/add", lambda route: (time.sleep(0.5), route.continue_()))
    live.evaluate(
        """() => {
          const box = document.querySelector('form[action="/details/add"] [value=phone]');
          const button = box.form.querySelector("button[type=submit]");
          const dropped = [];
          addEventListener("submit", (event) => {
            dropped.push(event.defaultPrevented);
            sessionStorage.setItem("dropped", JSON.stringify(dropped));
            if (!event.defaultPrevented) setTimeout(() => button.click(), 0);
          });
          button.click();
        }"""
    )
    live.wait_for_url("**/details?note=added")
    # Held while it looked whether anything was running, then sent, then pressed again.
    assert live.evaluate("sessionStorage.getItem('dropped')") == "[true,false,true]"


def test_the_waiting_page_gives_up_after_five_tries(live):  # noqa: F811
    """It keeps being turned away though nothing seems to be running: then it's up to them."""
    live.route(
        "**/status**",
        lambda route: route.fulfill(json={"busy": False, "doing": None, "say": ""}),
    )
    live.goto(live.base + "/details")
    with live.lock.take(READING):
        boxes(live, "phone").fill("020 7946 0123")
        boxes(live, "phone").press("Enter")
        live.locator("[data-busy-now]").wait_for()
        until = time.monotonic() + 40
        while len(live.posts) < 6 and time.monotonic() < until:
            live.wait_for_timeout(200)
        live.wait_for_timeout(4000)
        assert len(live.posts) == 6  # the press, and five more


def test_a_waiting_form_asks_for_a_gap(live):  # noqa: F811
    """Otherwise a check that is reading replies would never know that somebody waits."""
    live.goto(live.base + "/details")
    asked = []
    live.on("request", lambda r: asked.append(r.url) if "/status" in r.url else None)
    with live.lock.take(READING):
        boxes(live, "phone").fill("020 7946 0123")
        boxes(live, "phone").press("Enter")
        live.locator(".waiting-turn").wait_for()
        until = time.monotonic() + 10
        while not live.lock.wanted() and time.monotonic() < until:
            live.wait_for_timeout(50)
        assert live.lock.wanted() and any("want=1" in url for url in asked)
    live.wait_for_url("**/details?note=added")


def test_the_note_is_put_back_when_the_page_changes_under_it(live):  # noqa: F811
    """A page that updates itself takes away what it doesn't know."""
    live.goto(live.base + "/details")
    with live.lock.take(READING):
        boxes(live, "phone").fill("020 7946 0123")
        boxes(live, "phone").press("Enter")
        live.locator(".waiting-turn").wait_for()
        live.evaluate("document.querySelector('.waiting-turn').remove()")
        live.locator(".waiting-turn button").wait_for(timeout=5000)
        live.locator(".waiting-turn button").click()
    one_look(live)
    assert live.posts == []


# 7. What the fourth look found --------------------------------------------------------------------


def arrives_while_off_is_saved(world, monkeypatch, mail, n=1):  # noqa: F811
    """The mail server says yes to the email it has as Off is being saved: by the time the page
    looks for emails on their way, that one is on record as sent."""
    really = Profile.save_settings

    def save(profile, **changes):
        if changes.get("autopilot") is False and not mail.wake.is_set():
            before = profile.conn.execute("SELECT COUNT(*) FROM message").fetchone()[0]
            mail.wake.set()
            until = time.monotonic() + 20
            while profile.conn.execute("SELECT COUNT(*) FROM message").fetchone()[0] < before + n:
                assert time.monotonic() < until
                time.sleep(0.02)
        really(profile, **changes)

    monkeypatch.setattr(Profile, "save_settings", save)


@pytest.mark.parametrize("kind", ["letter", "extra address"])
def test_off_names_an_email_that_arrives_as_off_is_saved(world, monkeypatch, kind):  # noqa: F811
    if kind == "extra address":
        tell_acme_about_another_address(world)
    letters = HungOnce()
    hang(world, monkeypatch, letters)
    world.save(autopilot=True)
    world.check()
    assert letters.inside.wait(30)
    arrives_while_off_is_saved(world, monkeypatch, letters)
    page = off_page(world)
    world.finish()
    assert "One email to acme Ltd was already on its way." in page and NOTHING_ELSE not in page
    assert letters.to == ["privacy@acme.example"]


def test_off_names_every_email_that_arrives_as_off_is_saved(world, monkeypatch):  # noqa: F811
    """Two had left: one the app's, and one the command line's."""
    letters = HungOnce()
    hang(world, monkeypatch, letters)
    world.save(autopilot=True)
    world.check()
    assert letters.inside.wait(30)
    really = Profile.hold_autopilot_off

    def hold(profile):  # the first step of Off
        with world.store.open(world.id) as other:
            brokers = world.ws.brokers()
            engine.send_requests(other, brokers, Letters(), sleep=NOTHING, only="bolt")
        really(profile)

    monkeypatch.setattr(Profile, "hold_autopilot_off", hold)
    page = off_page(world)
    letters.wake.set()
    world.finish()
    assert "Emails to acme Ltd and bolt Ltd were already on their way." in page


@pytest.mark.parametrize("what", ["a letter", "a complaint"])
def test_a_question_that_goes_keeps_its_place_in_the_day(four, what):  # noqa: F811
    profile = four.profile
    profile.save_settings(autopilot=False)
    go_to(START + timedelta(days=50))
    if what == "a letter":
        profile.conn.execute("UPDATE cases SET status = 'queued' WHERE broker_id = 'acme'")
        with pytest.raises(PowerCut):
            engine.send_requests(profile, four.brokers, CutOff(), sleep=NOTHING, only="acme")
    else:
        with pytest.raises(PowerCut):
            engine.send_complaint(profile, four.case("acme"), CutOff())
    clock.set_time(clock.now() + LATER)
    assert used(profile) == 1
    if what == "a letter":
        transition(profile.conn, four.case("acme"), Status.SKIPPED, reason="made up")
    else:
        engine.confirm(profile, "acme", "removed")
    assert unsure.every(profile) == [] and used(profile) == 1


def test_an_email_that_went_as_its_case_moved_on_takes_one_place(four):  # noqa: F811
    """Its question went with the case, and then the mail server said yes: that is one email."""
    profile = four.profile
    go_to(START + timedelta(days=50))

    class Settled(Letters):
        def send(self, message, bcc=None):
            super().send(message, bcc)
            engine.confirm(profile, "acme", "removed")

    engine.send_complaint(profile, four.case("acme"), Settled())
    assert used(profile) == 1


class DropsOnce(Letters):
    """The line drops during the first email, and is fine from then on."""

    def send(self, message, bcc=None):
        super().send(message, bcc)
        if len(self.to) == 1:
            raise ConnectionResetError("the line dropped")


def test_after_an_email_in_doubt_nothing_of_any_kind_goes(four):  # noqa: F811
    """An answer in doubt: the email about another address waits for the next check."""
    profile = four.profile
    profile.save_person(replace(profile.person(), emails=[*profile.person().emails, OTHER]))
    emails.queue_pairs(profile, [(four.case("bolt").id, OTHER)], actor="you")
    four.reply("acme", MORE_DETAILS)
    real, four.transport = four.transport, DropsOnce()
    report = four.cycle()
    assert report.in_doubt and report.may_have_gone == ["acme Ltd"] and report.stopped is None
    assert four.transport.to == ["privacy@acme.example"]
    four.transport = real
    assert not four.cycle().in_doubt and emails.queued(profile) == []


def test_after_a_request_from_another_address_in_doubt_nothing_goes(
    from_another_address,  # noqa: F811
):
    """One in doubt ends that run of them, and the check."""
    profile, _case = from_another_address
    watch, mail = Watch(NOTHING), Drops()
    brokers = registry(email_broker(), email_broker("bolt"))
    engine.send_requests(profile, brokers, Letters(), sleep=NOTHING, only="bolt")
    bolt = find_case(profile.conn, "bolt")
    cycle.process_inbox(profile, inbox(reply(bolt)), brokers)
    senders.queue(profile, [(bolt.id, ADDRESS)], actor="you")
    assert senders.send_queued(profile, lambda _a: mail, NOTHING, watch) == ([], [], 1)
    assert len(mail.to) == 1 and watch.in_doubt


def test_a_daily_check_with_an_email_in_doubt_looks_again_soon(world, monkeypatch):  # noqa: F811
    """What was due stays due: today's check isn't done."""
    tell_acme_about_another_address(world)
    mail = DropsOnce()
    monkeypatch.setattr(world.ws, "mail", lambda _p: (mail, Quiet()))
    world.save(autopilot=True)
    for minutes in (0, 5, 30):
        clock.set_time(clock.now() + timedelta(minutes=minutes))
        world.check()
        world.finish()
        assert len(mail.to) == (4 if minutes == 30 else 1)  # and the other three companies'


def in_doubt_with_a_reply(w, quoting, sender="privacy@acme.example"):
    """The first letter to acme is in doubt, and then an email comes."""
    w.profile.conn.execute("DELETE FROM message")
    w.profile.conn.execute(
        "UPDATE cases SET status = 'queued', last_request_on = NULL WHERE broker_id = 'acme'"
    )
    with pytest.raises(MayHaveGoneError):
        engine.send_requests(w.profile, w.brokers, Drops(), sleep=NOTHING, only="acme")
    clock.set_time(clock.now() + LATER)
    assert [u.kind for u in unsure.every(w.profile)] == [unsure.REQUEST]
    message = EmailMessage()
    message["From"], message["To"] = sender, "test.person@example.org"
    message["Subject"] = quoting
    message["Message-ID"] = "<helpdesk-1@acme.example>"
    message["Date"] = clock.now()
    message.set_content("We have your request and will answer it soon.")
    w.imap.add(message.as_bytes())
    w.cycle()


def test_a_reply_that_quotes_the_reference_shows_the_first_letter_went(auto):
    in_doubt_with_a_reply(auto, f"Your request [Ref {auto.case('acme').ref}]")
    assert unsure.every(auto.profile) == []
    assert find_case(auto.profile.conn, "acme").last_request_on is not None


def test_a_reply_without_it_or_from_the_person_shows_nothing(auto):
    in_doubt_with_a_reply(auto, "Your request")
    assert len(unsure.every(auto.profile)) == 1
    person = auto.profile.person()
    auto.profile.save_person(replace(person, emails=[*person.emails, OTHER]))
    unsure_still = f"Fwd: your letter [Ref {auto.case('acme').ref}]"
    message = EmailMessage()
    message["From"], message["Subject"], message["Date"] = OTHER, unsure_still, clock.now()
    auto.imap.add(message.as_bytes())
    auto.cycle()
    assert len(unsure.every(auto.profile)) == 1


def test_a_late_answer_says_nothing_of_a_repeat_letter(auto):
    """The second round's letter is in doubt, and an email quoting the reference comes: the
    first round's letter carried it too, so it shows only that something reached them once."""
    profile = auto.profile
    profile.conn.execute("UPDATE cases SET status = 'queued' WHERE broker_id = 'acme'")
    with pytest.raises(MayHaveGoneError):
        engine.send_requests(profile, auto.brokers, Drops(), sleep=NOTHING, only="acme")
    clock.set_time(clock.now() + LATER)
    assert find_case(profile.conn, "acme").last_request_on is not None  # a letter went before
    raw = f"Subject: Yours [Ref {find_case(profile.conn, 'acme').ref}]\n\nHello".encode()
    matcher = Matcher(profile, auto.brokers)
    unsure.shown_to_have_gone(profile, matcher, raw, "privacy@acme.example")
    assert len(unsure.every(profile)) == 1


def test_a_late_answer_to_the_first_letter_says_nothing_of_a_complaint(four):  # noqa: F811
    """It quotes the same reference, whether or not the complaint reached them."""
    profile = four.profile
    profile.save_settings(autopilot=False)
    go_to(START + timedelta(days=50))
    with pytest.raises(PowerCut):
        engine.send_complaint(profile, four.case("acme"), CutOff())
    clock.set_time(clock.now() + LATER)
    raw = f"Subject: Yours [Ref {four.case('acme').ref}]\n\nHello".encode()
    matcher = Matcher(profile, four.brokers)
    unsure.shown_to_have_gone(profile, matcher, raw, "privacy@acme.example")
    assert [u.kind for u in unsure.every(profile)] == [deliveries.COMPLAINT]


# What is still waiting after Off, and what the top bar says


def waiting(profile):
    return dashboard.approved_and_waiting(profile).split(" email")[0]


def test_an_email_in_doubt_isnt_still_waiting(profile):
    queued(profile)
    assert waiting(profile) == "1"
    with pytest.raises(PowerCut):
        engine.send_requests(profile, registry(email_broker()), CutOff(), sleep=NOTHING)
    clock.set_time(clock.now() + LATER)
    assert waiting(profile) == ""


def test_a_request_from_another_address_is_still_waiting(from_another_address):  # noqa: F811
    profile, _case = from_another_address
    assert waiting(profile) == "1"


@pytest.mark.parametrize("path", ["complain", "respond"])
def test_a_button_press_that_off_stopped_isnt_still_waiting(world, monkeypatch, path):  # noqa: F811
    """A complaint or an answer isn't kept for the next check, and its page says so."""
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
        brokers = world.ws.brokers()
        engine.send_requests(
            profile, brokers, Letters(), sleep=NOTHING, only="acme", hold_for_approval=True
        )
        if path == "complain":
            clock.set_time(clock.now() + timedelta(days=50))
        else:
            case = find_case(profile.conn, "acme")
            transition(profile.conn, case, Status.ID_REQUESTED, reason="made up")
    world.save(autopilot=True)
    said = []
    mail = Connects(lambda: said.append(off_page(world)))
    monkeypatch.setattr(world.ws, "mail", lambda _p: (mail, Quiet()))
    pressed = form_on(world.client.get("/cases/acme").text, f"/cases/acme/{path}")
    job = job_of(world, world.post(f"/cases/acme/{path}", **{**pressed, "csrf": world.state.csrf}))
    assert mail.to == [] and job.state == "failed"
    assert NOTHING_ELSE in said[0] and "still waiting" not in said[0]
    assert "wasn't sent" in job.error and "press its button again" in job.hint
    assert "by itself" not in job.hint  # with "Send complaints automatically" on, it may


def test_the_top_bar_says_stopping_once_off_is_pressed(world):  # noqa: F811
    world.save(autopilot=True)
    world.check_until_between_letters()
    assert world.client.get("/status").json()["doing"] == SENDING
    off_page(world)
    assert world.client.get("/status").json()["doing"] == "Stopping"
    world.finish()
    assert world.client.get("/status").json()["doing"] is None


# Small rules nothing noticed


def two_from_another_address(profile, brokers):
    engine.send_requests(profile, brokers, Letters(), sleep=NOTHING)
    bolt = find_case(profile.conn, "bolt")
    cycle.process_inbox(profile, inbox(reply(bolt)), brokers)
    senders.queue(profile, [(bolt.id, ADDRESS)], actor="you")


def test_the_last_place_can_go_while_a_request_from_another_address_connects(
    from_another_address,  # noqa: F811
):
    profile, _case = from_another_address
    brokers = registry(email_broker(), email_broker("bolt"))
    engine.open_cases(profile, brokers, hold=False)
    profile.save_settings(daily_send_limit=used(profile) + 1)
    mail = Connects(lambda: engine.send_requests(profile, brokers, Letters(), sleep=NOTHING))
    senders.send_queued(profile, lambda _a: mail, NOTHING)
    assert mail.to == [] and used(profile) == profile.settings().daily_send_limit


def test_a_refused_request_from_another_address_uses_a_place(from_another_address):  # noqa: F811
    profile, _case = from_another_address
    two_from_another_address(profile, registry(email_broker(), email_broker("bolt")))
    profile.save_settings(daily_send_limit=used(profile) + 1)
    mail = Refuses()
    _sent, failed, left = senders.send_queued(profile, lambda _a: mail, NOTHING)
    assert (len(mail.to), len(failed), left) == (1, 1, 2)


def test_a_refused_answer_uses_a_place(four):  # noqa: F811
    for company in COMPANIES:
        four.reply(company, MORE_DETAILS)
    go_to(START + timedelta(days=1))
    cycle.process_inbox(four.profile, four.mailbox, four.brokers)
    mail = Refuses()
    smaller = InTheGap(lambda: four.profile.save_settings(daily_send_limit=1))
    followups.send_due(four.profile, mail, NOTHING, smaller)
    assert len(mail.to) == 1


def texts(profile):
    """The text of emails that are kept only while nobody can say whether they went."""
    rows = profile.conn.execute(
        "SELECT raw FROM email_followup UNION ALL SELECT raw FROM sender_request"
    )
    return [row[0] for row in rows if row[0] is not None]


@pytest.mark.parametrize("settled", ["it went", "again"])
@pytest.mark.parametrize("kind", ["extra address", "other address"])
def test_an_emails_text_goes_with_its_question(from_another_address, kind, settled):  # noqa: F811
    profile, case = from_another_address
    if kind == "extra address":
        case = transition(profile.conn, find_case(profile.conn, "acme"), Status.SENT, reason="t")
        profile.conn.execute("DELETE FROM sender_request")
        profile.save_person(replace(profile.person(), emails=[*profile.person().emails, OTHER]))
        emails.queue_pairs(profile, [(case.id, OTHER)], actor="you")
        emails.send_queued(profile, Drops(), NOTHING)
    else:
        senders.send_queued(profile, lambda _a: Drops(), NOTHING)
    clock.set_time(clock.now() + LATER)
    [email] = unsure.find(profile)
    assert len(texts(profile)) == 1
    if settled == "again":
        assert unsure.send_again(profile, email)
    else:
        unsure.it_went(profile, email)
    assert texts(profile) == []


def test_ticks_and_choices_in_another_form_are_put_back(live):  # noqa: F811
    live.goto(live.base + "/protect")
    live.evaluate("document.querySelectorAll('details').forEach((d) => (d.open = true))")
    every, on = live.locator("#breach-every"), live.locator("#breach-on")
    was, other = every.input_value(), live.locator("[name=provider]:not(:checked)")
    ticked, which = on.is_checked(), other.get_attribute("value")
    chosen = next(
        v for v in every.locator("option").evaluate_all("(all) => all.map((o) => o.value)")
        if v != was
    )  # fmt: skip
    every.select_option(chosen)
    on.set_checked(not ticked)
    other.check()
    live.evaluate("keepTyped(null)")
    live.reload()
    assert every.input_value() == chosen and on.is_checked() is not ticked
    assert live.locator("[name=provider]:checked").get_attribute("value") == which
    live.reload()
    assert every.input_value() == was and on.is_checked() is ticked


def test_a_code_a_sheet_and_an_im_sure_tick_are_never_kept(live):  # noqa: F811
    live.goto(live.base + "/details")
    kept = live.evaluate(
        """() => {
          const box = '<input name="NAME">';
          const form = (inside) => `<form action="/made-up">${inside}</form>`;
          document.querySelector("main").insertAdjacentHTML("beforeend",
            form(box.replace("NAME", "street")) + form(box.replace("NAME", "code")) +
            form('<input type="checkbox" name="confirm" value="yes">') +
            `<dialog>${form(box.replace("NAME", "town"))}</dialog>`);
          document.querySelectorAll('[action="/made-up"] input').forEach((input) => {
            input.value = "x";
            input.checked = true;
          });
          keepTyped(null);
          return JSON.parse(sessionStorage.getItem("stealth-typed")).kept["/details"];
        }"""
    )
    assert kept == [["/made-up street", "x"]]
