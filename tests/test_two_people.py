"""Two people on one computer. A button on a page made for one of them never does anything to the
other's requests, however the window came to show somebody else."""

import re
import threading

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from stealth.cases import engine
from stealth.cases.state import Status, find_case
from stealth.profiles.models import Person
from stealth_app import dashboard
from stealth_app.server import create_app
from stealth_app.workspace import RealWorkspace
from tests.helpers import email_broker, form_broker, form_on, registry
from tests.test_attack5_state import two_people  # noqa: F401
from tests.test_busy import READING, live, world  # noqa: F401
from tests.test_motion import browser  # noqa: F401
from tests.test_old_pages import send

LISTED = registry(email_broker("acme"), form_broker("formco"))


@pytest.fixture
def pair(store, person):
    """The window, the server's state and two people with the same companies. The first shows."""
    ids = []
    for _ in range(2):
        profile_id, _code = store.create()
        ids.append(profile_id)
        with store.open(profile_id) as p:
            p.save_person(person)
            p.save_settings(autopilot=False)
            engine.open_cases(p, LISTED, hold=True)
    ws = RealWorkspace(store)
    ws.brokers = lambda: LISTED
    made = create_app("t" * 43, 50127, workspace=ws)
    web = TestClient(made, base_url="http://127.0.0.1:50127", follow_redirects=False)
    assert web.get("/auth", params={"t": "t" * 43}).status_code == 303
    store.set_active(ids[0])
    return web, made.state.dashboard, ids


def everything(store, profile_id):
    """All that is saved about someone."""
    with store.open(profile_id) as p:
        tables = p.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {t: [tuple(r) for r in p.conn.execute(f'SELECT * FROM "{t}"')] for (t,) in tables}


def posts(app):
    """Every address of the app that takes a form."""
    found = set()
    for route in app.routes:
        if "POST" in (getattr(route, "methods", None) or ()):
            found.add(route.path)
    return found


OWN_HEADER = {"/show", "/quit"}  # another copy of Stealth, with this launch's own token
FILLED = {"broker_id": "acme", "domain": "acme.example", "company_id": "acme"}


def test_no_form_at_all_works_from_the_other_persons_page(pair, store):
    """Every address that takes a form, those added later too."""
    web, state, ids = pair
    theirs = state.csrf
    store.set_active(ids[1])
    before = [everything(store, each) for each in ids]
    paths = posts(web.app) - OWN_HEADER - {dashboard.SWITCH}
    assert len(paths) > 80
    for path in sorted(paths):
        url = re.sub(r"\{(\w+)(:\w+)?\}", lambda m: FILLED.get(m[1], "1"), path)
        answer = web.post(url, data={"csrf": theirs}, headers={"origin": str(web.base_url)})
        assert answer.status_code == 403 and "out of date" in answer.text, path
    assert [everything(store, each) for each in ids] == before
    assert state.jobs.running() is None and state.demo is None


def test_the_window_can_be_switched_and_switched_back(pair, store):
    """From a page of either of them, or one older than both: it says itself who to show."""
    web, state, ids = pair
    first = state.csrf
    assert send(web, "/people/switch", {"csrf": first, "profile": ids[1]}).status_code == 303
    assert store.active_id() == ids[1] and state.csrf != first
    assert send(web, "/people/switch", {"csrf": first, "profile": ids[0]}).status_code == 303
    assert store.active_id() == ids[0] and state.csrf == first
    assert send(web, "/people/switch", {"csrf": "x", "profile": ids[1]}).status_code == 403
    assert store.active_id() == ids[0]


def test_a_page_opened_after_the_switch_works(pair, store):
    web, state, ids = pair
    send(web, "/people/switch", {"csrf": state.csrf, "profile": ids[1]})
    page = form_on(web.get("/cases/formco").text, "/cases/formco/form-done")
    assert send(web, "/cases/formco/form-done", page).status_code == 303
    with store.open(ids[1]) as p:
        assert find_case(p.conn, "formco").status is Status.SENT
    with store.open(ids[0]) as p:
        assert find_case(p.conn, "formco").status is Status.AWAITING_FORM


def test_pages_work_with_nobody_set_up(store):
    made = create_app("t" * 43, 50127, workspace=RealWorkspace(store))
    web = TestClient(made, base_url="http://127.0.0.1:50127", follow_redirects=False)
    web.get("/auth", params={"t": "t" * 43})
    page = web.get("/setup")
    form = form_on(page.text, "/setup/who")
    assert send(web, "/setup/who", form).status_code != 403
    assert web.get("/people").status_code == 200


