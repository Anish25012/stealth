"""Emails that are on their way, and stopping part-way: the harder half of `test_busy`.

No email is ever sent twice, whatever gets stuck, crashes or is pressed meanwhile; a stuck
delivery never locks the person out; and Autopilot off means off, everywhere, for good. All
with made-up data and mail servers on this computer.
"""

import asyncio
import contextlib
import re
import socketserver
import threading
import time
from dataclasses import replace
from datetime import date, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from importlib import resources
from unittest.mock import Mock

import httpx
import pytest

pytest.importorskip("fastapi")

from typer.testing import CliRunner

from stealth import (
    addresses,
    alerts,
    autopilot,
    backup,
    cycle,
    emails,
    followups,
    reach,
    senders,
    unsure,
)
from stealth.breaches import store as breach_store
from stealth.cases import deliveries, engine
from stealth.cases.state import (
    MovedOnError,
    Status,
    find_case,
    put_back,
    transition,
)
from stealth.core import clock
from stealth.core.errors import MailAuthError, MailConnectionError, MailSendError, StealthError
from stealth.core.watch import READING, Watch, heard_by
from stealth.custom.blocklist import FixedBlocklist
from stealth.db import connection, events
from stealth.devmail.servers import LocalImap, LocalSmtp, bounce_of
from stealth.forms import flow
from stealth.inbox import processor, responses
from stealth.inbox.processor import process_inbox
from stealth.mail import gmail_api, google_oauth, smtp_imap
from stealth.profiles.models import PROVIDERS, MailAccount, provider_account
from stealth.profiles.store import AUTOPILOT_OFF_FILE, Profile
from stealth_app import dashboard, details, setup_wizard, updates
from stealth_app import scheduler as scheduler_module
from stealth_app.server import start_server
from stealth_app.turn import STUCK_AFTER
from stealth_cli import main as cli_main
from tests.helpers import (
    checked_by_gmail,
    email_broker,
    form_broker,
    form_on,
    read_with_gmail,
    registry,
)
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
from tests.test_reply_types import Site, privacy_page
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
    form = form_on(world.client.get("/cases/acme").text, "/cases/acme/respond")
    url = world.post("/cases/acme/respond", about=form["about"]).headers["location"]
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
    mark = cut_off.unsure()
    assert cut_off.post("/cases/acme/unsure", went="yes", email=mark).status_code == 303
    with cut_off.store.open(cut_off.id) as profile:
        case = find_case(profile.conn, "acme")
        assert case.status is Status.SENT and case.relevant_time == NOON.date()
        assert unsure.find(profile) == []
    assert outgoing(cut_off, "acme") == 1
    cut_off.post("/cases/acme/unsure", went="no", email=mark)  # an old page: it's settled already
    cut_off.check()
    cut_off.finish()
    assert cut_off.sent_to() == ["bolt"]


def test_a_letter_goes_again_only_when_the_person_says_so(cut_off):
    assert cut_off.post("/cases/acme/unsure", went="no", email=cut_off.unsure()).status_code == 303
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
    job = (
        world.post("/cases/acme/unsure", went="no", email=world.unsure())
        .headers["location"]
        .rsplit("/", 1)[1]
    )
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


@pytest.mark.usefixtures("held_back_features_on")
def test_off_stops_the_web_forms(profile, monkeypatch):
    # Forms go by themselves only on Autopilot, with the setting that is locked off for now.
    monkeypatch.setattr(flow, "AUTO_ALLOWED", True)
    profile.save_settings(forms="auto", autopilot=True)
    companies = [form_broker(c) for c in COMPANIES]
    for company in companies:
        engine.queue_one(profile, company, actor="you", reason="test")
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
        assert len(list(four.mailbox.fetch_since(START))) == 4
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


# 8. The mail server took it, or nobody can say ---------------------------------------------------


class MailServer(socketserver.ThreadingTCPServer):
    """A tiny mail server that keeps every email, and then `ending` happens."""

    allow_reuse_address = daemon_threads = True

    def __init__(self, ending):
        self.ending, self.kept, self.over = ending, [], threading.Event()
        super().__init__(("127.0.0.1", 0), OneConnection)


class OneConnection(socketserver.StreamRequestHandler):
    def say(self, line):
        self.wfile.write(line.encode() + b"\r\n")

    def handle(self):
        ending = self.server.ending
        self.say("220 made-up")
        while line := self.rfile.readline():
            verb = line[:4].upper().strip()
            if verb == b"DATA":
                self.say("354 go on")
                body = b""
                while (part := self.rfile.readline()) != b".\r\n":
                    body += part
                if ending == "refused":
                    self.say("554 not this one")
                    continue
                self.server.kept.append(body)
                if ending == "dropped":
                    return
                if ending == "silent":
                    self.server.over.wait(30)
                    return
                self.say("250 accepted")
            elif verb == b"QUIT":
                self.say("421 too busy to say goodbye" if ending == "no goodbye" else "221 bye")
                return
            elif verb == b"RCPT" and ending == "no such person":
                self.say("550 nobody here")
            else:
                self.say("250 ok")


@pytest.fixture
def mail_server(request, monkeypatch):
    monkeypatch.setattr(smtp_imap, "TIMEOUT_SECONDS", 1)
    server = MailServer(request.param)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    account = MailAccount(
        provider="smtp", address="test.person@example.org", username="", smtp_host="127.0.0.1",
        smtp_port=server.server_address[1], smtp_security="none", imap_host="127.0.0.1",
        imap_port=1, imap_security="none",
    )  # fmt: skip
    server.transport = smtp_imap.SmtpTransport(account, "pw")
    yield server
    server.over.set()
    server.shutdown()
    server.server_close()


def two_checks(send):
    """Today's check, and the next one."""
    for _ in range(2):
        with contextlib.suppress(StealthError):
            send()
        clock.set_time(clock.now() + timedelta(hours=1))


KINDS = ["letter", "complaint", "answer", "chase", "extra address"]


