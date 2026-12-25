"""Emails that are on their way, and stopping part-way: the harder half of `test_busy`.

No email is ever sent twice, whatever gets stuck, crashes or is pressed meanwhile; a stuck
delivery never locks the person out; and Autopilot off means off, everywhere, for good. All
with made-up data and mail servers on this computer.
"""

import asyncio
import re
import threading
import time
from dataclasses import replace
from datetime import date, timedelta
from importlib import resources
from unittest.mock import Mock

import pytest

pytest.importorskip("fastapi")

from typer.testing import CliRunner

from stealth import addresses, alerts, autopilot, cycle, emails, reach, senders, unsure
from stealth.breaches import store as breach_store
from stealth.cases import deliveries, engine
from stealth.cases.state import Status, all_cases, find_case, transition
from stealth.core import clock
from stealth.core.errors import MailAuthError, MailSendError
from stealth.core.watch import READING, Watch, heard_by
from stealth.custom.blocklist import FixedBlocklist
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp
from stealth.forms import flow
from stealth.inbox import responses
from stealth.inbox.processor import process_inbox
from stealth.mail import gmail_api, google_oauth
from stealth.profiles.models import PROVIDERS, provider_account
from stealth.profiles.store import AUTOPILOT_OFF_FILE
from stealth_app import dashboard
from stealth_app import scheduler as scheduler_module
from stealth_app.turn import STUCK_AFTER
from stealth_cli import main as cli_main
from tests.helpers import email_broker, form_broker, registry
from tests.test_busy import (
    COMPANIES,
    NOON,
    FakeTime,
    Letters,
    _forget_scrub_values,  # noqa: F401 - a fixture
    queue,
    shown_calmly,
    world,  # noqa: F401 - a fixture
)
from tests.test_details_by_category import Recorder
from tests.test_followups import VERIFY_IDENTITY
from tests.test_lifecycle import START, World, go_to
from tests.test_reply_types import Site
from tests.test_senders import ADDRESS, OTHER, inbox, reply

LATER = timedelta(minutes=5)  # long enough that a delivery nobody heard from is in doubt
NOTHING = lambda _s: None  # noqa: E731


class Quiet:
    def fetch_since(self, _since):
        return []


class HungOnce(Letters):
    """The first email hangs in delivery until told; it then goes."""

    def __init__(self):
        super().__init__()
        self.inside, self.wake = threading.Event(), threading.Event()

    def send(self, message, bcc=None):
        if not self.inside.is_set():
            self.inside.set()
            assert self.wake.wait(60)
        super().send(message, bcc)


class PowerCut(BaseException):
    """Stealth, or the computer, stops in the middle of a delivery."""


class CutOff(Letters):
    """Stealth stops while the first email is on its way."""

    def send(self, message, bcc=None):
        super().send(message, bcc)
        if len(self.to) == 1:
            raise PowerCut


def hang(world, monkeypatch, transport):  # noqa: F811
    world.ws.lock.now = now = FakeTime()
    monkeypatch.setattr(world.ws, "mail", lambda _p: (transport, Quiet()))
    return now


def words(response):
    return " ".join(re.sub(r"<[^>]+>", " ", response.text).split())


def tell_acme_about_another_address(world):  # noqa: F811
    """acme was written to; then an address was added, and the person said to tell them."""
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
        engine.send_requests(
            profile, world.ws.brokers(), Letters(), sleep=NOTHING, only="acme",
            hold_for_approval=True,
        )  # fmt: skip
        person = profile.person()
        profile.save_person(replace(person, emails=[*person.emails, "other@example.org"]))
        case = find_case(profile.conn, "acme")
        emails.queue_pairs(profile, [(case.id, "other@example.org")], actor="you")
        assert emails.queued(profile)


# 1. The database is never held while an email is on its way --------------------------------------


class Writes(Letters):
    """Proves, for each email, that anything else could write to the profile at that moment."""

    def __init__(self, store, profile):
        super().__init__()
        self.store, self.profile = store, profile

    def send(self, message, bcc=None):
        assert not self.profile.conn.in_transaction
        with self.store.open(self.profile.id) as other:
            other.conn.execute("PRAGMA busy_timeout = 0")
            other.conn.execute("BEGIN IMMEDIATE")
            other.conn.execute("ROLLBACK")
        super().send(message, bcc)


def asked_for_id(profile, brokers):
    engine.send_requests(profile, brokers, Letters(), sleep=NOTHING)
    case = find_case(profile.conn, "acme")
    return transition(profile.conn, case, Status.ID_REQUESTED, reason="test")


