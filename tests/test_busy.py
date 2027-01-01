"""Using Stealth while it works by itself: nothing the person does is refused or lost.

A daily check can last many minutes. Settings save straight away, everything else goes in a gap
between two emails or waits on the same page, and switching Autopilot off stops the check before
its next letter. All with made-up data and mail servers on this computer.
"""

import logging
import re
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from stealth import autopilot, unsure
from stealth.cases import engine
from stealth.cases.state import Status, all_cases, find_case, transition
from stealth.core import clock
from stealth.core.errors import MailConnectionError
from stealth.core.logging_scrub import clear_known_values
from stealth.core.watch import READING, SENDING, Stopped, Watch, still_working
from stealth.custom.blocklist import FixedBlocklist
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp
from stealth.profiles.models import MailAccount, Person
from stealth_app import app_update, autostart, updates
from stealth_app.scheduler import STARTUP_GRACE, Scheduler
from stealth_app.server import create_app, start_server
from stealth_app.turn import STUCK_AFTER, WANT_LASTS, BusyError, Turn, in_words
from stealth_app.workspace import RealWorkspace
from tests.helpers import email_broker, form_broker, registry

NOON = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
TOKEN = "t" * 43
PORT = 50129
PASSWORD = "pw"
COMPANIES = ("acme", "bolt", "crane", "delta")
PAGES = (
    "/", "/cases", "/brokers", "/scan", "/protect", "/needs", "/reports", "/settings", "/help",
)  # fmt: skip
CALM = "Stealth is"


@pytest.fixture(autouse=True)
def _forget_scrub_values():
    yield
    clear_known_values()


class Paced(RealWorkspace):
    """The real workspace with test companies, whose waits between emails last until told."""

    def __init__(self, store, brokers):
        super().__init__(store)
        self._brokers = brokers
        self.waiting = threading.Event()  # set while a check is between two emails
        self.go = threading.Event()  # set to let it carry on
        self.go.set()

    def sleep(self, seconds):
        self.waiting.set()
        assert self.go.wait(30)

    def blocklist(self):
        return FixedBlocklist(set())

    def fetch(self, url):
        raise MailConnectionError("no websites in this test")


class World:
    """One person, their mail servers, the app's pages and its daily check."""

    def __init__(self, store, smtp, imap):
        self.store, self.smtp = store, smtp
        brokers = [email_broker(c) for c in COMPANIES]
        self.ws = Paced(store, registry(*brokers, form_broker()))
        self.id, _code = store.create()
        with store.open(self.id) as profile:
            profile.save_person(
                Person(display_name="Sam Sample", names=["Sam Sample"], emails=["sam@example.org"])
            )
            profile.save_mail_account(
                MailAccount(
                    provider="smtp",
                    address="sam@example.org",
                    smtp_host="127.0.0.1",
                    smtp_port=smtp.port,
                    smtp_security="none",
                    imap_host="127.0.0.1",
                    imap_port=imap.port,
                    imap_security="none",
                    username="sam@example.org",
                ),
                password=PASSWORD,
            )
            profile.save_settings(autopilot_explained=True)
            engine.open_cases(profile, self.ws.brokers(), hold=True)
        app = create_app(TOKEN, PORT, workspace=self.ws)
        self.state = app.state.dashboard
        self.client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
        assert self.client.get("/auth", params={"t": TOKEN}).status_code == 303
        self.scheduler = Scheduler(self.ws, now=clock.now)
        self.scheduler.started -= STARTUP_GRACE
        self.outcomes = []
        self.thread = None

    def post(self, url, **fields):
        return self.client.post(url, data={"csrf": self.state.csrf, **fields})

    def unsure(self, broker="acme"):
        """The email the page asks about now: "Did this email go?"."""
        with self.store.open(self.id) as profile:
            return next(u.mark for u in unsure.every(profile) if u.case.broker_id == broker)

    def settings(self):
        with self.store.open(self.id) as profile:
            return profile.settings()

    def save(self, **changes):
        with self.store.open(self.id) as profile:
            profile.save_settings(**changes)

    def statuses(self):
        with self.store.open(self.id) as profile:
            return {
                c.broker_id: c.status for c in all_cases(profile.conn) if c.broker_id != "formco"
            }

    def sent_to(self):
        return [d.recipients[0].split("@")[1].split(".")[0] for d in self.smtp.delivered]

    def check(self):
        """A daily check, on its own thread as in the app."""
        self.thread = threading.Thread(target=lambda: self.outcomes.extend(self.scheduler.tick()))
        self.thread.start()

    def check_until_between_letters(self):
        self.ws.go.clear()
        self.check()
        assert self.ws.waiting.wait(30)
        assert len(self.smtp.delivered) == 1

    def finish(self):
        self.ws.go.set()
        self.thread.join(30)
        assert not self.thread.is_alive()


@pytest.fixture
def world(store, monkeypatch, tmp_path):
    monkeypatch.setattr(autostart, "set_enabled", lambda _on: None)
    clock.set_time(NOON)
    with LocalSmtp(password=PASSWORD) as smtp, LocalImap(PASSWORD) as imap:
        world = World(store, smtp, imap)
        yield world
        if world.thread is not None:
            world.finish()


def shown_calmly(response):
    assert response.status_code == 409, response.text[:300]
    main = response.text[response.text.index("<main") :]
    assert 'role="alert"' not in main and "circle-alert" not in main
    assert "didn't work" not in response.text and "busy with something" not in response.text
    return main


# 1. Saving a setting ------------------------------------------------------------------------------

SAVES = {
    "daily check": (
        "/settings/automation",
        {"auto_run": "yes", "hour": "14"},
        lambda s: s.auto_run_hour == 14,
    ),
    "autopilot on": (
        "/settings/autopilot",
        {"autopilot": "yes", "autopilot_from": "2027-02-01"},
        lambda s: s.autopilot and s.autopilot_from == "2027-02-01",
    ),
    "autopilot off": ("/settings/autopilot", {}, lambda s: not s.autopilot),
    "autopilot chosen": (
        "/autopilot/choose",
        {"autopilot": "yes"},
        lambda s: s.autopilot and s.autopilot_explained,
    ),
    "autopilot declined": (
        "/autopilot/choose",
        {"autopilot": "no"},
        lambda s: not s.autopilot and s.autopilot_explained,
    ),
    "complaints": (
        "/settings/complaints",
        {"auto_complaints": "yes"},
        lambda s: s.auto_complaints,
    ),
    "backups": ("/settings/backup", {}, lambda s: not s.backup_drive),
    "web forms": ("/settings/forms", {"forms": "off"}, lambda s: s.forms == "off"),
}