def send_twice(profile, transport, kind):
    go_to(START)
    brokers = registry(email_broker())
    if kind == "letter":
        two_checks(lambda: engine.send_requests(profile, brokers, transport, sleep=NOTHING))
        return
    engine.send_requests(profile, brokers, Letters(), sleep=NOTHING)
    case = find_case(profile.conn, "acme")
    if kind == "complaint":
        go_to(START + timedelta(days=60))
        two_checks(lambda: engine.send_complaint(profile, case, transport))
    elif kind == "answer":
        transition(profile.conn, case, Status.ID_REQUESTED, reason="test")
        two_checks(lambda: responses.send_response(profile, case, transport))
    elif kind == "chase":
        transition(profile.conn, case, Status.REPLIED, reason="test")
        two_checks(lambda: responses.send_chase(profile, case, transport, actor="you"))
    else:
        profile.save_person(replace(profile.person(), emails=[*profile.person().emails, OTHER]))
        emails.queue_pairs(profile, [(case.id, OTHER)], actor="you")
        two_checks(lambda: emails.send_queued(profile, transport, NOTHING))


@pytest.mark.parametrize("mail_server", ["dropped", "silent"], indirect=True)
@pytest.mark.parametrize("kind", KINDS)
def test_an_email_the_server_took_never_goes_again_though_the_line_drops(
    profile, mail_server, kind
):
    send_twice(profile, mail_server.transport, kind)
    assert len(mail_server.kept) == 1
    [email] = unsure.find(profile)  # and the person is asked, as after a crash
    unsure.it_went(profile, email)
    assert unsure.find(profile) == [] and events.verify_chain(profile.conn)


@pytest.mark.parametrize("mail_server", ["no goodbye"], indirect=True)
def test_trouble_after_the_server_said_yes_changes_nothing(profile, mail_server):
    send_twice(profile, mail_server.transport, "letter")
    assert len(mail_server.kept) == 1 and deliveries.noted(profile.conn) == []
    assert find_case(profile.conn, "acme").status is Status.SENT


@pytest.mark.parametrize("mail_server", ["refused", "no such person"], indirect=True)
@pytest.mark.parametrize("kind", KINDS)
def test_an_email_the_server_refused_is_tried_again(profile, mail_server, kind):
    send_twice(profile, mail_server.transport, kind)
    assert mail_server.kept == [] and unsure.everywhere(profile) == []
    mail_server.ending = "fine"
    send_twice_more = {
        "letter": lambda t: engine.send_requests(
            profile, registry(email_broker()), t, sleep=NOTHING
        ),
        "complaint": lambda t: engine.send_complaint(profile, find_case(profile.conn, "acme"), t),
        "answer": lambda t: responses.send_response(profile, find_case(profile.conn, "acme"), t),
        "chase": lambda t: responses.send_chase(
            profile, find_case(profile.conn, "acme"), t, actor="you"
        ),
        "extra address": lambda t: emails.send_queued(profile, t, NOTHING),
    }[kind]
    send_twice_more(mail_server.transport)
    assert len(mail_server.kept) == 1


def test_a_server_that_cant_be_reached_got_nothing(profile):
    account = replace(profile.mail_account(), smtp_host="127.0.0.1", smtp_port=1)
    send_twice(profile, smtp_imap.SmtpTransport(account, "pw"), "letter")
    assert deliveries.noted(profile.conn) == []
    assert find_case(profile.conn, "acme").status is Status.QUEUED


class Gmail:
    """Gmail takes the message, and then `ending` happens."""

    def __init__(self, ending):
        self.ending, self.asked = ending, 0

    def __call__(self, method, url, headers, body):
        assert method == "POST"
        self.asked += 1
        if self.ending == "lost":
            raise MailConnectionError("The answer never came.")
        return self.ending, b'{"error": {"message": "made-up"}}'


def gmail_to(http):
    session = gmail_api.GmailSession(google_oauth.Client("id", "secret"), "refresh", http=http)
    session._access = "made-up"
    return gmail_api.GmailApiTransport(session)


@pytest.mark.parametrize("ending", ["lost", 500, 503, 408])
@pytest.mark.parametrize("kind", KINDS)
def test_an_email_gmail_may_have_taken_never_goes_again(profile, ending, kind):
    http = Gmail(ending)
    send_twice(profile, gmail_to(http), kind)
    assert http.asked == 1 and len(unsure.find(profile)) == 1


@pytest.mark.parametrize("ending", [400, 403, 429])
def test_an_email_gmail_refused_is_tried_again(profile, ending):
    http = Gmail(ending)
    send_twice(profile, gmail_to(http), "letter")
    assert http.asked == 2 and unsure.everywhere(profile) == []


def test_the_job_says_that_the_email_may_have_gone(world, monkeypatch):  # noqa: F811
    """The line drops, or it went and the record of it couldn't be saved."""
    monkeypatch.setattr(connection, "RECORD_WITHIN", 0.2)
    held, over, holding = threading.Event(), threading.Event(), []

    def hold():
        with world.store.open(world.id) as other:
            other.conn.execute("BEGIN IMMEDIATE")
            held.set()
            over.wait(60)
            other.conn.execute("ROLLBACK")

    class Held(Letters):
        def send(self, message, bcc=None):
            super().send(message, bcc)
            if "bolt" in message["To"]:
                raise ConnectionResetError("the line dropped")
            holding.append(threading.Thread(target=hold))
            holding[0].start()
            assert held.wait(20)

    mail = Held()
    monkeypatch.setattr(world.ws, "mail", lambda _p: (mail, None))
    for company in ("bolt", "acme"):
        url = world.post("/approve", action="approve", broker=[company]).headers["location"]
        job = world.state.jobs.wait(url.rsplit("/", 1)[1], timeout=60)
        said = " ".join([*job.lines, job.error or ""])
        assert "may have gone" in said and "inside Stealth" not in said
    over.set()
    holding[0].join(20)
    clock.set_time(NOON + LATER)
    with world.store.open(world.id) as profile:
        assert {u.case.broker_id for u in unsure.find(profile)} == {"acme", "bolt"}


def test_a_code_that_may_have_gone_still_works(world, monkeypatch):  # noqa: F811
    codes = []

    class Drops(Letters):
        def send(self, message, bcc=None):
            codes.append(message.get_content().split()[0])
            raise ConnectionResetError("the line dropped")

    monkeypatch.setattr(world.ws, "mail", lambda _p: (Drops(), Quiet()))
    world.post("/details/add", kind="email", value="other@example.org")
    got = world.post("/details/email/code", address="other@example.org")
    page = words(world.client.get(got.headers["location"].split("#")[0]))
    assert "tell whether the code went" in page
    world.post("/details/email/confirm", address="other@example.org", code=codes[0])
    with world.store.open(world.id) as profile:
        assert "other@example.org" in {
            s.address for s in emails.statuses(profile) if s.state == "verified"
        }