@pytest.mark.parametrize(
    "kind", ["letter", "complaint", "answer", "chase", "extra address", "other address", "code"]
)
def test_nothing_holds_the_database_while_an_email_is_on_its_way(store, profile, kind):
    brokers = registry(email_broker())
    mail = Writes(store, profile)
    go_to(START)
    profile.save_person(replace(profile.person(), emails=[profile.mail_account().address, ADDRESS]))
    if kind == "letter":
        engine.send_requests(profile, brokers, mail, sleep=NOTHING)
    elif kind == "code":
        emails.start_check(profile, ADDRESS, mail)
    elif kind == "answer":
        responses.send_response(profile, asked_for_id(profile, brokers), mail)
    else:
        engine.send_requests(profile, brokers, Letters(), sleep=NOTHING)
        case = find_case(profile.conn, "acme")
        if kind == "complaint":
            go_to(START + timedelta(days=60))
            engine.send_complaint(profile, case, mail, grievance=engine.NO_REPLY)
        elif kind == "chase":
            case = transition(profile.conn, case, Status.REPLIED, reason="test")
            responses.send_chase(profile, case, mail, actor="you")
        elif kind == "extra address":
            profile.save_person(replace(profile.person(), emails=[*profile.person().emails, OTHER]))
            emails.queue_pairs(profile, [(case.id, OTHER)], actor="you")
            emails.send_queued(profile, mail, NOTHING)
        else:
            account = provider_account(PROVIDERS["icloud"], ADDRESS, is_own_mailbox=True)
            senders.connect(profile, account, "pw")
            process_inbox(profile, inbox(reply(case)), brokers)
            senders.queue(profile, [(case.id, ADDRESS)], actor="you")
            senders.send_queued(profile, lambda _a: mail, NOTHING)
    assert len(mail.to) == 1


def stuck_in_delivery(world, monkeypatch):  # noqa: F811
    tell_acme_about_another_address(world)
    letters = HungOnce()
    now = hang(world, monkeypatch, letters)
    world.check()
    assert letters.inside.wait(30)
    now.now += STUCK_AFTER + 1
    assert world.client.get("/status").json()["busy"] is False
    return letters


def test_not_locked_out_while_an_email_is_stuck(world, monkeypatch):  # noqa: F811
    with world.store.open(world.id) as profile:
        alerts.remind(
            profile, "credit:made-up", title="Look at your report", message="Look",
            link="/protect", due_on=NOON.date() - timedelta(days=1),
        )  # fmt: skip
    letters = stuck_in_delivery(world, monkeypatch)
    try:
        page = world.client.get("/")
        assert page.status_code == 200 and "Look at your report" in page.text
        got = world.post("/details/add", kind="phone", value="020 7946 0123")
        assert got.status_code == 303
    finally:
        letters.wake.set()


# 2. Nothing is sent twice, and what happened is recorded once ------------------------------------


def outgoing(world, broker_id):  # noqa: F811
    with world.store.open(world.id) as profile:
        case = find_case(profile.conn, broker_id)
        rows = profile.conn.execute(
            "SELECT COUNT(*) FROM message WHERE case_id = ? AND direction = 'out'", (case.id,)
        )
        return rows.fetchone()[0]


def test_a_letter_stuck_in_delivery_isnt_sent_again(world, monkeypatch):  # noqa: F811
    """Its check is let go of, "Check now" sends the others, and then it goes after all."""
    letters = HungOnce()
    now = hang(world, monkeypatch, letters)
    world.save(autopilot=True)
    world.check()
    assert letters.inside.wait(30)
    now.now += STUCK_AFTER + 1
    job = world.post("/cycle").headers["location"].rsplit("/", 1)[1]
    assert world.state.jobs.wait(job).state == "done"
    letters.wake.set()
    world.finish()
    assert sorted(letters.to) == sorted(f"privacy@{c}.example" for c in COMPANIES)
    assert set(world.statuses().values()) == {Status.SENT}
    assert [outgoing(world, c) for c in COMPANIES] == [1] * 4
    with world.store.open(world.id) as profile:
        assert unsure.find(profile) == [] and events.verify_chain(profile.conn)


def test_an_answer_that_went_late_isnt_called_a_failure(world, monkeypatch):  # noqa: F811
    with world.store.open(world.id) as profile:
        queue(profile, "acme", "you")
        case = engine.mark_sent(
            profile, find_case(profile.conn, "acme"), engine.jurisdiction_of(profile), actor="you"
        )
        transition(profile.conn, case, Status.ID_REQUESTED, reason="test")
    letters = HungOnce()
    now = hang(world, monkeypatch, letters)
    url = world.post("/cases/acme/respond").headers["location"]
    assert letters.inside.wait(30)
    now.now += STUCK_AFTER + 1
    page = words(world.client.get(url))
    assert "look under Needs you before you try again" in page and "didn't work" not in page
    letters.wake.set()
    job = world.state.jobs.wait(url.rsplit("/", 1)[1])
    deadline = time.monotonic() + 30
    while job.state != "done" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (job.state, job.error) == ("done", None)
    assert "Your answer was sent to acme Ltd." in words(world.client.get(url))
    assert letters.to == ["privacy@acme.example"] and world.statuses()["acme"] is Status.SENT