@pytest.fixture(params=["between two steps", "in a real check"])
def checking(world, request, monkeypatch):
    """A check has the turn: one that says so, or a real one stuck reading the mailbox."""
    if request.param == "between two steps":
        with world.ws.lock.take(READING):
            yield world
        return
    reading, carry_on = threading.Event(), threading.Event()

    class SlowMailbox:
        def fetch_since(self, _since):
            reading.set()
            assert carry_on.wait(30)
            return []

    monkeypatch.setattr(world.ws, "mail", lambda _profile: (None, SlowMailbox()))
    world.check()
    assert reading.wait(30)
    yield world
    world.save(auto_run=False, autopilot=False)
    carry_on.set()


@pytest.mark.parametrize("name", SAVES)
def test_every_setting_saves_during_a_check(checking, name):
    url, fields, saved = SAVES[name]
    # The other way round first, so it's this save that is seen.
    checking.save(
        autopilot=name in ("autopilot off", "autopilot declined"),
        autopilot_explained="autopilot_" in name,
        backup_drive=True,
    )
    response = checking.post(url, **fields)
    assert response.status_code == 303, response.text[:300]
    assert saved(checking.settings())
    page = checking.client.get(response.headers["location"].split("#")[0])
    assert page.status_code == 200 and "didn't work" not in page.text


def test_web_forms_for_one_company_switch_during_a_check(checking, monkeypatch):
    from stealth.forms import flow

    monkeypatch.setattr(flow, "AVAILABLE", True)
    checking.save(forms="show")
    assert checking.post("/cases/formco/forms").status_code == 303
    assert checking.settings().forms_off == ["formco"]


def test_updates_and_colours_save_during_a_check(checking):
    assert checking.post("/settings/updates").status_code == 303
    assert not updates.load().enabled
    assert checking.post("/settings/theme", theme="dark").status_code == 303


def test_saved_says_when_it_counts_from(world):
    def note(url, **fields):
        page = world.client.get(world.post(url, **fields).headers["location"]).text
        return re.sub(r"<[^>]+>", "", re.search(r'<span class="saved".*?</span>', page, re.S)[0])

    with world.ws.lock.take(READING):
        assert "Saved. It applies from the next check." in note(
            "/settings/automation", auto_run="yes", hour="9"
        )
        assert "Saved. It applies from now on." in note(
            "/settings/complaints", auto_complaints="yes"
        )
    assert note("/settings/complaints", auto_complaints="yes").strip() == "Saved"


def test_a_setting_waits_calmly_if_the_database_is_being_written_to(world):
    with world.store.open(world.id) as other:
        other.conn.execute("BEGIN IMMEDIATE")
        response = world.post("/settings/complaints", auto_complaints="yes")
        main = shown_calmly(response)
        assert 'name="auto_complaints" value="yes"' in main
        other.conn.execute("COMMIT")
    assert world.post("/settings/complaints", auto_complaints="yes").status_code == 303


# 2. Everything else: a gap, or a calm page ------------------------------------------------------


def test_an_email_added_at_a_bad_moment_is_kept_and_goes_in_when_it_can(world):
    typed = 'o\'brien+"x"<b>@example.org'
    with world.ws.lock.take(READING):
        main = shown_calmly(world.post("/details/add", kind="email", value="other@example.org"))
        assert "Stealth is checking for replies (usually under a minute)." in main
        assert 'name="kind" value="email"' in main
        assert 'name="value" value="other@example.org"' in main
        assert 'action="/details/add"' in main and "Try again" in main
        main = shown_calmly(world.post("/details/add", kind="email", value=typed))
        assert "<b>" not in main  # escaped, like anything typed
    fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', main))
    assert set(fields) == {"csrf", "kind", "value"}
    assert (
        world.post("/details/add", kind="email", value="other@example.org").headers["location"]
        == "/details?note=added"
    )


def test_a_repeated_field_is_kept_whole(world):
    with world.ws.lock.take(SENDING):
        main = shown_calmly(world.post("/approve", broker=["acme", "bolt"], action="approve"))
    assert 'name="broker" value="acme"' in main and 'name="broker" value="bolt"' in main
    assert "data-alone" in main  # letters aren't sent in the middle of a check


@pytest.mark.parametrize(
    ("url", "fields"),
    [
        ("/details/email/confirm", {"address": "sam@example.org", "code": "918273"}),
        ("/protect/breaches/key", {"api_key": "made-up-key-918273"}),
        ("/settings/mailbox", {"address": "sam@example.org", "password": "abcd-918273"}),
    ],
)
def test_passwords_and_codes_never_go_back_into_a_page(world, url, fields):
    extra = {} if "mailbox" not in url else {
        "smtp_host": "127.0.0.1", "smtp_port": "1", "smtp_security": "starttls",
        "imap_host": "127.0.0.1", "imap_port": "1", "imap_security": "ssl",
        "provider": "other", "username": "sam@example.org",
    }  # fmt: skip
    with world.ws.lock.take(READING):
        main = shown_calmly(world.post(url, **fields, **extra))
    assert "918273" not in main and "Go back" in main and "Try again" not in main


def test_an_email_added_between_two_letters_is_in_the_next_one(world):
    world.save(autopilot=True)
    world.check_until_between_letters()
    response = world.post("/details/add", kind="email", value="other@example.org")
    assert response.status_code == 303, response.text[:300]
    world.finish()
    first, second = world.smtp.delivered[:2]
    assert "other@example.org" not in first.message.get_content()
    assert "other@example.org" in second.message.get_content()
    assert sorted(world.sent_to()) == sorted(COMPANIES)


def test_letters_and_a_second_check_wait_for_the_whole_check(world):
    world.save(autopilot=True)
    world.check_until_between_letters()
    for url, fields in [
        ("/cycle", {}),
        ("/approve", {"broker": "bolt", "action": "approve"}),
        ("/people/delete", {"profile": world.id, "confirm": "DELETE"}),
    ]:
        assert "data-alone" in shown_calmly(world.post(url, **fields))
    assert world.id in world.store.list_ids()
    now = world.client.get("/status").json()
    assert (now["busy"], now["doing"]) == (False, SENDING)  # a page action could go now
    assert world.client.get("/status?alone=1").json()["busy"] is True
    world.finish()
    assert sorted(world.sent_to()) == sorted(COMPANIES)  # and nobody was written to twice


# 3. Switching Autopilot off ---------------------------------------------------------------------