def test_only_the_newest_code_counts(profile):
    """The first code's email is so slow that a second is asked for, and gets there first."""
    go_to(START)
    profile.save_person(replace(profile.person(), emails=[*profile.person().emails, OTHER]))
    codes = []

    class Slow(Letters):
        def send(self, message, bcc=None):
            codes.append(message.get_content().split()[0])
            if len(codes) == 1:
                clock.set_time(clock.now() + LATER)
                emails.start_check(profile, OTHER, self)

    emails.start_check(profile, OTHER, Slow())
    assert codes[0] != codes[1]
    assert not emails.confirm(profile, OTHER, codes[0])
    assert emails.confirm(profile, OTHER, codes[1])


# 9. What the person is told, and asked -----------------------------------------------------------


def off_page(world):  # noqa: F811
    where = world.post("/settings/autopilot").headers["location"].split("#")[0]
    return words(world.client.get(where))


NOTHING_ELSE = "Stealth stopped before sending anything else."


def test_off_while_connecting_stops_the_letter(world, monkeypatch):  # noqa: F811
    """Connecting to the mail server is the slow part: Off counts until the very last moment."""
    said = []

    class Connects(Letters):
        def connect(self):
            if not said:
                said.append(off_page(world))

        def close(self):
            pass

    mail = Connects()
    hang(world, monkeypatch, mail)
    world.save(autopilot=True)
    world.check()
    world.finish()
    assert NOTHING_ELSE in said[0] and mail.to == []
    assert set(world.statuses().values()) == {Status.DRAFT}  # and they wait for the person


@pytest.mark.parametrize("moment", ["request_message", "claim"])
def test_off_as_the_letter_is_being_made_ready_stops_it(world, monkeypatch, moment):  # noqa: F811
    world.save(autopilot=True)
    where = deliveries if moment == "claim" else engine
    real, said = getattr(where, moment), []

    def off_first(*args, **kwargs):
        if not said:
            said.append(off_page(world))
        return real(*args, **kwargs)

    monkeypatch.setattr(where, moment, off_first)
    world.check()
    world.finish()
    assert NOTHING_ELSE in said[0] and world.sent_to() == []
    with world.store.open(world.id) as profile:
        assert deliveries.noted(profile.conn) == []


@pytest.mark.parametrize("theirs", [False, True])
def test_off_with_a_letter_already_on_its_way_says_so(world, monkeypatch, theirs):  # noqa: F811
    letters = HungOnce()
    hang(world, monkeypatch, letters)
    world.save(autopilot=True)
    if theirs:  # what has been handed over can't be stopped, whoever approved it
        with world.store.open(world.id) as profile:
            engine.approve(profile, ["acme"])
    world.check()
    assert letters.inside.wait(30)
    page = off_page(world)
    letters.wake.set()
    world.finish()
    assert letters.to == ["privacy@acme.example"]
    assert "Autopilot is off. One email to acme Ltd was already on its way." in page
    assert NOTHING_ELSE not in page


def test_off_puts_off_a_letter_the_person_approved(world, monkeypatch):  # noqa: F811
    """ "Stopped before sending anything else" is true of their own letters too. Nothing is lost:
    the page says that it waits, and it goes at the next check."""
    world.save(autopilot=True)
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
    real, said = deliveries.claim, []

    def off_first(*args, **kwargs):
        if not said:
            said.append(off_page(world))
        return real(*args, **kwargs)

    monkeypatch.setattr(deliveries, "claim", off_first)
    world.check()
    world.finish()
    assert NOTHING_ELSE in said[0] and world.sent_to() == []
    assert "1 email you approved yourself is still waiting, to go from the next check" in said[0]
    assert world.statuses()["acme"] is Status.QUEUED
    world.check()
    world.finish()
    assert world.sent_to() == ["acme"]


def test_a_complaint_cut_short_is_asked_about(world):  # noqa: F811
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
        engine.send_requests(
            profile, world.ws.brokers(), Letters(), sleep=NOTHING, only="acme",
            hold_for_approval=True,
        )  # fmt: skip
        clock.set_time(NOON + timedelta(days=60))
        with pytest.raises(PowerCut):
            engine.send_complaint(profile, find_case(profile.conn, "acme"), CutOff())
        assert find_case(profile.conn, "acme").complaint_on is None  # nobody knows that it went
    went_on = clock.now().date()
    clock.set_time(clock.now() + timedelta(days=1))
    assert "your formal complaint" in words(world.client.get("/needs"))
    page = words(world.client.get("/cases/acme"))
    assert "Did this email go?" in page and "Send formal complaint" not in page
    world.check()  # a check leaves it alone
    world.finish()
    assert world.sent_to() == []
    assert world.post("/cases/acme/unsure", went="yes", email=world.unsure()).status_code == 303
    with world.store.open(world.id) as profile:
        case = find_case(profile.conn, "acme")
        assert (case.status, case.complaint_on) == (Status.COMPLAINT_SENT, went_on)
        with pytest.raises(engine.ComplaintNotDueError):
            engine.send_complaint(profile, case, Letters())


def test_a_refused_complaint_is_free_to_go_though_the_note_couldnt_be_taken_away(
    profile, store, monkeypatch
):
    """The database is held just then: the note stays, and the person is asked. Not "it went"."""
    monkeypatch.setattr(connection, "RECORD_WITHIN", 0.2)
    go_to(START)
    engine.send_requests(profile, registry(email_broker()), Letters(), sleep=NOTHING)
    go_to(START + timedelta(days=60))
    with store.open(profile.id) as other:

        class Refused(Letters):
            def send(self, message, bcc=None):
                other.conn.execute("BEGIN IMMEDIATE")
                raise MailSendError("refused")

        with pytest.raises(MailSendError):
            engine.send_complaint(profile, find_case(profile.conn, "acme"), Refused())
        other.conn.execute("ROLLBACK")
    clock.set_time(clock.now() + LATER)
    assert find_case(profile.conn, "acme").complaint_on is None
    assert [u.kind for u in unsure.find(profile)] == [deliveries.COMPLAINT]