@pytest.fixture
def cut_off(world):  # noqa: F811
    """Stealth stopped while acme's letter was on its way; bolt's was still to go."""
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme", "bolt"])
        with pytest.raises(PowerCut):
            engine.send_requests(
                profile, world.ws.brokers(), CutOff(), sleep=NOTHING, hold_for_approval=True
            )
    clock.set_time(NOON + LATER)
    return world


def test_after_a_crash_the_person_is_asked_and_nothing_goes_by_itself(cut_off):
    cut_off.check()
    cut_off.finish()
    assert cut_off.sent_to() == ["bolt"]
    needs = words(cut_off.client.get("/needs"))
    assert "may or may not have gone" in needs and "acme Ltd" in needs
    page = words(cut_off.client.get("/cases/acme"))
    assert "Did this email go?" in page and "Stealth won't send it again by itself" in page
    assert "It went" in page and "Send it again anyway" in page
    assert "goes out at the next daily check" not in page


def test_a_letter_that_went_is_counted_from_the_day_it_went(cut_off):
    clock.set_time(NOON + timedelta(days=2))
    assert cut_off.post("/cases/acme/unsure", went="yes").status_code == 303
    with cut_off.store.open(cut_off.id) as profile:
        case = find_case(profile.conn, "acme")
        assert case.status is Status.SENT and case.relevant_time == NOON.date()
        assert unsure.find(profile) == []
    assert outgoing(cut_off, "acme") == 1
    cut_off.post("/cases/acme/unsure", went="no")  # an old page: it's settled already
    cut_off.check()
    cut_off.finish()
    assert cut_off.sent_to() == ["bolt"]


def test_a_letter_goes_again_only_when_the_person_says_so(cut_off):
    assert cut_off.post("/cases/acme/unsure", went="no").status_code == 303
    cut_off.check()
    cut_off.finish()
    assert sorted(cut_off.sent_to()) == ["acme", "bolt"]
    assert outgoing(cut_off, "acme") == 1


def test_an_answer_cut_short_goes_again_from_its_button(world):  # noqa: F811
    with world.store.open(world.id) as profile:
        case = asked_for_id(profile, world.ws.brokers())
        with pytest.raises(PowerCut):
            responses.send_response(profile, case, CutOff())
        with pytest.raises(deliveries.AlreadyGoingError):
            responses.send_response(profile, case, Letters())
    clock.set_time(NOON + LATER)
    page = words(world.client.get("/cases/acme"))
    assert "Did this email go?" in page and "Send this reply" not in page
    job = world.post("/cases/acme/unsure", went="no").headers["location"].rsplit("/", 1)[1]
    assert world.state.jobs.wait(job).state == "done"
    assert world.sent_to() == ["acme"]


def test_a_chase_cut_short_isnt_sent_again_by_autopilot(four):
    profile = four.profile
    four.reply("acme", VERIFY_IDENTITY)
    real, four.transport = four.transport, CutOff()
    with pytest.raises(PowerCut):
        four.cycle()
    four.transport = real
    go_to(START + timedelta(days=1))
    before = len(four.smtp.delivered)
    assert four.cycle().followups == [] and len(four.smtp.delivered) == before
    [email] = unsure.find(profile)
    unsure.it_went(profile, email)
    assert four.cycle().followups == [] and len(four.smtp.delivered) == before
    assert unsure.find(profile) == [] and events.verify_chain(profile.conn)


def test_a_letter_the_mail_server_refused_can_go_again(profile):
    go_to(START)
    brokers = registry(email_broker())
    refused = Mock(wants_bcc=False)
    refused.send.side_effect = MailSendError("no")
    report = engine.send_requests(profile, brokers, refused, sleep=NOTHING)
    assert report.failed == ["acme Ltd"]
    assert deliveries.noted(profile.conn) == []  # it certainly didn't go: nothing to ask
    assert engine.send_requests(profile, brokers, Letters(), sleep=NOTHING).sent == ["acme Ltd"]


def test_an_email_that_may_have_gone_counts_towards_the_limit(profile):
    go_to(START)
    law = engine.jurisdiction_of(profile)
    with pytest.raises(PowerCut):
        engine.send_requests(profile, registry(email_broker()), CutOff(), sleep=NOTHING)
    assert engine.sent_today(profile, law) == 1