@pytest.mark.parametrize("url", ["/settings/autopilot", "/autopilot/choose"])
def test_autopilot_off_stops_a_check_before_its_next_letter(world, url):
    world.save(autopilot=True, autopilot_explained=False)
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["delta"])  # the person said yes to this one
    world.check_until_between_letters()
    response = world.post(url)
    assert response.status_code == 303
    page = world.client.get(response.headers["location"].split("#")[0]).text
    assert "Autopilot is off. Stealth stopped before sending anything else." in page
    world.finish()
    assert len(world.smtp.delivered) == 1
    first = world.sent_to()[0]
    held = {c: s for c, s in world.statuses().items() if c not in (first, "delta")}
    assert set(held.values()) == {Status.DRAFT}
    [outcome] = world.outcomes
    assert "Autopilot was switched off" in outcome.result
    assert world.settings().last_auto_run is None  # today's check isn't done

    [outcome] = world.scheduler.tick()  # an ordinary check, with Autopilot off
    assert outcome.ran and world.settings().last_auto_run == NOON.isoformat()
    assert set(world.sent_to()) == {first, "delta"} and len(world.smtp.delivered) <= 2
    assert world.statuses()["delta"] is Status.SENT


def test_check_now_says_that_autopilot_stopped_it(world):
    world.save(autopilot=True)
    world.ws.go.clear()
    job_id = world.post("/cycle").headers["location"].rsplit("/", 1)[1]
    assert world.ws.waiting.wait(30)
    world.post("/settings/autopilot")
    world.ws.go.set()
    job = world.state.jobs.wait(job_id)
    assert job.state == "done" and len(world.smtp.delivered) == 1
    assert job.lines[-1] == (
        "Autopilot was switched off, so Stealth stopped before sending anything else."
    )


def test_autopilot_off_works_even_if_it_cant_be_saved_yet(world):
    world.save(autopilot=True)
    world.check_until_between_letters()
    with world.store.open(world.id) as other:
        other.conn.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        assert world.post("/settings/autopilot").status_code == 303
        assert time.monotonic() - started < 3  # it didn't wait for the database
        assert world.id in world.ws.switched_off
        other.conn.execute("COMMIT")
    world.finish()
    assert len(world.smtp.delivered) == 1
    deadline = time.monotonic() + 10
    while world.id in world.ws.switched_off and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not world.settings().autopilot and world.id not in world.ws.switched_off


@pytest.mark.parametrize("url", ["/settings/autopilot", "/autopilot/choose"])
def test_a_mistyped_date_never_keeps_autopilot_on(world, url):
    world.save(autopilot=True, autopilot_from="2027-02-01")
    assert world.post(url, autopilot_from="soon").status_code == 303
    assert not world.settings().autopilot and world.settings().autopilot_from == "2027-02-01"
    assert world.post(url, autopilot="yes", autopilot_from="soon").status_code == 400


def test_autopilot_back_on_isnt_undone_by_a_late_save(world):
    world.save(autopilot=True)
    world.ws.switched_off.press(world.id)
    assert world.post("/settings/autopilot", autopilot="yes").status_code == 303
    world.ws.switched_off.save_later(lambda: world.save(autopilot=False), world.id).join(10)
    assert world.settings().autopilot


def test_a_new_mailbox_part_way_ends_the_check(world):
    """The connection in hand is to the old mailbox: no letter goes from there any more."""
    world.save(autopilot=True)
    world.check_until_between_letters()
    with world.store.open(world.id) as profile:
        account = profile.mail_account()
        profile.save_mail_account(
            MailAccount(**{**vars(account), "address": "new@example.org"}), password=PASSWORD
        )
    world.finish()
    assert len(world.smtp.delivered) == 1
    assert "mailbox" in world.outcomes[0].result


def queue(profile, broker_id, actor):
    case = find_case(profile.conn, broker_id)
    return transition(profile.conn, case, Status.QUEUED, actor=actor, reason="test")


def test_standing_down_only_touches_what_autopilot_lined_up(world):
    with world.store.open(world.id) as profile:
        queue(profile, "acme", autopilot.ACTOR)
        queue(profile, "bolt", "you")
        crane, delta = (find_case(profile.conn, c) for c in ("crane", "delta"))
        for case, actor in ((crane, autopilot.ACTOR), (delta, "you")):
            profile.conn.execute(
                "INSERT INTO sender_request (case_id, address, state, queued_at) "
                "VALUES (?, 'other@example.org', 'queued', ?)",
                (case.id, NOON.isoformat()),
            )
            events.append(
                profile.conn,
                "sender_request_queued",
                case_id=case.id,
                actor=actor,
                addresses=["other@example.org"],
            )
        assert sorted(autopilot.stand_down(profile)) == ["acme Ltd", "crane Ltd"]
        assert find_case(profile.conn, "acme").status is Status.DRAFT
        assert find_case(profile.conn, "bolt").status is Status.QUEUED
        left = profile.conn.execute("SELECT case_id FROM sender_request").fetchall()
        assert [row["case_id"] for row in left] == [delta.id]
        assert autopilot.stand_down(profile) == []  # safe to call again
        assert events.verify_chain(profile.conn)


# 4. Looking again before each letter ------------------------------------------------------------


class Letters:
    wants_bcc = False

    def __init__(self):
        self.to = []

    def send(self, message, bcc=None):
        self.to.append(message["To"])


class Between(Watch):
    """Does something in the first gap between two letters."""

    def __init__(self, action):
        super().__init__()
        self.action = action

    def pause(self, seconds=None):
        if seconds is not None and self.action:
            action, self.action = self.action, None
            action()


@pytest.mark.parametrize("change", ["skipped", "smaller limit", "put off"])
def test_a_letter_that_shouldnt_go_any_more_doesnt(world, change):
    letters = Letters()
    with world.store.open(world.id) as profile:
        actor = autopilot.ACTOR if change == "put off" else "you"
        profile.save_settings(autopilot=True)
        for company in COMPANIES:
            queue(profile, company, actor)

        def act():
            if change == "skipped":
                engine.skip(profile, "bolt")
            elif change == "smaller limit":
                profile.save_settings(daily_send_limit=1)
            else:
                profile.save_settings(autopilot_from="2027-02-01")

        report = engine.send_requests(
            profile,
            world.ws.brokers(),
            letters,
            sleep=lambda _s: None,
            hold_for_approval=True,
            watch=Between(act),
        )
    left = {"skipped": 3, "smaller limit": 1, "put off": 1}[change]
    assert len(letters.to) == left
    assert "privacy@bolt.example" not in letters.to
    assert report.held_back == (3 if change == "smaller limit" else 0)


# 5. A check that got stuck ----------------------------------------------------------------------


class FakeTime:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def ticking():
    now = FakeTime()
    return now, Turn(now)