@pytest.mark.parametrize("went", ["yes", "no"])
def test_an_email_about_an_extra_address_cut_short_is_asked_about(world, went):  # noqa: F811
    tell_acme_about_another_address(world)
    with world.store.open(world.id) as profile:
        with pytest.raises(PowerCut):
            emails.send_queued(profile, CutOff(), NOTHING)
        # For the first two minutes it is only on its way.
        assert emails.unsure(profile) == [] and unsure.find(profile) == []
    clock.set_time(NOON + LATER)
    needs = words(world.client.get("/needs"))
    assert "may or may not have gone" in needs and "your other address" in needs
    assert "It went" in words(world.client.get("/cases/acme"))
    world.post("/cases/acme/unsure", went=went, email=world.unsure())
    world.check()
    world.finish()
    assert world.sent_to() == (["acme"] if went == "no" else [])
    with world.store.open(world.id) as profile:
        assert unsure.everywhere(profile) == [] and emails.queued(profile) == []


class Drops(Letters):
    """The server takes each email, and the line drops."""

    def send(self, message, bcc=None):
        super().send(message, bcc)
        raise ConnectionResetError("the line dropped")


def test_extra_emails_that_may_have_gone_count_towards_the_limit(four):
    profile = four.profile
    profile.save_person(replace(profile.person(), emails=[*profile.person().emails, OTHER]))
    emails.queue_pairs(profile, [(four.case(c).id, OTHER) for c in COMPANIES], actor="you")
    go_to(START + timedelta(days=1))
    profile.save_settings(daily_send_limit=2)
    mail = Drops()
    for _ in range(3):  # each run ends at the first that may have gone
        emails.send_queued(profile, mail, NOTHING)
    assert len(mail.to) == 2


@pytest.fixture
def from_another_address(profile):
    """acme only searched the address we wrote from, and the person has said to write again."""
    go_to(START)
    brokers = registry(email_broker())
    engine.send_requests(profile, brokers, Letters(), sleep=NOTHING)
    profile.save_person(replace(profile.person(), emails=[*profile.person().emails, ADDRESS]))
    senders.connect(
        profile, provider_account(PROVIDERS["icloud"], ADDRESS, is_own_mailbox=True), "pw"
    )
    case = find_case(profile.conn, "acme")
    process_inbox(profile, inbox(reply(case)), brokers)
    senders.queue(profile, [(case.id, ADDRESS)], actor="you")
    return profile, case


def test_a_request_from_another_address_is_only_in_doubt_after_two_minutes(from_another_address):
    profile, case = from_another_address
    mail = Drops()
    senders.send_queued(profile, lambda _a: mail, NOTHING)
    assert senders.unsure(profile) == [] and not senders.retry(profile, case, ADDRESS)
    clock.set_time(clock.now() + LATER)
    [email] = unsure.find(profile)
    assert email.kind == unsure.OTHER_ADDRESS and email.addresses == (ADDRESS,)
    senders.send_queued(profile, lambda _a: mail, NOTHING)
    assert len(mail.to) == 1


@pytest.mark.parametrize("other", ["has finished", "is still sending"])
def test_two_senders_never_send_a_request_from_another_address_twice(from_another_address, other):
    profile, _case = from_another_address
    mail = Letters() if other == "has finished" else CutOff()

    class TakenMeanwhile(Letters):
        def connect(self):  # another program does the same, just before this one
            with contextlib.suppress(PowerCut):
                senders.send_queued(profile, lambda _a: mail, NOTHING)

        def close(self):
            pass

    late = TakenMeanwhile()
    senders.send_queued(profile, lambda _a: late, NOTHING)
    assert (len(mail.to), late.to) == (1, [])


def test_a_letter_in_doubt_isnt_called_sending_soon(cut_off):
    for url in ("/cases/acme", "/cases"):
        page = words(cut_off.client.get(url))
        assert "May have gone" in page
        assert url == "/cases" or "Sending soon" not in page


def test_the_clock_put_right_after_a_crash(world):  # noqa: F811
    """The computer's clock was a year ahead when Stealth stopped, and is then put right."""
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
        clock.set_time(NOON + timedelta(days=365))
        with pytest.raises(PowerCut):
            engine.send_requests(
                profile, world.ws.brokers(), CutOff(), sleep=NOTHING, only="acme",
                hold_for_approval=True,
            )  # fmt: skip
    clock.set_time(NOON)
    assert "Did this email go?" in words(world.client.get("/cases/acme"))


def test_an_email_on_its_way_can_be_neither_asked_about_nor_skipped(world, monkeypatch):  # noqa: F811
    letters = HungOnce()
    hang(world, monkeypatch, letters)
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
        world.check()
        assert letters.inside.wait(30)
        case = find_case(profile.conn, "acme")
        assert unsure.find(profile) == [] and unsure.on_its_way(profile) == [case]
        with pytest.raises(deliveries.AlreadyGoingError):
            engine.skip(profile, "acme")
        page = world.client.get("/cases/acme").text
        assert "/skip" not in page and "/skip" in world.client.get("/cases/bolt").text
    letters.wake.set()


def test_a_chase_that_didnt_go_is_sent_again_only_on_autopilot(four):
    profile = four.profile
    case = transition(profile.conn, four.case(), Status.REPLIED, reason="test")
    with pytest.raises(PowerCut):
        responses.send_chase(profile, case, CutOff(), actor=autopilot.ACTOR)
    profile.save_settings(autopilot=False)
    go_to(START + timedelta(days=1))
    [email] = unsure.find(profile)
    assert not unsure.goes_again(profile, email)
    assert unsure.send_again(profile, email)
    last = events.for_case(profile.conn, case.id)[-1]
    assert last["type"] == "delivery_failed" and "didn't go" in last["payload"]["reason"]


# 10. A reply to an email that may have gone ------------------------------------------------------


@pytest.fixture
def echo(four):
    """A fifth company's letter reached it, and Stealth stopped before noting so."""
    four.brokers = registry(*[email_broker(c) for c in (*COMPANIES, "echo")])
    real = four.transport

    class Cut:
        wants_bcc = True

        def send(self, message, bcc=None):
            real.send(message, bcc)
            raise PowerCut

    four.transport = Cut()
    with pytest.raises(PowerCut):
        four.cycle()
    four.transport = real
    clock.set_time(clock.now() + timedelta(hours=1))
    return four


DELETED = "We have deleted all of your personal data from our systems."


def never_complained_to(w, company):
    go_to(START + timedelta(days=60))
    report = w.cycle()
    return f"{company} Ltd" not in [*report.complaints, *report.complaints_waiting]