def test_the_command_line_can_say_what_happened(cut_off, monkeypatch):
    monkeypatch.setattr(cli_main, "_store", lambda: cut_off.store)
    run = CliRunner().invoke
    assert "may or may not have gone" in run(cli_main.app, ["unsure"]).output
    assert run(cli_main.app, ["unsure", "acme", "--went"]).exit_code == 0
    assert cut_off.statuses()["acme"] is Status.SENT
    assert "No email is in doubt" in run(cli_main.app, ["unsure"]).output


# 3. A database that is being written to never gives an error page --------------------------------

FIELDS = {
    "kind": "phone", "value": "020 7946 0123", "old": "020 7946 0123", "address": "sam@example.org",
    "outcome": "removed", "action": "approve", "broker": "bolt", "choice": "send", "pair": "1|x",
    "shown": "1|x", "case": "1", "confirm": "DELETE", "text": "typed words", "note": "typed words",
    "date": "2026-11-01", "days": "30", "site": "new-company.example", "category": "other",
    "email": "privacy@new-company.example", "situation": "scam", "started": "2026-11-01",
    "state": "done", "forms": "off", "hour": "9", "theme": "dark", "name": "Sam", "every": "30",
    "title": "typed words", "reference": "typed words", "code": "123456", "version": "9.9.9",
}  # fmt: skip
IDS = {
    "broker_id": "acme", "company_id": "x", "result_id": "1", "domain": "x.example",
    "found_id": "1", "agency_id": "experian", "item_id": "tps", "alert_id": "1",
    "incident_id": "1", "action_id": "x", "entry_id": "1",
}  # fmt: skip
ELSEWHERE = {
    "/quit", "/show", "/updates/check", "/phone/start", "/phone/stop", "/demo/start",
    "/demo/stop", "/settings/google", "/setup/email/google",
}  # fmt: skip


def routes(world, method):  # noqa: F811
    found, left = set(), list(world.client.app.routes)
    while left:
        route = left.pop()
        path, methods = getattr(route, "path", None), getattr(route, "methods", None) or ()
        if path and method in methods and path not in ELSEWHERE:
            found.add(re.sub(r"\{(\w+)[^}]*\}", lambda m: IDS.get(m[1], "1"), path))
        for name in ("routes", "original_router", "router"):
            inner = getattr(route, name, None)
            left.extend(getattr(inner, "routes", inner) or [])
    return sorted(found)


@pytest.mark.parametrize("held", ["the turn", "the database"])
def test_no_form_gives_an_error_page_while_something_else_has(world, held):  # noqa: F811
    paths = routes(world, "POST")
    assert len(paths) > 45
    with world.store.open(world.id) as other:
        turn = world.ws.lock.take(READING) if held == "the turn" else None
        if turn is None:
            other.conn.execute("BEGIN IMMEDIATE")
        bad = [
            path
            for path in paths
            if world.post(path, **{**FIELDS, "profile": world.id}).status_code >= 500
        ]
        if turn is None:
            other.conn.execute("ROLLBACK")
        else:
            turn.release()
    assert bad == []


def test_every_page_opens_while_the_database_is_written_to(world):  # noqa: F811
    with world.store.open(world.id) as other:
        alerts.remind(
            other, "credit:made-up", title="Look at your report", message="Look",
            link="/protect", due_on=NOON.date() - timedelta(days=1),
        )  # fmt: skip
        paths = [p for p in routes(world, "GET") if not p.startswith(("/static", "/auth"))]
        other.conn.execute("BEGIN IMMEDIATE")
        held = {path: world.client.get(path).status_code for path in paths}
        other.conn.execute("ROLLBACK")
    assert len(paths) > 20
    assert held == {path: world.client.get(path).status_code for path in paths}
    assert "Look at your report" in world.client.get("/").text  # it was only put off


def test_a_form_put_off_hasnt_already_half_happened(world):  # noqa: F811
    """The key goes in the password store, not the database: neither may change."""
    key = "0123456789abcdef0123456789abcdef"
    with world.store.open(world.id) as other:
        other.conn.execute("BEGIN IMMEDIATE")
        shown_calmly(world.post("/protect/breaches/key", api_key=key))
        other.conn.execute("ROLLBACK")
        assert breach_store.api_key(other) is None


def test_googles_answer_isnt_used_up_at_a_bad_moment(world, monkeypatch):  # noqa: F811
    waiting = Mock(url="https://accounts.example/made-up")
    waiting.poll.return_value = Mock()
    monkeypatch.setattr(gmail_api, "finish_sign_in", lambda *_a: pytest.fail("used it"))
    world.client.app.state.google_reconnecting["current"] = waiting
    with world.store.open(world.id) as other:
        other.conn.execute("BEGIN IMMEDIATE")
        assert world.client.get("/settings/google").status_code == 200
        other.conn.execute("ROLLBACK")
    assert world.client.app.state.google_reconnecting["current"] is waiting