def test_a_stuck_holder_is_let_go_of(ticking, caplog):
    now, turn = ticking
    stuck = turn.take("Looking up secret-company.example")
    now.now += STUCK_AFTER
    assert turn.take() is None  # not yet
    now.now += 1
    with caplog.at_level(logging.WARNING):
        fresh = turn.claim("Saving")
    assert "let go of a turn" in caplog.text and "secret-company" not in caplog.text
    for act in (stuck.check, stuck.pause):
        with pytest.raises(Stopped):
            act()
    stuck.release()
    assert turn.take() is None  # still the new one's
    fresh.release()
    assert turn.take() is not None


def test_any_sign_of_life_counts(ticking):
    now, turn = ticking
    with turn.take(READING) as hold:
        for act in (
            hold.beat,
            still_working,  # what the mailbox readers call, from deep inside
            lambda: hold.say(SENDING),
            lambda: hold.progress(1, 2, 3),
            hold.check,
            hold.pause,
        ):
            now.now += STUCK_AFTER - 1
            act()
            assert turn.take() is None


def test_an_update_is_never_let_go_of(ticking):
    now, turn = ticking
    turn.take("Updating to Stealth 9.9", patience=None)
    now.now += 24 * 3600
    assert turn.take() is None and turn.status().busy


def test_the_update_job_has_all_the_time_it_needs(world, monkeypatch):
    monkeypatch.setattr(app_update, "supported", lambda: True)
    monkeypatch.setattr(updates, "newer_app", lambda _state: "9.9.9")
    installing, done = threading.Event(), threading.Event()
    installs = []
    monkeypatch.setattr(
        app_update, "install", lambda *_a: (installs.append(1), installing.set(), done.wait(30))
    )
    response = world.post("/updates/install", version="9.9.9")
    assert installing.wait(30)
    try:
        assert world.ws.lock.holder.patience is None
        assert world.post("/updates/install", version="9.9.9").status_code == 409  # pressed twice
        assert installs == [1]
    finally:
        done.set()
    world.state.jobs.wait(response.headers["location"].rsplit("/", 1)[1])


def test_the_person_is_never_locked_out(world, monkeypatch):
    """A check stops answering for good: the next thing they do still works."""
    world.ws.lock.now = now = FakeTime()
    world.save(autopilot=True)
    reading, wake = threading.Event(), threading.Event()

    class Hung:
        def fetch_since(self, _since):
            reading.set()
            assert wake.wait(30)
            return []

    transport = Letters()
    monkeypatch.setattr(world.ws, "mail", lambda _profile: (transport, Hung()))
    world.check()
    assert reading.wait(30)
    assert world.post("/details/add", kind="email", value="b@example.org").status_code == 409
    now.now += STUCK_AFTER + 1
    assert world.client.get("/status").json()["busy"] is False
    assert world.post("/details/add", kind="email", value="b@example.org").status_code == 303
    wake.set()
    world.finish()
    assert transport.to == []  # it woke up, found it had been let go of, and sent nothing
    assert [o.ran for o in world.outcomes] == [False]
    assert world.settings().last_auto_run is None


def test_a_stuck_job_is_over_as_far_as_the_pages_know(world):
    world.ws.lock.now = now = FakeTime()
    going, wake = threading.Event(), threading.Event()
    job = world.state.jobs.start(world.ws, "Reading", lambda _j: (going.set(), wake.wait(30)))
    assert going.wait(30) and world.state.jobs.running() is job
    now.now += STUCK_AFTER + 1
    assert world.state.jobs.running() is None
    assert job.state == "failed" and "took too long" in job.error
    wake.set()


# 6. Taking turns --------------------------------------------------------------------------------


def test_status_never_opens_a_profile(world, monkeypatch):
    monkeypatch.setattr(world.store, "open", lambda *_a: pytest.fail("opened a profile"))
    monkeypatch.setattr(world.store, "list_ids", lambda *_a: pytest.fail("read the profiles"))
    idle = world.client.get("/status").json()
    assert (idle["busy"], idle["doing"], idle["left"]) == (False, None, "")
    with world.ws.lock.take(SENDING) as hold:
        hold.progress(2, 8, 22)
        now = world.client.get("/status?want=1").json()
    assert (now["busy"], now["doing"], now["left"]) == (True, SENDING, "about 2 minutes")


def test_status_needs_the_session(world):
    stranger = TestClient(world.client.app, base_url=f"http://127.0.0.1:{PORT}")
    assert stranger.get("/status").status_code == 401


def test_a_holder_that_gave_way_stays_out_while_a_page_wants_in():
    turn = Turn()
    hold = turn.take(SENDING)
    turn.want()
    back = []
    thread = threading.Thread(target=lambda: (hold.pause(), back.append(time.monotonic())))
    started = time.monotonic()
    thread.start()
    while turn.status().busy:
        time.sleep(0.01)
    time.sleep(0.6)
    assert back == [] and turn.status().doing == SENDING  # still named, though it gave way
    with turn.claim():  # the page's action: now it needn't be kept waiting any longer
        assert back == []
    thread.join(10)
    assert back and back[0] - started < WANT_LASTS


def test_a_waiter_gets_in_at_the_next_pause_every_time():
    turn = Turn()
    hold = turn.take(SENDING)
    for _ in range(50):
        got_in = threading.Event()

        def waiter(got_in=got_in):
            with turn:
                got_in.set()

        thread = threading.Thread(target=waiter)
        thread.start()
        while not turn.wanted():
            time.sleep(0.001)
        hold.pause()
        assert got_in.is_set()  # in and out again before the holder carried on
        thread.join(10)
        assert turn.take() is None  # and the turn is the holder's again


def test_nothing_that_must_be_alone_goes_in_a_gap():
    turn = Turn()
    hold = turn.take(SENDING)

    def in_the_gap(_seconds):
        assert turn.take(alone=True) is None
        with pytest.raises(BusyError) as refused:
            turn.claim(alone=True)
        assert refused.value.alone and refused.value.status.doing == SENDING
        assert not turn.wanted()  # and doesn't keep the holder waiting for nothing
        other = turn.take()
        assert other is not None
        other.release()

    hold.pause(0.1, in_the_gap)
    hold.release()
    assert turn.take(alone=True) is not None


def test_how_long_is_left_in_words(ticking):
    now, turn = ticking
    assert [in_words(s) for s in (-5, 49, 60, 89, 100, 600)] == [
        "less than a minute", "less than a minute", "about a minute", "about a minute",
        "about 2 minutes", "about 10 minutes",
    ]  # fmt: skip
    hold = turn.take(READING)
    assert turn.status().left == "usually under a minute"
    now.now += 61
    assert turn.status().left == ""  # no telling, so it doesn't pretend
    now.now += 119
    hold.say(SENDING)
    assert turn.status().left == ""
    hold.release()
    turn.take(READING)  # last time it took three minutes
    now.now += 60
    assert turn.status().left == "about 2 minutes"
    assert turn.status().sentence == "Stealth is checking for replies (about 2 minutes left)."


