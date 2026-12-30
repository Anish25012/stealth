"""A page can be older than what it asks about: gone back to, or left open while a reply came. An
answer from one is only ever about the email that page showed. And a second press of a button
that can't be undone does nothing more. Made-up companies, mail servers on this computer."""

import re
import threading
from datetime import timedelta

import pytest

pytest.importorskip("fastapi")

from stealth.cases import engine, waiting
from stealth.cases.state import Status, all_cases, transition
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp
from stealth.protect import incidents, recovery
from stealth_app import tasks, views
from tests.helpers import form_on, read_with_gmail
from tests.test_bounces import answer, forge
from tests.test_dashboard import (  # noqa: F401
    app,
    client,
    demo,
    form_on_page,
    real,
    statuses,
    wait_for_job,
)
from tests.test_email_notes import pages, text_of  # noqa: F401
from tests.test_lifecycle import START, go_to
from tests.test_reply_types import make_world
from tests.test_verify_relay import ACME, CLICK

DELETED = "We have deleted all of your personal data."
VAGUE = "Can you call us about this?"
ID = "To proceed, please send a copy of your passport so we can verify your identity."
CHANGED = "This page has changed since you opened it, so your answer wasn't used."


@pytest.fixture
def world(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        made = make_world(profile, smtp, imap)
        read_with_gmail(profile)
        profile.save_settings(autopilot=False)
        yield made


def reads(world, text, day=2):
    answer(world, text, day=day)
    world.cycle()


def send(pages, action, fields):  # noqa: F811
    return pages.post(action, data=fields, headers={"origin": str(pages.base_url)})


def not_used(world, pages, answered, was):  # noqa: F811
    """Refused, on the company's page and in a sentence, and nothing has moved."""
    assert answered.status_code == 303
    where = answered.headers["location"]
    assert where.startswith("/cases/acme?changed=1")
    assert CHANGED in text_of(pages.get(where))
    assert world.case() == was
    assert CHANGED not in text_of(pages.get("/cases/acme"))


def newer_reply(world):
    reads(world, "Which address did you use with us?", day=4)


def moved_on(world):
    engine.confirm(world.profile, "acme", "refused")


def another_round(world):
    """The same reply is the last there is, but the request has been made again since."""
    case = engine.confirm(world.profile, "acme", "removed")
    case = transition(world.profile.conn, case, Status.QUEUED, round=case.round + 1)
    transition(world.profile.conn, case, Status.SENT)


@pytest.mark.parametrize("since", [newer_reply, moved_on, another_round])
def test_an_answer_is_about_the_reply_the_page_showed(world, pages, since):  # noqa: F811
    reads(world, VAGUE)
    action = "/cases/acme/outcome"
    old = form_on(pages.get("/cases/acme").text, action)
    since(world)
    was = world.case()
    not_used(world, pages, send(pages, action, {**old, "outcome": "removed"}), was)
    bare = {"csrf": old["csrf"], "outcome": "removed"}  # one that doesn't say is no better
    not_used(world, pages, send(pages, action, bare), was)


def test_the_page_as_it_is_now_can_be_answered(world, pages):  # noqa: F811
    reads(world, VAGUE)
    newer_reply(world)
    action = "/cases/acme/outcome"
    now = form_on(pages.get("/cases/acme?changed=1&from=needs").text, action)
    sent = send(pages, action, {**now, "outcome": "removed"})
    assert sent.headers["location"] == "/needs" and world.case().status is Status.REMOVED


def test_the_way_back_to_the_list_is_kept(world, pages):  # noqa: F811
    reads(world, VAGUE)
    action = "/cases/acme/outcome"
    old = form_on(pages.get("/cases/acme?from=needs").text, action)
    newer_reply(world)
    sent = send(pages, action, {**old, "outcome": "removed"})
    assert sent.headers["location"] == "/cases/acme?changed=1&from=needs"


def test_one_click_under_needs_you_is_about_the_reply_it_named(world, pages, monkeypatch):  # noqa: F811
    reads(world, VAGUE)
    kept = world.profile.conn.execute("SELECT id, classification FROM message WHERE kind = 'reply'")
    number, data = kept.fetchone()
    sure = data.replace('"kind": "unknown"', '"kind": "removed"')
    assert sure != data
    world.profile.conn.execute("UPDATE message SET classification = ? WHERE id = ?", (sure, number))
    (task,) = [t for t in tasks.for_profile(world.profile) if t.key.startswith("confirm-")]
    old = form_on(pages.get("/needs").text, task.href)
    newer_reply(world)
    not_used(world, pages, send(pages, task.href, old), world.case())


def test_an_answer_isnt_sent_to_a_newer_question(world, pages):  # noqa: F811
    reads(world, ID)
    action = "/cases/acme/respond"
    old = form_on(pages.get("/cases/acme").text, action)
    reads(world, "Please also send a copy of your driving licence to verify your identity.", day=4)
    before = len(world.smtp.delivered)
    not_used(world, pages, send(pages, action, old), world.case())
    assert len(world.smtp.delivered) == before


def test_confirmed_it_myself_is_about_the_link_the_page_showed(world, pages):  # noqa: F811
    reads(world, CLICK.format(ACME))
    action = "/cases/acme/outcome"
    old = form_on(pages.get("/cases/acme").text, action)
    reads(world, CLICK.format(ACME + "2"), day=4)
    was = world.case()
    not_used(world, pages, send(pages, action, {**old, "outcome": "link_confirmed"}), was)
    assert sum(email.link for email in waiting.replies(world.profile.conn, was)) == 2


@pytest.mark.parametrize("where", ["/needs", "/cases/acme"])
@pytest.mark.parametrize("answered", ["yes", "no"])
def test_yes_it_bounced_is_about_the_email_the_page_named(world, pages, where, answered):  # noqa: F811
    forge(world)
    world.cycle()
    action = "/cases/acme/bounce"
    old = {**form_on(pages.get(where).text, action), "bounced": answered}
    conn, was = world.profile.conn, world.case()
    # That one is settled, and another comes about a letter that went after it.
    events.append(conn, waiting.BOUNCE_ANSWERED, case_id=was.id, actor="you", bounced=False)
    case = transition(conn, was, Status.BOUNCED)
    case = transition(conn, case, Status.QUEUED)
    transition(conn, case, Status.SENT)
    forge(world, number=2)
    go_to(START + timedelta(days=1))
    world.cycle()
    was = world.case()
    assert waiting.unsure_bounce(conn, was) is not None
    not_used(world, pages, send(pages, action, old), was)
    assert waiting.unsure_bounce(conn, was) is not None  # still to be answered
    now = {**form_on(pages.get(where).text, action), "bounced": answered}
    send(pages, action, now)
    assert waiting.unsure_bounce(conn, world.case()) is None


def test_a_second_press_of_the_same_answer_about_a_bounce_is_nothing_new(world, pages):  # noqa: F811
    forge(world)
    world.cycle()
    action = "/cases/acme/bounce"
    pressed = {**form_on(pages.get("/needs").text, action), "bounced": "no"}
    for _ in range(2):
        assert "changed" not in send(pages, action, pressed).headers["location"]
    kinds = [e["type"] for e in events.for_case(world.profile.conn, world.case().id)]
    assert kinds.count(waiting.BOUNCE_ANSWERED) == 1


# A second press ---------------------------------------------------------------------------------

# Each as its page would send it, twice. (The forms are held back; see tests/test_forms_app.py
# for those. A person deleted, a backup put back: tests/test_setup.py. An update:
# tests/test_busy.py.)
TWICE = {
    "complain": ("/cases/refusing-corp/complain", {}),
    "respond": ("/cases/chatty-data/respond", {}),
    "outcome": ("/cases/chatty-data/outcome", {"outcome": "removed"}),
    "skip": ("/cases/new-lists/skip", {}),
    "form-done": ("/cases/form-only/form-done", {}),
    "approve": ("/approve", {"broker": ["new-lists"], "action": "approve"}),
    "approve-skip": ("/approve", {"broker": ["new-lists"], "action": "skip"}),
}


@pytest.mark.parametrize("name", list(TWICE))
def test_a_second_press_does_nothing_more(client, demo, name):  # noqa: F811
    path, fields = TWICE[name]
    page = path if path == "/approve" else path.rsplit("/", 1)[0]
    if name == "form-done":
        with demo.store.open() as profile:
            profile.conn.execute(
                "UPDATE cases SET status = 'awaiting_form' WHERE broker_id = 'form-only'"
            )
    pressed = {**form_on_page(client, page, path), **fields}

    def press():
        got = client.post(path, data=pressed)
        if got.headers.get("location", "").startswith("/jobs/"):
            wait_for_job(client, got)
        with demo.store.open() as profile:
            count = profile.conn.execute("SELECT count(*) FROM event").fetchone()[0]
        return len(demo.smtp.delivered), statuses(demo), count

    first = press()
    assert press() == first


def test_a_second_press_deletes_nothing_else_in_a_log(client, demo):  # noqa: F811
    with demo.store.open() as profile:
        today = views.today_for(profile)
        others = [i.id for i in incidents.all_incidents(profile)]
        kept, gone = (
            incidents.start(profile, next(iter(recovery.BY_ID)), today, today) for _ in range(2)
        )
        entry = incidents.get(profile, kept).entries[0].id
        incidents.add_entry(profile, kept, today, "Rang the bank.", "", today)
    page = client.get(f"/recovery/{gone}").text
    for path in (f"/recovery/{kept}/log/{entry}/delete", f"/recovery/{gone}/delete"):
        for _ in range(2):
            client.post(path, data={**form_on(page, f"/recovery/{gone}/delete"), "confirm": "yes"})
    with demo.store.open() as profile:
        assert {i.id for i in incidents.all_incidents(profile)} == {*others, kept}
        assert [e.text for e in incidents.get(profile, kept).entries] == ["Rang the bank."]


# The sidebar's numbers --------------------------------------------------------------------------


def badge(html):
    found = re.search(r'aria-label="(\d+) waiting"', html[html.index('href="/needs"') :])
    return int(found[1]) if found else 0


def test_the_sidebar_never_shows_numbers_from_before_a_check(client, demo):  # noqa: F811
    before = badge(client.get("/cases").text)
    with demo.store.open() as profile:  # as a check in the background does
        case = next(c for c in all_cases(profile.conn) if c.status is Status.SENT)
        transition(profile.conn, case, Status.NEEDS_YOU, reason="no answer in time")
    now = before + 1
    # Pages that are about nobody in particular: People, work under way, and "that didn't work".
    running = client.app.state.dashboard.jobs
    done = threading.Event()
    job = running.start(demo, "Something long", lambda _job: done.wait(30))
    try:
        assert badge(client.get(f"/jobs/{job.id}").text) == now
    finally:
        done.set()
    running.wait(job.id)
    assert badge(client.get("/people").text) == now
    wrong = client.get("/cases/no-such-company")
    assert wrong.status_code == 400 and badge(wrong.text) == now