# 4. Autopilot off is off for good ----------------------------------------------------------------


def switch(world, page):  # noqa: F811
    box = re.search(r'<input[^>]*id="f-autopilot"[^>]*>', page.text)[0]
    return "checked" in box


def test_off_survives_closing_stealth_before_it_is_saved(world, monkeypatch):  # noqa: F811
    """Off is pressed while the database is written to. Stealth is then closed: a new start
    has only what is on the disk."""
    world.save(autopilot=True)
    # Closing the app ends its threads: this one never gets another try.
    monkeypatch.setattr(type(world.ws.switched_off), "save_later", lambda *_a: None)
    with world.store.open(world.id) as other:
        other.conn.execute("BEGIN IMMEDIATE")
        page = world.client.get(world.post("/settings/autopilot").headers["location"].split("#")[0])
        assert not switch(world, page)
        assert not other.settings().autopilot
        other.conn.execute("COMMIT")
        note = other.folder / AUTOPILOT_OFF_FILE
    assert note.exists() and "@" not in note.read_text("utf-8")
    world.check()  # the next check, with nothing remembered in this process
    world.finish()
    assert world.sent_to() == []
    assert not note.exists() and not world.settings().autopilot  # now it's the setting itself
    row = "SELECT value FROM setting WHERE key = 'autopilot'"
    with world.store.open(world.id) as profile:
        assert profile.conn.execute(row).fetchone()[0] in ("false", "0")


def test_the_dashboard_and_the_command_line_know_it_is_off(world, monkeypatch):  # noqa: F811
    world.save(autopilot=True)
    with world.store.open(world.id) as other:
        other.hold_autopilot_off()
    monkeypatch.setattr(cli_main, "_store", lambda: world.store)
    assert "Autopilot is off" in CliRunner().invoke(cli_main.app, ["autopilot"]).output
    assert not switch(world, world.client.get("/settings"))
    assert "Autopilot is on" not in words(world.client.get("/"))


def test_the_command_line_switches_it_off_whatever_is_going_on(world, monkeypatch):  # noqa: F811
    world.save(autopilot=True)
    monkeypatch.setattr(cli_main, "_store", lambda: world.store)
    with world.store.open(world.id) as other:
        other.conn.execute("BEGIN IMMEDIATE")
        result = CliRunner().invoke(cli_main.app, ["autopilot", "off"])
        assert result.exit_code == 0 and "Autopilot is off" in result.output
        other.conn.execute("ROLLBACK")
    assert not world.settings().autopilot
    assert CliRunner().invoke(cli_main.app, ["autopilot", "on"]).exit_code == 0
    assert world.settings().autopilot


def test_a_check_saving_off_never_undoes_an_on(world):  # noqa: F811
    """On is pressed in the moment between a check seeing "off" and saving it."""
    world.save(autopilot=True)
    with world.store.open(world.id) as check:
        check.hold_autopilot_off()
        world.save(autopilot=True)  # the person changes their mind
        check.settle_autopilot_off()
        assert check.settings().autopilot


def test_switching_on_doesnt_wait_for_a_save_that_is_stuck(world):  # noqa: F811
    trying, over = threading.Event(), threading.Event()
    world.ws.switched_off.press(world.id)
    world.ws.switched_off.save_later(lambda: (trying.set(), over.wait(60)), world.id)
    assert trying.wait(10)
    switched = threading.Event()

    def on():
        with world.ws.switched_off.switching_on(world.id):
            switched.set()

    thread = threading.Thread(target=on, daemon=True)
    thread.start()
    try:
        assert switched.wait(10)
    finally:
        over.set()
        thread.join(10)


@pytest.mark.parametrize("busy", [False, True])
def test_what_autopilot_queued_waits_for_the_person_once_it_is_off(world, busy):  # noqa: F811
    world.save(autopilot=True)
    with world.store.open(world.id) as profile:
        queue(profile, "acme", autopilot.ACTOR)
        queue(profile, "bolt", "you")
    hold = world.ws.lock.take("Something else") if busy else None
    world.post("/settings/autopilot")
    if hold is not None:
        assert world.statuses()["acme"] is Status.QUEUED
        hold.release()
        deadline = time.monotonic() + 30
        while world.statuses()["acme"] is Status.QUEUED and time.monotonic() < deadline:
            time.sleep(0.02)
    assert "next daily check" not in words(world.client.get("/cases/acme"))
    assert world.statuses()["acme"] is Status.DRAFT and world.statuses()["bolt"] is Status.QUEUED