# 7. The note on every page ----------------------------------------------------------------------


def the_note(page):
    return re.search(r"<p[^>]*data-at-work[^>]*>(.*?)</p>", page.text, re.S)[1]


@pytest.mark.parametrize("path", PAGES)
def test_every_page_says_what_is_going_on(world, path):
    assert the_note(world.client.get(path)) == ""
    with world.ws.lock.take():  # a passing moment, with nothing to say about it
        assert the_note(world.client.get(path)) == ""
    for doing in (READING, SENDING):
        with world.ws.lock.take(doing):
            note = the_note(world.client.get(path))
        assert f"<span>{doing}</span>" in note and "spinner" in note


def test_a_real_check_says_what_it_is_doing(world):
    world.save(autopilot=True)
    seen = []
    say = world.ws.lock.status

    real_mail = world.ws.mail

    def mail(profile):
        transport, mailbox = real_mail(profile)
        fetch, send = mailbox.fetch_since, transport.send
        mailbox.fetch_since = lambda since: (seen.append(say().doing), fetch(since))[1]
        transport.send = lambda *a, **k: (seen.append(say().doing), send(*a, **k))[1]
        return transport, mailbox

    world.ws.mail = mail
    world.check()
    world.finish()
    assert seen == [READING] + [SENDING] * len(COMPANIES)


def test_the_next_day_goes_on_as_usual(world):
    """After all that, an ordinary Autopilot day: every letter goes once, and it is counted."""
    world.save(autopilot=True)
    world.check()
    world.finish()
    assert sorted(world.sent_to()) == sorted(COMPANIES)
    clock.set_time(NOON + timedelta(days=1))
    [outcome] = world.scheduler.tick()
    assert outcome.ran and len(world.smtp.delivered) == len(COMPANIES)


# 8. In a browser --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def browser():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    from tools import screenshots

    with sync_playwright() as playwright:
        try:
            found = screenshots._browser(playwright)
        except RuntimeError as exc:
            pytest.skip(str(exc))
        yield found
        found.close()


@pytest.fixture
def tab(browser):
    from tools import screenshots

    from tests.test_motion import enter

    with screenshots.demo_server() as server:
        context = browser.new_context(viewport={"width": 1024, "height": 640})
        tab = context.new_page()
        tab.problems = []
        tab.on("pageerror", lambda error: tab.problems.append(str(error)))
        tab.on("console", lambda m: tab.problems.append(m.text) if m.type == "error" else None)
        tab.base = server.base_url
        enter(tab, server)
        tab.lock = server.dashboard.workspace.lock
        yield tab
        context.close()


def add_box(tab):
    form = tab.locator('form[action="/details/add"]:has(input[name=kind][value=phone])')
    details = form.locator("xpath=ancestor::details")
    if details.count() and not details.first.get_attribute("open"):
        details.first.locator("summary").first.click()
    return form


@pytest.mark.parametrize("width", [1024, 1600])
@pytest.mark.parametrize("path", ["/needs", "/details"])
def test_the_note_never_moves_the_theme_switch_however_wide_the_window(tab, width, path):
    """A paragraph is only so wide (`p { max-width }`), and the switch sat just after it."""
    tab.set_viewport_size({"width": width, "height": 700})
    tab.goto(tab.base + path)
    tab.wait_for_function("() => document.getAnimations().length === 0")
    place = "document.querySelector('.theme-switch').getBoundingClientRect().right"
    before = tab.evaluate(place)
    hold = tab.lock.take(READING)
    try:
        tab.evaluate("askStatus()")
        assert tab.locator("[data-at-work]").inner_text() == READING
        assert tab.evaluate(place) == before
    finally:
        hold.release()


IN_A_LINE = "main .row form:not([data-anytime]) button[type=submit]"


@pytest.mark.parametrize("width", [1024, 1400])
def test_a_button_at_the_end_of_a_line_waits_without_squeezing_the_line(tab, width):
    """The note went in beside the button, took the line's room, and left its words one to a
    line with the button on top of them (and the page scrolling sideways)."""
    tab.set_viewport_size({"width": width, "height": 700})
    tab.goto(tab.base + "/scan")  # "Open", at the end of each site's line
    tab.wait_for_function("() => document.getAnimations().length === 0")
    button = tab.locator(IN_A_LINE).first
    line = button.locator("xpath=ancestor::*[contains(concat(' ', @class, ' '), ' row ')][1]")
    places = """(row) => {
      const top = row.getBoundingClientRect().top;  // wherever the page is scrolled to
      return [...row.querySelectorAll(":scope > :not(.waiting-turn), .row-end > *")].map((e) => {
        const at = e.getBoundingClientRect();
        return [at.left, Math.round(at.top - top), at.width, at.height].join();
      });
    }"""
    tall = line.bounding_box()["height"]
    before = line.evaluate(places)
    hold = tab.lock.take(READING)
    try:
        button.click()
        note = tab.locator(".waiting-turn")
        note.wait_for()
        assert note.evaluate("(note) => note.parentElement.matches('.row')")
        assert line.evaluate(places) == before  # nothing in the line has moved
        assert tab.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert note.bounding_box()["y"] >= line.bounding_box()["y"] + tall - 20  # under it
        note.locator("button").click()  # called off: nothing is changed
        tab.wait_for_function("() => !document.querySelector('.waiting-turn')")
    finally:
        hold.release()
    assert tab.problems == []


def test_a_form_waits_on_the_same_page_and_then_saves_itself(tab):
    tab.goto(tab.base + "/details")
    assert tab.locator("[data-at-work]").inner_text() == ""
    places = (
        "[...document.querySelectorAll('.toolbar, .back, .toolbar form, .demo-chip, main > *')]"
        ".map((e) => Object.values(e.getBoundingClientRect().toJSON()).join())"
    )
    tab.wait_for_function("() => document.getAnimations().length === 0")  # the page has settled
    before = tab.evaluate(places)
    hold = tab.lock.take(READING)
    tab.evaluate("askStatus()")
    assert tab.locator("[data-at-work]").inner_text() == READING
    assert tab.evaluate(places) == before  # it came without moving anything
    form = add_box(tab)
    form.locator("[name=value]").fill("020 7946 0123")
    form.locator("button[type=submit]").click()
    note = tab.locator(".waiting-turn")
    note.wait_for()
    assert "Stealth is checking for replies" in note.inner_text()
    assert "Keep this page open" in note.inner_text()
    assert note.locator("[role=status]").count() == 1 and tab.locator("[role=alert]").count() == 0
    assert form.locator("[name=value]").input_value() == "020 7946 0123"
    assert tab.url == tab.base + "/details"
    assert tab.evaluate("document.documentElement.scrollWidth <= innerWidth")
    tab.wait_for_timeout(1500)
    assert tab.url == tab.base + "/details"
    hold.release()
    tab.wait_for_url("**/details?note=added")
    assert "020 7946 0123" in tab.inner_text("main")
    tab.wait_for_function(
        "() => document.querySelector('[data-at-work]').textContent.trim() === ''"
    )
    assert tab.problems == []