def test_a_reply_to_a_letter_in_doubt_shows_that_it_went(echo):
    assert [u.case.broker_id for u in unsure.find(echo.profile)] == ["echo"]
    echo.reply("echo", DELETED)
    report = echo.cycle()
    assert echo.case("echo").status is Status.REMOVED
    assert report.inbox.resolved == [("echo Ltd", "They've deleted your data")]
    assert unsure.everywhere(echo.profile) == []
    shown = [e for e in events.for_case(echo.profile.conn, echo.case("echo").id)
             if e["type"] == "delivery_shown"]  # fmt: skip
    assert len(shown) == 1 and shown[0]["actor"] == "stealth"
    assert never_complained_to(echo, "echo") and events.verify_chain(echo.profile.conn)


def test_a_bounce_of_a_letter_in_doubt_shows_that_it_went(echo):
    [noted] = deliveries.noted(echo.profile.conn)
    echo.imap.add(bounce_of(noted.raw, "privacy@echo.example", day=clock.now()))
    process_inbox(echo.profile, echo.mailbox, echo.brokers)
    assert echo.case("echo").status is Status.BOUNCED
    assert unsure.everywhere(echo.profile) == []


def test_our_own_copy_isnt_an_answer(echo):
    [noted] = deliveries.noted(echo.profile.conn)
    echo.imap.add(noted.raw)
    process_inbox(echo.profile, echo.mailbox, echo.brokers)
    assert len(unsure.find(echo.profile)) == 1


def test_what_came_meanwhile_is_read_again_once_the_person_says_it_went(echo):
    """A reply that carries nothing to prove it (another subject, no reference and no Message-ID
    of ours): stored against the letter that was still "to be sent", and read as nothing."""
    answer = EmailMessage()
    answer["From"], answer["To"] = "privacy@echo.example", "test.person@example.org"
    answer["Subject"] = "Your request"
    answer["Date"], answer["Message-ID"] = format_datetime(clock.now()), "<answer@echo.example>"
    answer.set_content(DELETED)
    echo.imap.add(checked_by_gmail(answer.as_bytes(), "echo.example"))
    read_with_gmail(echo.profile)
    echo.cycle()
    assert echo.case("echo").status is Status.QUEUED
    [email] = unsure.find(echo.profile)
    unsure.it_went(echo.profile, email)
    assert echo.case("echo").status in (Status.REMOVED, Status.REPLIED)  # as a check would
    assert never_complained_to(echo, "echo") and events.verify_chain(echo.profile.conn)


def test_an_old_note_goes_when_the_case_moves_on(four):
    """An answer is cut short, and the person then records what the company said. Weeks later
    it writes again: "did this email go?" was about something long settled."""
    profile = four.profile
    case = transition(profile.conn, four.case(), Status.REPLIED, reason="test")
    with pytest.raises(PowerCut):
        responses.send_chase(profile, case, CutOff(), actor="you")
    go_to(START + timedelta(days=1))
    assert len(unsure.find(profile)) == 1
    engine.confirm(profile, "acme", "extended")
    assert deliveries.noted(profile.conn) == []  # nor is the email's text kept in it
    transition(profile.conn, four.case(), Status.REPLIED, reason="a new reply")
    assert unsure.find(profile) == []


# 11. A check that was let go of leaves the person's answers alone --------------------------------


def bounced(profile):
    broker = replace(email_broker(), domain="acme.example", email="old@acme.example")
    profile.save_settings(autopilot=True)
    case = engine.queue_one(profile, broker, actor="you", reason="test")
    case = engine.mark_sent(profile, case, engine.jurisdiction_of(profile), actor="you")
    transition(profile.conn, case, Status.BOUNCED)
    return registry(broker)


def test_a_company_skipped_while_its_website_was_read_stays_skipped(profile, store):
    brokers, site = bounced(profile), Site(privacy_page("dpo@acme.example"))

    def fetch(url):
        with store.open(profile.id) as window:
            if find_case(window.conn, "acme").status is not Status.SKIPPED:
                engine.skip(window, "acme")
        return site(url)

    report = addresses.run(profile, brokers, addresses.Lookups(fetch, FixedBlocklist()), Watch())
    case = find_case(profile.conn, "acme")
    assert case.status is Status.SKIPPED and case.contact == "old@acme.example"
    assert report.readdressed == []
    assert "readdress" not in str([e["payload"] for e in events.for_case(profile.conn, case.id)])


@pytest.mark.parametrize("skipped", [False, True])
def test_a_form_company_skipped_while_its_website_was_read_stays_skipped(profile, store, skipped):
    go_to(START)
    broker = replace(form_broker(), domain="formco.test", category="other", region="GLOBAL")
    brokers, site = registry(broker), Site(privacy_page("privacy@formco.test", "formco.test"))
    profile.save_settings(autopilot=True)
    engine.open_cases(profile, brokers, hold=True)

    def fetch(url):
        with store.open(profile.id) as window:
            if skipped and find_case(window.conn, "formco").status is not Status.SKIPPED:
                engine.skip(window, "formco")
        return site(url)

    report = reach.run(profile, brokers, addresses.Lookups(fetch, FixedBlocklist()), Watch())
    status = find_case(profile.conn, "formco").status
    if skipped:
        assert status is Status.SKIPPED and report == reach.Report()
    else:
        assert status is Status.QUEUED and report.switched == ["formco Ltd"]


def test_an_old_copy_of_a_case_changes_nothing(profile):
    go_to(START)
    engine.send_requests(profile, registry(email_broker()), Letters(), sleep=NOTHING)
    old = find_case(profile.conn, "acme")
    now = transition(profile.conn, old, Status.REPLIED, reason="test")
    before = len(events.for_case(profile.conn, old.id))
    for stale in (old, replace(now, round=now.round + 1)):
        with pytest.raises(MovedOnError):
            transition(profile.conn, stale, Status.REMOVED, reason="from an old copy")
        assert put_back(profile.conn, replace(stale, status=Status.SENT, round=99)) == now
    assert find_case(profile.conn, "acme") == now
    assert len(events.for_case(profile.conn, old.id)) == before