# 5. A list opened before the check --------------------------------------------------------------


def test_skipping_from_an_old_page_skips_the_rest(world):  # noqa: F811
    world.save(autopilot=True)
    world.check_until_between_letters()
    [gone] = world.sent_to()
    got = world.post("/approve", action="skip", broker=list(COMPANIES))
    page = words(world.client.get(got.headers["location"])) if got.is_redirect else words(got)
    assert got.status_code < 400 and f"{gone} Ltd" in page and "already" in page
    world.finish()
    assert world.sent_to() == [gone]
    assert sorted(c for c, s in world.statuses().items() if s is Status.SKIPPED) == sorted(
        c for c in COMPANIES if c != gone
    )


def test_approving_from_an_old_page_sends_the_rest(world):  # noqa: F811
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["bolt"])
    world.check()
    world.finish()
    assert world.sent_to() == ["bolt"]
    got = world.post("/approve", action="approve", broker=list(COMPANIES))
    assert got.status_code == 303
    job = world.state.jobs.wait(got.headers["location"].rsplit("/", 1)[1])
    assert job.state == "done" and any("bolt Ltd" in line for line in job.lines), job.lines
    assert sorted(world.sent_to()) == sorted(COMPANIES)
    again = world.post("/approve", action="approve", broker=["acme"])
    page = world.client.get(again.headers["location"])
    assert "acme Ltd" in words(page) and 'role="alert"' not in page.text
    assert len(world.sent_to()) == 4


# 6. Every kind of sending, searching and reading ------------------------------------------------


class OffInTheFirstGap(Watch):
    """The person switches Autopilot off in the first wait between two emails."""

    def __init__(self, profile):
        super().__init__()
        self.profile, self.gaps = profile, 0

    def pause(self, seconds=None):
        if seconds is not None:
            self.gaps += 1
            self.profile.save_settings(autopilot=False)


class OffAfterOne(Watch):
    """...or while websites or forms are gone through, after the first one."""

    def __init__(self):
        super().__init__()
        self.asked = 0

    def carry_on(self):
        self.asked += 1
        return self.asked == 1


@pytest.fixture
def four(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(*[email_broker(c) for c in COMPANIES]))
        profile.save_settings(autopilot=True, auto_complaints=False)
        w.cycle()
        assert len(smtp.delivered) == 4
        yield w


def sent_before_it_stopped(w):
    watch = OffInTheFirstGap(w.profile)
    before = len(w.smtp.delivered)
    report = cycle.run_cycle(w.profile, w.brokers, w.transport, w.mailbox, watch=watch)
    assert watch.gaps == 1 and report.stopped
    return len(w.smtp.delivered) - before


def test_off_stops_the_follow_ups(four):
    for company in COMPANIES:
        four.reply(company, VERIFY_IDENTITY)
    assert sent_before_it_stopped(four) == 1
    assert four.cycle().followups == []  # and none at the next check


def test_off_stops_the_complaints(four):
    go_to(date(2026, 2, 20))
    assert sent_before_it_stopped(four) == 1
    report = four.cycle()
    assert report.complaints == [] and len(report.complaints_waiting) == 3


class ToldToStop(Watch):
    """Something else says stop in the first wait, such as a new sending mailbox: the settings
    still allow everything that was going to be sent."""

    told = False

    def pause(self, seconds=None):
        self.told = self.told or seconds is not None

    def carry_on(self):
        return not self.told


@pytest.mark.parametrize("kind", ["follow-ups", "complaints"])
def test_being_told_to_stop_is_enough(four, kind):
    if kind == "follow-ups":
        for company in COMPANIES:
            four.reply(company, VERIFY_IDENTITY)
    else:
        four.profile.save_settings(auto_complaints=True)
        go_to(date(2026, 2, 20))
    before = len(four.smtp.delivered)
    args = (four.profile, four.brokers, four.transport, four.mailbox)
    cycle.run_cycle(*args, watch=ToldToStop())
    assert len(four.smtp.delivered) - before == 1


def test_off_stops_the_emails_about_an_extra_address(four):
    profile = four.profile
    profile.save_person(replace(profile.person(), emails=[*profile.person().emails, "x@y.example"]))
    pairs = [(find_case(profile.conn, c).id, "x@y.example") for c in COMPANIES]
    emails.queue_pairs(profile, pairs, actor="you")
    assert sent_before_it_stopped(four) == 1
    assert len(four.cycle().email_followups) == 3  # the person said yes to these: they go next