def test_the_note_comes_and_goes_by_itself(tab):
    tab.goto(tab.base + "/cases")
    note = "() => document.querySelector('[data-at-work]').textContent.trim()"
    with tab.lock.take(READING):
        tab.wait_for_function(f"{note} === 'Checking for replies'")
    tab.wait_for_function(f"{note} === ''")
    assert tab.url == tab.base + "/cases" and tab.problems == []


def test_a_waiting_form_can_be_called_off(tab):
    tab.goto(tab.base + "/details")
    with tab.lock.take(READING):
        form = add_box(tab)
        form.locator("[name=value]").fill("020 7946 0123")
        form.locator("button[type=submit]").click()
        tab.locator(".waiting-turn button").click()
        assert tab.locator(".waiting-turn").count() == 0
        assert form.locator("[name=value]").input_value() == "020 7946 0123"
    tab.wait_for_timeout(1500)
    assert tab.url == tab.base + "/details"


def test_skipping_goes_in_a_gap_but_sending_waits(tab):
    """To stop a letter going, there may be no time to wait for the whole check."""
    tab.goto(tab.base + "/approve")
    hold = tab.lock.take(SENDING)
    gap, over = threading.Event(), threading.Event()

    def in_the_gap(_seconds):
        gap.set()
        assert over.wait(60)

    thread = threading.Thread(target=lambda: hold.pause(0.1, in_the_gap))
    thread.start()
    assert gap.wait(10)
    tab.locator("button[value=approve]").click()
    note = tab.locator(".waiting-turn")
    note.wait_for()
    assert "as soon as that's done" in note.inner_text()
    note.locator("button").click()
    tab.locator("[data-open=skip-sheet]").click()
    with tab.expect_navigation():
        tab.locator("button[value=skip]").click()
    assert "didn't work" not in tab.inner_text("main")
    over.set()
    thread.join(10)
    hold.release()
    assert tab.problems == []


def test_a_setting_saves_at_once_in_the_middle_of_a_check(tab):
    tab.goto(tab.base + "/settings")
    with tab.lock.take(SENDING):
        tab.locator('form[action="/settings/complaints"] button[type=submit]').click()
        tab.wait_for_url("**/settings?saved=complaints**")
        assert "It applies from now on." in tab.inner_text("main")
    assert tab.problems == []


def test_the_waiting_page_sends_the_form_again_by_itself(tab):
    """The turn was taken in the moment between asking and sending."""
    tab.goto(tab.base + "/details")
    hold = tab.lock.take(READING)
    tab.evaluate("document.querySelectorAll('form').forEach((f) => (f.dataset.anytime = ''))")
    form = add_box(tab)
    form.locator("[name=value]").fill("020 7946 0123")
    form.locator("button[type=submit]").click()
    tab.locator("[data-busy-now]").wait_for()
    assert "Stealth is checking for replies" in tab.inner_text("main")
    tab.wait_for_timeout(2500)
    assert tab.locator("[data-busy-now]").count() == 1
    hold.release()
    tab.wait_for_url("**/details?note=added")
    # (A 409 answer is noted in the browser's console by the browser itself.)
    assert [p for p in tab.problems if "409" not in p] == []


# 9. Changing one's mind about a form that is waiting --------------------------------------------

CALLED_OFF = "Nothing was changed."


@pytest.fixture
def live(world, browser):
    """The app in a browser, on a real profile: what was sent or deleted can be looked up."""
    server = start_server(workspace=world.ws)
    context = browser.new_context(viewport={"width": 1024, "height": 640})
    tab = context.new_page()
    tab.route("**/favicon.ico", lambda route: route.fulfill(status=204))
    tab.goto(server.login_url())
    tab.posts = []
    tab.on("request", lambda r: tab.posts.append(r.url) if r.method == "POST" else None)
    tab.base, tab.lock, tab.world = server.base_url, world.ws.lock, world
    yield tab
    context.close()
    server.stop()


def one_look(tab):
    """Long enough for a form that is still waiting to notice that its turn has come."""
    tab.wait_for_timeout(2500)


def says(tab, text):
    tab.locator("[role=status]", has_text=text).first.wait_for()


def open_delete(tab):
    tab.goto(tab.base + "/people")
    tab.locator("[data-open^=delete-]").first.click()
    sheet = tab.locator("dialog[open]")
    sheet.locator("[name=confirm]").fill("DELETE")
    return sheet


def test_deleting_waits_in_its_sheet_and_then_goes(live):
    with live.lock.take(READING):
        sheet = open_delete(live)
        sheet.get_by_role("button", name="Delete for good").click()
        note = sheet.locator(".waiting-turn")  # inside the sheet, where the person is looking
        note.wait_for()
        assert "\u201cDelete for good\u201d will go ahead as soon as that's done" in (
            note.inner_text()
        )
        assert live.evaluate(
            "() => { const all = [...document.querySelectorAll('dialog[open] button')];"
            " const cancel = document.querySelector('dialog[open] .waiting-turn button');"
            " const row = [...document.querySelectorAll('dialog[open] .button-row button')];"
            " return all.indexOf(cancel) === all.indexOf(row.at(-1)) + 1; }"
        )  # Tab goes from the button pressed straight on to Cancel
        assert live.posts == []
    live.wait_for_function("() => !document.querySelector('dialog[open]')")
    live.wait_for_timeout(500)
    assert len(live.posts) == 1 and live.world.id not in live.world.store.list_ids()