def test_the_demo_is_somebody_else(pair):
    web, state, _ids = pair
    real = state.csrf
    assert send(web, "/demo/start", {"csrf": real}).status_code == 303
    try:
        assert send(web, "/cycle", {"csrf": real}).status_code == 403
        assert send(web, "/demo/stop", {"csrf": state.csrf}).status_code == 303
        assert state.demo is None and state.csrf == real
    finally:
        if state.demo:
            state.demo.close()


def test_a_switch_while_a_form_is_on_its_way_changes_nothing(pair, store, monkeypatch):
    """The form was right when it came, and somebody else is on show before it is answered."""
    web, _state, ids = pair
    page = form_on(web.get("/cases/formco").text, "/cases/formco/form-done")
    real = dashboard.changing

    def late(*args, **kwargs):
        store.set_active(ids[1])
        return real(*args, **kwargs)

    monkeypatch.setattr(dashboard, "changing", late)
    assert send(web, "/cases/formco/form-done", page).status_code == 403
    for each in ids:
        with store.open(each) as p:
            assert find_case(p.conn, "formco").status is Status.AWAITING_FORM


def test_work_in_the_background_stays_with_the_person_who_asked(pair, store):
    _web, state, ids = pair
    seen, go = [], threading.Event()
    real = state.jobs._run

    def slowly(*args):
        go.wait(20)
        real(*args)

    state.jobs._run = slowly
    job = dashboard.start_job(state, "Work", lambda profile, _job: seen.append(profile.id), "/")
    store.set_active(ids[1])
    go.set()
    state.jobs.wait(job.id)
    assert seen == [ids[0]]


def test_a_form_that_had_to_wait_is_still_only_the_first_persons(pair, store):
    """The "One moment" page carries the form as it was sent."""
    web, state, ids = pair
    page = form_on(web.get("/cases/formco").text, "/cases/formco/form-done")
    with state.workspace.lock.take(READING):
        waits = send(web, "/cases/formco/form-done", page)
    assert waits.status_code == 409
    store.set_active(ids[1])
    kept = form_on(waits.text, "/cases/formco/form-done")
    assert send(web, "/cases/formco/form-done", kept).status_code == 403
    store.set_active(ids[0])
    assert send(web, "/cases/formco/form-done", kept).status_code == 303


# In a browser -----------------------------------------------------------------------------------


@pytest.fixture
def other(world):  # noqa: F811
    """Somebody else on the computer that `live` shows."""
    made, _code = world.store.create()
    with world.store.open(made) as profile:
        profile.save_person(
            Person(display_name="Pat Other", names=["Pat Other"], emails=["pat@example.org"])
        )
    world.store.set_active(world.id)
    return made


def test_back_after_a_switch_never_shows_a_kept_page_of_the_other_person(
    live,  # noqa: F811
    world,  # noqa: F811
    other,
):
    """Switched from another window, so this one still has the first person's pages in memory."""
    live.goto(live.base + "/details")
    live.evaluate("go(location.origin + '/help')")
    live.wait_for_url("**/help")
    assert live.evaluate("kept.size") == 1
    world.store.set_active(other)
    live.evaluate("history.back()")
    live.wait_for_function(
        "(id) => document.querySelector('main')?.dataset.whose === id", arg=other
    )
    live.wait_for_function("() => typeof kept === 'object' && kept.size === 0")
    assert "pat@example.org" in live.inner_text("main")


def test_going_on_after_a_switch_loads_the_page_whole(live, world, other):  # noqa: F811
    live.goto(live.base + "/details")
    world.store.set_active(other)
    live.evaluate("window.stamp = 1")
    live.evaluate("void go(location.origin + '/help')")
    live.wait_for_url("**/help")
    live.wait_for_load_state()
    live.wait_for_function("() => typeof kept === 'object' && kept.size === 0")
    assert live.evaluate("window.stamp") is None


def test_switching_in_the_window_forgets_the_kept_pages(live, world, other):  # noqa: F811
    live.goto(live.base + "/details")
    live.evaluate("void go(location.origin + '/people')")
    live.wait_for_url("**/people")
    live.locator(f"form[action='/people/switch']:has([value='{other}']) button").click()
    live.wait_for_function(
        "(id) => document.querySelector('main')?.dataset.whose === id", arg=other
    )
    live.evaluate("history.go(-2)")
    live.wait_for_url("**/details")
    live.wait_for_function(
        "(id) => document.querySelector('main')?.dataset.whose === id", arg=other
    )
    assert "pat@example.org" in live.inner_text("main")