def test_off_stops_the_requests_from_other_addresses(profile):
    profile.save_person(
        replace(profile.person(), emails=[profile.mail_account().address, ADDRESS, OTHER])
    )
    brokers = registry(email_broker())
    engine.send_requests(profile, brokers, Recorder(), sleep=NOTHING)
    case = find_case(profile.conn, "acme")
    process_inbox(profile, inbox(reply(case)), brokers)
    for provider, address in (("icloud", ADDRESS), ("yahoo", OTHER)):
        senders.connect(
            profile, provider_account(PROVIDERS[provider], address, is_own_mailbox=True), "pw"
        )
    profile.save_settings(autopilot=True)
    out = Recorder()
    watch = OffInTheFirstGap(profile)
    args = (profile, brokers, out, inbox())
    report = cycle.run_cycle(*args, watch=watch, mail_for=lambda _p, _a: (out, inbox()))
    assert watch.gaps == 1 and report.stopped and len(out.sent) == 1
    cycle.run_cycle(*args, watch=Watch(NOTHING), mail_for=lambda _p, _a: (out, inbox()))
    assert len(out.sent) == 1


def test_off_stops_the_search_for_new_addresses(profile):
    companies = [
        replace(email_broker(c), domain=f"{c}.test", email=f"old@{c}.test") for c in COMPANIES
    ]
    profile.save_settings(autopilot=True)
    for company in companies:
        case = engine.queue_one(profile, company, actor="you", reason="test")
        case = engine.mark_sent(profile, case, engine.jurisdiction_of(profile), actor="you")
        transition(profile.conn, case, Status.BOUNCED)
    looked = addresses.Lookups(Site({}), FixedBlocklist())
    report = addresses.run(profile, registry(*companies), looked, OffAfterOne())
    assert len(report.held) + len(report.readdressed) == 1


def test_off_stops_the_search_for_an_email_instead_of_a_form(profile):
    companies = [
        replace(form_broker(c), domain=f"{c}.test", form_url=f"https://{c}.test/remove",
                category="other", region="GLOBAL")
        for c in COMPANIES
    ]  # fmt: skip
    profile.save_settings(autopilot=True)
    for company in companies:
        engine.queue_one(profile, company, actor="you", reason="test")
    looked = addresses.Lookups(Site({}), FixedBlocklist())
    report = reach.run(profile, registry(*companies), looked, OffAfterOne())
    assert len(report.held) + len(report.switched) == 1


def test_off_stops_the_web_forms(profile, monkeypatch):
    companies = [form_broker(c) for c in COMPANIES]
    for company in companies:
        engine.queue_one(profile, company, actor="you", reason="test")
    monkeypatch.setattr(flow, "waiting", lambda *_a: all_cases(profile.conn))
    prepared = []

    def prepare(_profile, case, _window, _brokers):
        prepared.append(case.broker_id)
        raise MailSendError("made up")

    monkeypatch.setattr(flow, "prepare", prepare)
    flow.run(profile, registry(*companies), Mock, limit=9, watch=OffAfterOne())
    assert len(prepared) == 1


def test_reading_a_mailbox_says_that_it_is_getting_on(four):
    for company in COMPANIES:
        four.reply(company)
    beats = []
    with heard_by(lambda: beats.append(1)):
        assert len(four.mailbox.fetch_since(START)) == 4
    assert len(beats) >= 4


def test_reading_gmail_says_that_it_is_getting_on():
    session = gmail_api.GmailSession(
        google_oauth.Client("id", "secret"), "refresh", http=lambda *_a: (200, b"{}")
    )
    session._access = "made-up"
    beats = []
    with heard_by(lambda: beats.append(1)):
        for _ in range(3):
            session.call("GET", "messages")
    assert len(beats) == 3


def test_any_two_emails_of_a_check_have_the_full_wait_between(world, monkeypatch):  # noqa: F811
    """Between the last of one kind and the first of the next, too."""
    log = []

    class Logged(Letters):
        def send(self, message, bcc=None):
            log.append("send")

    monkeypatch.setattr(world.ws, "mail", lambda _p: (Logged(), Quiet()))
    monkeypatch.setattr(world.ws, "sleep", log.append)
    tell_acme_about_another_address(world)
    world.save(autopilot=True)
    delay = world.settings().send_delay_seconds
    world.check()
    world.finish()
    waited, gaps = 0.0, []
    for item in log:
        if item == "send":
            gaps.append(waited)
            waited = 0.0
        else:
            waited += item
    assert delay > 0 and gaps[0] == 0 and gaps[1:] == [delay] * 3


def test_the_page_and_the_server_agree_on_what_cant_be_undone():
    script = resources.files("stealth_app").joinpath("static/app.js").read_text("utf-8")
    listed = re.search(r"^const FINAL = \[(.*?)^\];", script, re.S | re.M)[1]
    assert re.findall(r'"([^"]+)"', listed) == list(dashboard.FINAL)
    assert dashboard.final_action("/people/delete", {}) == "Delete for good"
    assert dashboard.final_action("/approve", {"action": ["skip"]}) == "Skip them"
    assert dashboard.final_action("/details/add", {}) == ""