@pytest.mark.parametrize("way", ["Escape", "outside", "the note's Cancel"])
def test_closing_the_delete_sheet_calls_the_delete_off(live, way):
    with live.lock.take(READING):
        sheet = open_delete(live)
        sheet.get_by_role("button", name="Delete for good").click()
        sheet.locator(".waiting-turn").wait_for()
        if way == "Escape":
            live.keyboard.press("Escape")
        elif way == "outside":
            # A sheet ignores clicks outside it for its first moment (half a double-click).
            live.wait_for_function(
                "() => { const sheet = document.querySelector('dialog[open]');"
                " return performance.now() - Number(sheet.dataset.opened) >= 500; }"
            )
            live.mouse.click(5, 5)
        else:
            assert sheet.get_by_role("button", name="Cancel").count() == 1  # never two
            sheet.locator(".waiting-turn button").click()
        says(live, CALLED_OFF)
        assert live.locator("dialog[open]").count() == (way == "the note's Cancel")
        assert live.locator(".waiting-turn").count() == 0
        if way == "the note's Cancel":  # and the sheet has its own again
            sheet.get_by_role("button", name="Cancel").click()
            live.wait_for_function("() => !document.querySelector('dialog[open]')")
    one_look(live)
    assert live.posts == [] and live.world.id in live.world.store.list_ids()


def test_a_sheets_own_cancel_never_waits(live):
    with live.lock.take(READING):
        open_delete(live).locator("button[data-close]").click()
        live.wait_for_function("() => !document.querySelector('dialog[open]')")
        assert live.locator(".waiting-turn").count() == 0


def test_closing_the_remove_sheet_calls_the_removal_off(live):
    live.world.post("/details/add", kind="phone", value="020 7946 0123")
    live.goto(live.base + "/details")
    with live.lock.take(READING):
        live.locator("[data-open^=remove-phone]").first.click()
        live.locator("dialog[open] button.destructive").click()
        live.locator("dialog[open] .waiting-turn").wait_for()
        live.keyboard.press("Escape")  # (its own Cancel makes way for the note's)
        says(live, CALLED_OFF)
    one_look(live)
    assert live.posts == []


def test_leaving_the_page_calls_the_wait_off_and_says_so(live):
    with live.lock.take(READING):
        open_delete(live).get_by_role("button", name="Delete for good").click()
        live.locator(".waiting-turn").wait_for()
        live.goto(live.base + "/help")
        says(live, "nothing was changed")
    live.go_back()
    one_look(live)
    assert live.posts == [] and live.world.id in live.world.store.list_ids()


def test_nothing_final_happens_while_the_person_is_elsewhere(live):
    """The window is minimised: it waits until they are back and have had time to see it. (One
    that is only covered by another window counts as seen: the browser can't tell.)"""
    hidden = "Object.defineProperty(document, 'hidden', {value: %s, configurable: true});"
    hidden += "document.dispatchEvent(new Event('visibilitychange'))"
    with live.lock.take(READING):
        open_delete(live).get_by_role("button", name="Delete for good").click()
        live.locator(".waiting-turn").wait_for()
        live.evaluate(hidden % "true")
    one_look(live)
    assert live.posts == []
    live.evaluate(hidden % "false")
    live.wait_for_timeout(1000)
    assert live.posts == []
    live.locator(".waiting-turn button").click()
    one_look(live)
    assert live.posts == [] and live.world.id in live.world.store.list_ids()


@contextmanager
def between_letters(turn):
    """A check that is waiting between two letters: a skip can go, a letter can't."""
    hold = turn.take(SENDING)
    gap, over = threading.Event(), threading.Event()
    thread = threading.Thread(target=lambda: hold.pause(0.1, lambda _s: (gap.set(), over.wait(90))))
    thread.start()
    assert gap.wait(10)
    try:
        yield
    finally:
        over.set()
        thread.join(10)
        hold.release()


def test_skipping_instead_of_sending_stops_the_letters(live):
    with between_letters(live.lock):
        live.goto(live.base + "/approve")
        live.locator("button[value=approve]").click()
        live.locator(".waiting-turn").wait_for()
        live.locator("[data-open=skip-sheet]").click()
        with live.expect_navigation():
            live.locator("button[value=skip]").click()
    one_look(live)
    assert len(live.posts) == 1 and live.world.sent_to() == []
    assert set(live.world.statuses().values()) == {Status.SKIPPED}


def test_another_button_takes_over_and_the_note_says_so(live):
    with live.lock.take(SENDING):
        live.goto(live.base + "/approve")
        live.locator("button[value=approve]").click()
        live.locator(".waiting-turn").wait_for()
        live.locator("[data-open=skip-sheet]").click()
        live.locator("button[value=skip]").click()
        note = live.locator(".waiting-turn")
        live.wait_for_function(
            "() => /Skip them/.test(document.querySelector('.waiting-turn')?.textContent)"
        )
        assert note.count() == 1
        live.locator("button[value=skip]").click()  # again: nothing new
        assert note.count() == 1
        live.keyboard.press("Escape")
        says(live, CALLED_OFF)
    one_look(live)
    assert live.posts == [] and set(live.world.statuses().values()) == {Status.DRAFT}


def test_not_telling_anyone_after_all_stops_the_follow_ups(live):
    world = live.world
    with world.store.open(world.id) as profile:
        engine.approve(profile, list(COMPANIES))
        engine.send_requests(
            profile, world.ws.brokers(), Letters(), sleep=lambda _s: None, hold_for_approval=True
        )
    world.post("/details/add", kind="email", value="other@example.org")
    live.goto(live.base + "/details/follow-up")
    with between_letters(live.lock):
        live.locator("button[value=send]").click()
        live.locator(".waiting-turn").wait_for()
        with live.expect_navigation():
            live.locator("button[value=skip]").click()
    one_look(live)
    assert len(live.posts) == 1 and world.sent_to() == []


def test_one_thing_waits_at_a_time(live):
    """The first to go leaves the page: a second would be lost, though it said it would save."""
    live.goto(live.base + "/details")

    def fill(kind, value):
        form = live.locator(f'form[action="/details/add"]:has(input[name=kind][value={kind}])')
        details = form.locator("xpath=ancestor::details")
        if details.count() and details.first.get_attribute("open") is None:
            details.first.locator("summary").first.click()
        form.locator("[name=value]").fill(value)
        form.locator("button[type=submit]").click()

    with live.lock.take(READING):
        fill("phone", "020 7946 0123")
        live.locator(".waiting-turn").wait_for()
        fill("address", "1 Test Street, Leeds")
        says(live, "One thing at a time: Stealth is still saving your last change.")
        assert live.locator(".waiting-turn").count() == 1
    live.wait_for_url("**/details?note=added")
    with live.world.store.open(live.world.id) as profile:
        person = profile.person()
    assert (person.phones, person.addresses) == (["020 7946 0123"], [])