def test_a_reply_that_arrives_as_the_person_answers_is_kept_and_their_answer_stands(four, store):
    """The person records an answer between the check's look at the case and its change."""
    four.reply("acme", "Thank you for your email.")
    real, done = processor._record, []

    def answered_first(profile, case, *args, **kwargs):
        if not done:
            done.append(1)
            return moved(profile, case, *args, **kwargs)
        return real(profile, case, *args, **kwargs)

    def moved(profile, case, *_args, **_kwargs):
        # Nothing else can write in the middle of a step: this is as if it had just before.
        profile.conn.execute("ROLLBACK")
        engine.confirm(profile, "acme", "removed")
        profile.conn.execute("BEGIN IMMEDIATE")
        raise MovedOnError(case)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(processor, "_record", answered_first)
        process_inbox(four.profile, four.mailbox, four.brokers)
    assert done and four.case().status in (Status.REMOVED, Status.REPLIED)
    kept = "SELECT COUNT(*) FROM message WHERE direction = 'in'"
    assert four.profile.conn.execute(kept).fetchone()[0] == 1


def test_an_answer_from_an_old_page_is_a_calm_page(world, monkeypatch):  # noqa: F811
    """The case moves between the page's look at it and its change."""
    real = engine.find_case

    def stale(conn, broker_id):
        return replace(real(conn, broker_id), round=7)

    monkeypatch.setattr(engine, "find_case", stale)
    assert world.post("/cases/acme/skip").status_code == 400
    assert world.statuses()["acme"] is Status.DRAFT


# 12. A profile that a newer Stealth has used -----------------------------------------------------

NEWER = "This profile was last used by a newer Stealth. Update Stealth to open it."


@pytest.mark.parametrize("sign", ["the database", "a setting"])
def test_a_profile_from_a_newer_stealth_is_refused(world, monkeypatch, sign):  # noqa: F811
    with world.store.open(world.id) as profile:
        version = profile.conn.execute("PRAGMA user_version").fetchone()[0]
        if sign == "the database":
            profile.conn.execute(f"PRAGMA user_version = {version + 1}")
        else:
            profile.conn.execute("INSERT INTO setting VALUES ('from_a_newer_stealth', '1')")
    home = world.client.get("/")
    assert home.status_code == 400 and NEWER in home.text
    people = world.client.get("/people")
    assert people.status_code == 200
    if sign == "the database":
        assert NEWER in people.text and "Unknown person" in people.text
    world.check()  # nothing is sent, and the daily checks don't end over it
    world.finish()
    assert world.sent_to() == [] and [o.ran for o in world.outcomes] == [False]
    monkeypatch.setattr(cli_main, "_store", lambda: world.store)
    result = CliRunner().invoke(cli_main.app, ["autopilot"])
    assert result.exit_code == 1 and NEWER in result.output


# 13. Nothing a page does freezes the others ------------------------------------------------------


@pytest.fixture
def served(world):  # noqa: F811
    server = start_server(workspace=world.ws)
    with httpx.Client(base_url=server.base_url, timeout=60) as client:
        assert client.get(f"/auth?t={server.token}").status_code == 303
        client.csrf = server.dashboard.csrf
        yield client
    server.stop()


MAILBOX = {
    "address": "new@example.org", "password": "made-up", "provider": "other",
    "smtp_host": "127.0.0.1", "smtp_port": "1", "smtp_security": "none", "imap_host": "127.0.0.1",
    "imap_port": "1", "imap_security": "none", "username": "",
}  # fmt: skip
SLOW = {
    "changing the mailbox": (setup_wizard, "check_connection", "/settings/mailbox", MAILBOX),
    "setting up": (setup_wizard, "new_profile", "/setup/email", MAILBOX),
    "another address": (
        details,
        "check_connection",
        "/details/sender",
        {"address": "sam@icloud.com", "provider": "icloud", "password": "made-up-pass"},
    ),
    "a code": (emails, "start_check", "/details/email/code", {"address": "sam@icloud.com"}),
    "backing up": (backup, "back_up", "/settings/backup", {"backup_drive": "yes", "now": "yes"}),
    "looking for updates": (updates, "check", "/updates/check", {}),
    "the demo": (dashboard, "DemoWorkspace", "/demo/start", {}),
}


@pytest.mark.parametrize("what", SLOW)
def test_the_other_pages_answer_while_one_is_slow(served, world, monkeypatch, what):  # noqa: F811
    where, name, url, fields = SLOW[what]
    world.post("/details/add", kind="email", value="sam@icloud.com")
    monkeypatch.setattr(dashboard, "open_drive", lambda _p: None)
    if what == "setting up":
        fields = {**fields, "whose": "theirs"}
        for page, typed in (
            ("/setup/who", {"for": "me"}),
            ("/setup/details", {"name": "Pat Example", "email": "pat@example.org"}),
        ):
            served.post(page, data={"csrf": served.csrf, **typed})
    inside, answered = threading.Event(), threading.Event()
    seen = []

    def slow(*_args, **_kwargs):
        inside.set()
        seen.append(answered.wait(20))
        raise MailConnectionError("no answer")

    monkeypatch.setattr(where, name, slow)
    form = threading.Thread(
        target=lambda: served.post(url, data={"csrf": served.csrf, **fields}), daemon=True
    )
    form.start()
    assert inside.wait(20)
    with httpx.Client(base_url=served.base_url, cookies=served.cookies, timeout=60) as beside:
        look = threading.Thread(target=lambda: (beside.get("/status"), answered.set()), daemon=True)
        look.start()
        form.join(60)
        look.join(60)
    assert seen == [True]


# 14. The small rules that keep the rest true -----------------------------------------------------


def on_its_way(profile, transport=None, company="acme"):
    """acme's letter is cut short, and nobody has been asked about it yet."""
    with pytest.raises(PowerCut):
        engine.send_requests(
            profile, registry(email_broker(company)), transport or CutOff(), sleep=NOTHING
        )
    return find_case(profile.conn, company)


def letter_for(profile, case):
    law = engine.jurisdiction_of(profile)
    return engine.request_message(
        profile.person(), profile.mail_account(), law, contact=case.contact, tier=case.tier,
        ref=case.ref, today=clock.local_date(law.tz), details=engine.details_for(profile, case),
    )  # fmt: skip


def claim(profile, case, message=None):
    message = message or letter_for(profile, case)
    return deliveries.claim(profile.conn, case, message, kind="request", what="request", actor="x")


def queued(profile):
    go_to(START)
    engine.open_cases(profile, registry(email_broker()), hold=False)
    return find_case(profile.conn, "acme")