# 7. The rest of the day -------------------------------------------------------------------------


def test_a_sign_in_error_after_being_let_go_of_isnt_todays_check(world, monkeypatch):  # noqa: F811
    world.ws.lock.now = now = FakeTime()
    inside, wake = threading.Event(), threading.Event()

    class Hung:
        def fetch_since(self, _since):
            inside.set()
            assert wake.wait(30)
            raise MailAuthError("no")

    monkeypatch.setattr(world.ws, "mail", lambda _p: (Letters(), Hung()))
    world.check()
    assert inside.wait(30)
    now.now += STUCK_AFTER + 1
    world.ws.lock.take().release()
    wake.set()
    world.finish()
    assert world.settings().last_auto_run is None and [o.ran for o in world.outcomes] == [False]


def test_checks_go_on_the_next_day_though_one_never_came_back(world, monkeypatch):  # noqa: F811
    letters = HungOnce()
    now = hang(world, monkeypatch, letters)
    monkeypatch.setattr(scheduler_module, "STARTUP_GRACE", timedelta(0))
    monkeypatch.setattr(scheduler_module, "TICK_SECONDS", 0.05)
    world.save(autopilot=True)
    daily = scheduler_module.Scheduler(world.ws, now=clock.now)
    daily.start()
    try:
        assert letters.inside.wait(30)
        stuck = daily._thread
        assert not daily.replace_if_stuck()  # not yet: a slow check is left alone
        now.now += STUCK_AFTER + 1
        assert daily.replace_if_stuck() and not daily.replace_if_stuck()
        clock.set_time(NOON + timedelta(days=1))
        deadline = time.monotonic() + 30
        while world.settings().last_auto_run is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert world.settings().last_auto_run is not None
        letters.wake.set()
        stuck.join(30)  # it finds that its turn has gone, and ends
        assert not stuck.is_alive() and daily._thread.is_alive()
    finally:
        letters.wake.set()
        daily.stop()
        daily._thread.join(30)
    assert sorted(letters.to) == sorted(f"privacy@{c}.example" for c in COMPANIES)


@pytest.mark.parametrize(
    ("url", "fields", "saved"),
    [
        (
            "/protect/breaches/settings",
            {"on": "yes", "provider": "manual", "every": "30"},
            lambda p: p.settings().breach_monitoring and p.settings().breach_every_days == 30,
        ),
        (
            "/protect/breaches/key",
            {"api_key": "0123456789abcdef0123456789abcdef"},
            lambda p: breach_store.api_key(p) == "0123456789abcdef0123456789abcdef",
        ),
    ],
)
def test_breach_settings_save_once_the_check_lets_them(world, url, fields, saved):  # noqa: F811
    world.save(autopilot=True)
    with world.ws.lock.take(READING):
        shown_calmly(world.post(url, **fields))
        with world.store.open(world.id) as profile:
            assert not saved(profile)
    world.check_until_between_letters()  # and in the gap between two letters
    assert world.post(url, **fields).status_code == 303
    with world.store.open(world.id) as profile:
        assert saved(profile)


def test_the_sending_mailbox_saves_once_the_check_lets_it(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr("stealth_app.setup_wizard.check_connection", lambda *_a: None)
    with world.store.open(world.id) as profile:
        old = vars(profile.mail_account())
    fields = {k: str(v) for k, v in old.items() if k not in ("provider", "is_own_mailbox")}
    fields |= {"provider": "other", "address": "new@example.org", "password": "made-up"}
    with world.ws.lock.take(READING):
        shown_calmly(world.post("/settings/mailbox", **fields))
    got = world.post("/settings/mailbox", **fields)
    assert got.status_code == 303, words(got)[-400:]
    with world.store.open(world.id) as profile:
        assert profile.mail_account().address == "new@example.org"


def test_the_code_email_doesnt_hold_up_the_other_pages(world, monkeypatch):  # noqa: F811
    seen = []

    class Slow(Letters):
        def send(self, message, bcc=None):
            with pytest.raises(RuntimeError, match="no running event loop"):
                asyncio.get_running_loop()  # the one every page is served from
            seen.append(message["To"])
            super().send(message, bcc)

    monkeypatch.setattr(world.ws, "mail", lambda _p: (Slow(), Quiet()))
    world.post("/details/add", kind="email", value="other@example.org")
    assert world.post("/details/email/code", address="other@example.org").status_code == 303
    assert seen == ["other@example.org"]