def test_the_waiting_page_never_repeats_what_cant_be_undone(live):
    """The turn was taken between asking and sending: the page says when it can go, no more."""
    hold = live.lock.take(READING)
    open_delete(live)
    live.evaluate("document.querySelectorAll('form').forEach((f) => (f.dataset.anytime = ''))")
    live.locator("dialog[open]").get_by_role("button", name="Delete for good").click()
    line = live.locator("[data-busy-now]")
    line.wait_for()
    assert "Nothing has been sent, deleted or changed yet." in live.inner_text("main")
    hold.release()
    live.wait_for_function(
        "() => /ready when you are/.test(document.querySelector('[data-busy-now]').textContent)"
    )
    one_look(live)
    assert len(live.posts) == 1 and live.world.id in live.world.store.list_ids()
    live.get_by_role("button", name="Delete for good").click()
    live.wait_for_url(lambda url: "/people/delete" not in url)
    assert live.world.id not in live.world.store.list_ids()


def test_autopilot_goes_off_at_once_whatever_is_waiting(live):
    live.world.save(autopilot=True, autopilot_explained=False)
    live.goto(live.base + "/")
    with live.lock.take(READING):
        live.evaluate(
            "() => { const form = document.createElement('form'); form.method = 'post';"
            " form.action = '/details/add'; form.innerHTML = '<button>Save</button>';"
            " document.querySelector('main').append(form); form.requestSubmit(); }"
        )
        live.locator(".waiting-turn").wait_for()
        live.locator('form[action="/autopilot/choose"] button[value=no]').first.click()
        live.wait_for_url(lambda url: "autopilot" in url or "saved" in url or url.endswith("/"))
        assert not live.world.settings().autopilot


def test_settings_that_need_no_turn_save_at_once(live):
    """Updates and colours: the browser doesn't make them wait either."""
    live.goto(live.base + "/settings")
    with live.lock.take(SENDING):
        live.locator(".theme-switch button[value=dark]").click()
        live.wait_for_function("() => document.documentElement.dataset.theme === 'dark'")
        assert live.locator(".waiting-turn").count() == 0
        live.locator('form[action="/settings/updates"] button[type=submit]').click()
        live.wait_for_url("**/settings?saved=updates**")


def test_breach_settings_wait_and_then_save_themselves(live):
    live.goto(live.base + "/protect")
    form = live.locator('form[action="/protect/breaches/settings"]')
    with live.lock.take(READING):
        form.locator("[name=every]").select_option("91")
        form.locator("button[type=submit]").click()
        live.locator(".waiting-turn").wait_for()
        assert live.posts == []
    live.wait_for_function("() => !document.querySelector('.waiting-turn')")
    one_look(live)
    assert live.world.settings().breach_every_days == 91 and len(live.posts) == 1


def approve_and_ask_to_skip(live):
    """The letters wait for a check, and the person opens "Skip ticked companies" meanwhile."""
    live.goto(live.base + "/approve")
    live.locator("button[value=approve]").click()
    live.locator(".waiting-turn").wait_for()
    live.locator("[data-open=skip-sheet]").click()
    return live.locator("dialog[open]")


def test_nothing_goes_while_another_question_is_open(live):
    """The letters' turn comes while the person is being asked something else."""
    with live.lock.take(SENDING):
        sheet = approve_and_ask_to_skip(live)
        note = sheet.locator(".waiting-turn")  # covered on the page, so the question shows it
        note.get_by_role("button", name="Cancel").wait_for()
        assert live.locator(".waiting-turn").count() == 1
    live.wait_for_function(
        "() => /after you close this/.test(document.querySelector('.waiting-turn').textContent)"
    )
    live.wait_for_timeout(4000)
    assert live.posts == []
    live.keyboard.press("Escape")
    live.wait_for_function(
        "() => /in a moment/.test(document.querySelector('main .waiting-turn')?.textContent)"
    )
    live.wait_for_timeout(1000)  # it can be read, and called off, before it goes
    assert live.posts == []
    with live.expect_navigation():
        pass
    assert len(live.posts) == 1


def test_a_waiting_form_can_be_called_off_from_the_question_that_covers_it(live):
    with live.lock.take(SENDING):
        sheet = approve_and_ask_to_skip(live)
        sheet.locator(".waiting-turn button").click()
        says(live, CALLED_OFF)
    live.keyboard.press("Escape")
    one_look(live)
    one_look(live)
    assert live.posts == [] and set(live.world.statuses().values()) == {Status.DRAFT}


def test_after_coming_back_the_note_says_that_it_is_about_to_go(live):
    hidden = "Object.defineProperty(document, 'hidden', {value: %s, configurable: true});"
    hidden += "document.dispatchEvent(new Event('visibilitychange'))"
    with live.lock.take(SENDING):
        live.goto(live.base + "/approve")
        live.locator("button[value=approve]").click()
        live.locator(".waiting-turn").wait_for()
        live.evaluate(hidden % "true")
    one_look(live)
    live.evaluate(hidden % "false")
    note = live.locator(".waiting-turn")
    live.wait_for_function(
        "() => /in a moment/.test(document.querySelector('.waiting-turn').textContent)"
    )
    assert "something else" not in note.inner_text()
    note.get_by_role("button", name="Cancel").click()
    one_look(live)
    one_look(live)
    assert live.posts == []


def test_no_answer_from_stealth_means_not_yet(live):
    """The page can't tell whether anything is running: a deletion isn't let through."""
    with live.lock.take(READING):
        open_delete(live).get_by_role("button", name="Delete for good").click()
        live.locator(".waiting-turn").wait_for()
        live.route("**/status**", lambda route: route.abort())
        live.wait_for_function(
            "() => /isn't answering/.test(document.querySelector('.waiting-turn').textContent)"
        )
    one_look(live)
    one_look(live)
    assert live.posts == [] and live.world.id in live.world.store.list_ids()


@pytest.mark.parametrize("gone", ["the form", "the sheet"])
def test_an_answer_that_comes_after_the_form_has_gone_sends_nothing(live, gone):
    """The page changes, or the sheet closes unseen, between the look and the going."""
    with live.lock.take(READING):
        open_delete(live).get_by_role("button", name="Delete for good").click()
        live.locator(".waiting-turn").wait_for()
        # Exactly as the answer "nothing is running" arrives, before the page acts on it.
        live.evaluate(
            """(what) => {
              const real = window.fetch;
              window.fetch = async (...args) => {
                const got = await real(...args);
                const sheet = document.querySelector("dialog[open]");
                const read = got.json.bind(got);
                got.json = async () => {
                  const now = await read();
                  if (!now.busy && what === "the form") sheet?.querySelector("form").remove();
                  if (!now.busy && what === "the sheet") sheet?.removeAttribute("open");
                  return now;
                };
                return got;
              };
            }""",
            gone,
        )
    says(live, CALLED_OFF)  # not just silence
    one_look(live)
    one_look(live)
    assert live.posts == [] and live.world.id in live.world.store.list_ids()