def test_only_the_case_as_it_stands_can_be_written_to(profile):
    old = queued(profile)
    transition(profile.conn, old, Status.DRAFT, reason="test")
    with pytest.raises(deliveries.AlreadyGoingError):
        claim(profile, old)
    assert deliveries.noted(profile.conn) == []


def test_a_note_fits_only_the_request_it_was_about(profile):
    case = queued(profile)
    note = claim(profile, case)
    assert note.still_fits(case)
    assert not note.still_fits(replace(case, round=case.round + 1))
    assert not note.still_fits(replace(case, status=Status.NEEDS_YOU))
    waiting = replace(note, case_status=Status.REPLIED)  # a reply waiting to be read
    assert waiting.still_fits(replace(case, status=Status.NEEDS_YOU))
    complaint = replace(note, what=deliveries.COMPLAINT, case_status=Status.SENT)
    for status in (Status.SENT, Status.REPLIED, Status.REFUSED, Status.NEEDS_YOU):
        assert complaint.still_fits(replace(case, status=status))
    for status in (Status.REMOVED, Status.NO_DATA, Status.SKIPPED):
        assert not complaint.still_fits(replace(case, status=status))
    assert not complaint.still_fits(replace(case, status=Status.SENT, complaint_on=START))
    # One that no longer fits holds nothing up, and nobody is asked about it.
    profile.conn.execute("UPDATE cases SET round = round + 1")
    assert deliveries.noted(profile.conn) and deliveries.under_way(profile.conn) == []


def test_an_early_email_never_takes_away_the_note_of_a_later_one(profile):
    case = queued(profile)
    first = claim(profile, case)
    deliveries.forget(profile.conn, first)
    second = claim(profile, case)
    assert not deliveries.forget(profile.conn, first)
    assert deliveries.noted(profile.conn) == [second]


def test_an_email_the_person_settled_while_it_was_going_is_filed_once(profile):
    """The person says "it went" just before the mail server says so too."""
    go_to(START)

    class Slow(Letters):
        def send(self, message, bcc=None):
            super().send(message, bcc)
            clock.set_time(clock.now() + LATER)
            [email] = unsure.find(profile)
            unsure.it_went(profile, email)

    engine.send_requests(profile, registry(email_broker()), Slow(), sleep=NOTHING)
    case = find_case(profile.conn, "acme")
    count = "SELECT COUNT(*) FROM message WHERE direction = 'out'"
    assert profile.conn.execute(count).fetchone()[0] == 1
    assert (case.status, case.round) == (Status.SENT, 1)
    delivery = replace(claim(profile, transition(profile.conn, case, Status.REPLIED)), raw=b"")
    [kept] = profile.conn.execute("SELECT rfc_message_id FROM message").fetchall()
    engine.file_delivery(profile, case, replace(delivery, message_id=kept[0]))
    assert profile.conn.execute(count).fetchone()[0] == 1


def test_an_email_that_took_long_leaves_the_persons_answer_alone(profile):
    """A chase goes while the person records what the company said: that answer stands."""
    go_to(START)
    engine.send_requests(profile, registry(email_broker()), Letters(), sleep=NOTHING)
    case = transition(profile.conn, find_case(profile.conn, "acme"), Status.ID_REQUESTED)

    class Slow(Letters):
        def send(self, message, bcc=None):
            super().send(message, bcc)
            engine.confirm(profile, "acme", "removed")

    responses.send_response(profile, case, Slow())
    assert find_case(profile.conn, "acme").status is Status.REMOVED
    count = "SELECT COUNT(*) FROM message WHERE direction = 'out'"
    assert profile.conn.execute(count).fetchone()[0] == 2  # it went, so its copy is kept


def test_a_company_with_an_email_on_its_way_isnt_even_written_to(profile, monkeypatch):
    go_to(START)
    on_its_way(profile)
    mail = Letters()
    monkeypatch.setattr(engine, "request_message", lambda *_a, **_k: pytest.fail("wrote it"))
    report = engine.send_requests(profile, registry(email_broker()), mail, sleep=NOTHING)
    assert (mail.to, report.sent, report.failed) == ([], [], [])


def test_the_complaint_that_overtook_this_one_is_named(profile):
    """Two windows, one complaint: the second is told what happened, not that it failed."""
    go_to(START)
    engine.send_requests(profile, registry(email_broker()), Letters(), sleep=NOTHING)
    go_to(START + timedelta(days=60))
    case, mail = find_case(profile.conn, "acme"), Letters()

    class Overtaken(Letters):
        def connect(self):
            engine.send_complaint(profile, case, mail)

        def close(self):
            pass

    late = Overtaken()
    with pytest.raises(engine.ComplaintNotDueError):
        engine.send_complaint(profile, case, late)
    assert (len(mail.to), late.to) == (1, [])


def test_the_phone_answer_goes_once_though_two_senders_overlap(profile, monkeypatch):
    """The one answer that leaves the case as it was: both saw it was due before either sent."""
    go_to(START)
    engine.send_requests(profile, registry(email_broker()), Letters(), sleep=NOTHING)
    case, mail = find_case(profile.conn, "acme"), Letters()
    monkeypatch.setattr(responses, "phone_allowed", lambda *_a: True)
    monkeypatch.setattr(responses, "follow_up_message", lambda p, c, _k: letter_for(p, c))
    responses.send_follow_up(profile, case, "phone", mail, actor=autopilot.ACTOR)
    with pytest.raises(deliveries.AlreadyGoingError):
        responses.send_follow_up(profile, case, "phone", mail, actor=autopilot.ACTOR)
    assert len(mail.to) == 1


def test_autopilot_leaves_emails_that_are_under_way(four):
    profile = four.profile
    four.reply("acme", VERIFY_IDENTITY)
    real, four.transport = four.transport, CutOff()
    with pytest.raises(PowerCut):
        four.cycle()
    four.transport = real
    assert followups.due(profile) == []
    profile.conn.execute("DELETE FROM delivery")
    assert [f.case.broker_id for f in followups.due(profile)] == ["acme"]  # the note held it


def test_standing_down_leaves_a_letter_that_is_under_way(profile):
    go_to(START)
    profile.save_settings(autopilot=True)
    queued_one = engine.queue_one(profile, email_broker(), actor=autopilot.ACTOR, reason="test")
    claim(profile, queued_one)
    assert autopilot.lined_up(profile)[0] == [] and autopilot.stand_down(profile) == []
    assert find_case(profile.conn, "acme").status is Status.QUEUED
    clock.set_time(clock.now() + LATER)
    [email] = unsure.find(profile)
    unsure.it_went(profile, email)  # and it is still Autopilot's in the history
    assert [d.case.broker_id for d in autopilot.sent_automatically(profile)] == ["acme"]


def test_autopilots_email_that_went_after_all_is_on_its_record(four):
    """Which is what stops a second one, and what the history shows as sent automatically."""
    profile = four.profile
    four.reply("acme", VERIFY_IDENTITY)
    real, four.transport = four.transport, CutOff()
    with pytest.raises(PowerCut):
        four.cycle()
    four.transport = real
    go_to(START + timedelta(days=1))
    [email] = unsure.find(profile)
    assert not followups._already(profile, email.case, email.kind)
    unsure.it_went(profile, email)
    assert followups._already(profile, email.case, email.kind)


def test_the_database_helpers_leave_things_as_they_were(profile):
    conn = profile.conn
    usual = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    with pytest.raises(RuntimeError), connection.patient(conn), connection.one_step(conn):
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] != usual
        conn.execute("INSERT INTO email_code_send VALUES ('x', 'y')")
        raise RuntimeError
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == usual
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM email_code_send").fetchone()[0] == 0


@pytest.mark.parametrize("moment", ["before it is saved", "before the file goes"])
def test_a_newer_press_of_off_counts(world, monkeypatch, moment):  # noqa: F811
    """While a check saves "off", the person presses On, and then Off again."""
    world.save(autopilot=True)
    with world.store.open(world.id) as check:
        check.hold_autopilot_off()
        name = "_save_off" if moment == "before it is saved" else "_take_off_file_away"
        real, done = getattr(Profile, name), []

        def press_first(self):
            if self is check and not done:
                done.append(1)
                world.save(autopilot=True)
                with world.store.open(world.id) as window:
                    window.hold_autopilot_off()
            return real(self)

        monkeypatch.setattr(Profile, name, press_first)
        check.settle_autopilot_off()
    assert done and not world.settings().autopilot


@pytest.mark.parametrize("last", ["on", "off"])
@pytest.mark.parametrize("step", ["_save_off", "_store_settings", "_take_off_file_away"])
def test_stopped_while_switching_on_or_off_leaves_it_off(world, monkeypatch, step, last):  # noqa: F811
    """Autopilot is off. Stealth stops part-way through a press: never on without a full "on"."""
    with world.store.open(world.id) as profile:
        profile.save_settings(autopilot=last == "off")
        profile.hold_autopilot_off()

        def cut(*_args):
            raise PowerCut

        with monkeypatch.context() as patch:
            patch.setattr(Profile, step, cut)
            with pytest.raises(PowerCut):
                profile.save_settings(autopilot=last == "on")
    assert not world.settings().autopilot


def test_off_is_never_said_before_it_is_kept(world, monkeypatch):  # noqa: F811
    """Neither the disk nor the database takes it: the page says "not yet", not "off"."""

    def refused(_self):
        raise PermissionError("read-only")

    world.save(autopilot=True)
    monkeypatch.setattr(Profile, "hold_autopilot_off", refused)
    with world.store.open(world.id) as other:
        other.conn.execute("BEGIN IMMEDIATE")
        shown_calmly(world.post("/settings/autopilot"))
        assert world.id in world.ws.switched_off  # a check hears of it all the same
        other.conn.execute("ROLLBACK")
    deadline = time.monotonic() + 30
    while world.settings().autopilot and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not world.settings().autopilot  # saved as soon as it could be
    world.save(autopilot=True)
    assert world.post("/settings/autopilot").status_code == 303  # no file, but the database can
    assert not world.settings().autopilot


def test_the_next_look_saves_off_even_if_no_check_is_due(world):  # noqa: F811
    world.save(autopilot=True, auto_run=False)
    with world.store.open(world.id) as profile:
        profile.hold_autopilot_off()
    world.check()
    world.finish()
    row = "SELECT value FROM setting WHERE key = 'autopilot'"
    with world.store.open(world.id) as profile:
        assert profile.conn.execute(row).fetchone()[0] == "false"
        assert not (profile.folder / AUTOPILOT_OFF_FILE).exists()


def test_on_again_before_the_letters_are_handed_back_keeps_them(world):  # noqa: F811
    world.save(autopilot=True)
    with world.store.open(world.id) as profile:
        queue(profile, "acme", autopilot.ACTOR)
    hold = world.ws.lock.take("Something else")
    world.post("/settings/autopilot")
    world.save(autopilot=True)
    hold.release()
    for thread in threading.enumerate():
        if thread.name == "stealth-stand-down":
            thread.join(30)
            assert not thread.is_alive()
    assert world.statuses()["acme"] is Status.QUEUED


@pytest.mark.parametrize("error", [MailAuthError("no"), MailSendError("no")])
def test_a_check_let_go_of_isnt_todays_whatever_error_it_ends_with(world, monkeypatch, error):  # noqa: F811
    now = hang(world, monkeypatch, Letters())

    class Late:
        def fetch_since(self, _since):
            now.now += STUCK_AFTER + 1
            world.ws.lock.take().release()
            raise error

    monkeypatch.setattr(world.ws, "mail", lambda _p: (Letters(), Late()))
    world.check()
    world.finish()
    assert world.settings().last_auto_run is None and [o.ran for o in world.outcomes] == [False]
    assert world.scheduler._retry_at[world.id] > clock.now()  # and not again straight away


def test_a_replaced_thread_does_nothing_more(world, monkeypatch):  # noqa: F811
    letters = HungOnce()
    now = hang(world, monkeypatch, letters)
    world.save(autopilot=True)
    daily, later = world.scheduler, []
    monkeypatch.setattr(daily, "_back_up", lambda *_a: later.append(threading.current_thread()))
    monkeypatch.setattr(daily, "_loop", lambda: None)  # what takes over has nothing to do here
    stuck = daily._thread = threading.Thread(target=daily.tick)
    stuck.start()
    assert letters.inside.wait(30)
    now.now += STUCK_AFTER + 1
    assert daily.replace_if_stuck()
    assert daily._retry_at[world.id] == clock.now() + scheduler_module.RETRY_AFTER
    letters.wake.set()
    stuck.join(30)
    assert not stuck.is_alive() and later == []
    assert letters.to == ["privacy@acme.example"]
