"""A page read while a daily check writes, and the memo's own rules."""

import threading
from dataclasses import replace
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from stealth.cases import engine
from stealth.cases.state import Status, all_cases, create_case, transition
from stealth.core import clock, logging_scrub
from stealth.core.errors import NewerProfileError
from stealth.db import connection, events
from stealth.registry import loader, signing, updater
from stealth_app import insights, newest, snapshot, tasks, views
from stealth_app.server import COOKIE, create_app
from stealth_app.workspace import RealWorkspace

from .helpers import email_broker, registry


def make(conn, n, name="co"):
    return create_case(
        conn, broker_id=f"{name}-{n}", broker_name=f"{name} {n}", broker_domain=f"{name}{n}.test",
        category="other", method="email", contact=f"p@{name}{n}.test", tier="core",
        template="erasure", ref=f"STL-{name}{n}",
    )  # fmt: skip


@pytest.fixture
def client(store, profile, monkeypatch):
    ws = RealWorkspace(store)
    monkeypatch.setattr(ws, "_brokers", registry(email_broker("co-0")))
    app = create_app("t", 8765, workspace=ws)
    c = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)
    c.cookies.set(COOKIE, "t")
    return c


def earlier(conn):
    """Eight companies written about an hour ago, a minute apart."""
    for n in range(8):
        with clock.frozen_at(clock.now() - timedelta(minutes=60 + n)):
            transition(conn, make(conn, n), Status.QUEUED)


def check_opens_cases_just_before(monkeypatch, store, target, name, how_many=250):
    """Another connection (the daily check) opens cases after the page has read its companies
    and just before `target.name` reads."""
    real, done = getattr(target, name), []

    def racing(*args, **kwargs):
        if not done:
            done.append(1)
            with store.open() as other:
                for n in range(how_many):
                    make(other.conn, n, "new")
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, racing)
    return done


def test_activity_keeps_what_it_knows_when_a_check_opens_cases_meanwhile(
    store, profile, monkeypatch
):
    earlier(profile.conn)
    with store.open() as page:
        snap = snapshot.Snapshot(page)
        before = [(a.broker_id, a.text) for a in insights.recent(snapshot.Snapshot(page), 6)]
        assert len(before) == 6
        views.rows(snap)  # the page reads its companies first
        done = check_opens_cases_just_before(monkeypatch, store, events, "times", 6)
        shown = insights.recent(snap, 6)
        assert done and len(shown) == 6, f"{len(shown)} of 6 steps shown"


@pytest.mark.parametrize("path", ["/", "/activity"])
def test_page_never_says_nothing_has_happened(client, store, profile, monkeypatch, path):
    earlier(profile.conn)
    page = client.get(path)
    assert page.status_code == 200 and "Nothing has happened yet" not in page.text
    if path == "/activity":
        # Activity reads the companies only inside `steps`, after the times: hook in between.
        done = check_opens_cases_just_before(monkeypatch, store, views, "message_times")
    else:
        done = check_opens_cases_just_before(monkeypatch, store, events, "times")
    page = client.get(path)
    assert done and page.status_code == 200
    assert "Nothing has happened yet" not in page.text


LOADERS = [
    (events, "times"), (events, "some"), (events, "for_cases"), (views, "message_times"),
    (views, "some_messages"), (engine, "drafts_waiting"), (engine, "draft_letters"),
    (tasks, "build"), (newest, "last_steps"), (snapshot, "LatestReplies"),
]  # fmt: skip


@pytest.mark.parametrize("target,name", LOADERS, ids=lambda x: x if isinstance(x, str) else "")
@pytest.mark.parametrize(
    "path", ["/", "/cases", "/brokers", "/needs", "/needs/one", "/reports", "/approve",
             "/activity", "/details", "/scan", "/sent-automatically"])  # fmt: skip
def test_no_page_breaks_when_cases_appear_midway(
    client, store, profile, monkeypatch, target, name, path
):
    for n in range(3):
        transition(profile.conn, make(profile.conn, n), Status.QUEUED)
    make(profile.conn, 9)
    check_opens_cases_just_before(monkeypatch, store, target, name, 3)
    assert client.get(path).status_code == 200


# The memo ---------------------------------------------------------------------------------------


def test_every_kind_of_write_is_noticed(profile):
    snap = snapshot.Snapshot(profile)
    conn = profile.conn

    def noticed(sql, *args):
        first = snap.person()
        assert snap.person() is first
        conn.execute(sql, args)
        return snap.person() is not first

    make(conn, 1)
    assert noticed("INSERT OR REPLACE INTO setting VALUES ('daily_send_limit', '7')")
    assert noticed("INSERT OR REPLACE INTO setting VALUES ('daily_send_limit', '7')")
    assert noticed("DELETE FROM setting")
    assert noticed("UPDATE cases SET round = 4")
    first = snap.cases
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE cases SET round = 5")
        assert snap.cases[0].round == 5
        conn.execute("COMMIT")
    assert snap.cases[0].round == 5 and first[0].round == 4
    conn.executescript("BEGIN; UPDATE cases SET round = 6; COMMIT;")
    assert snap.cases[0].round == 6
    # foreign key actions
    conn.execute("INSERT INTO incident VALUES (1, 's', '2026-01-01', NULL, 'x')")
    assert noticed("DELETE FROM incident")


def test_a_rolled_back_write_isnt_remembered(profile):
    make(profile.conn, 1)
    snap = snapshot.Snapshot(profile)
    profile.conn.execute("BEGIN")
    profile.conn.execute("UPDATE cases SET round = 5")
    assert snap.cases[0].round == 5
    profile.conn.execute("ROLLBACK")
    assert snap.cases[0].round == 0


def test_nothing_holds_a_snapshot_after_the_page(client, profile, monkeypatch):
    import gc
    import weakref

    make(profile.conn, 1)
    alive = []
    real = snapshot.Snapshot.__init__

    def noted(self, *args, **kwargs):
        real(self, *args, **kwargs)
        alive.append(weakref.ref(self))

    monkeypatch.setattr(snapshot.Snapshot, "__init__", noted)
    for path in ("/", "/cases", "/brokers", "/needs", "/reports", "/approve", "/scan", "/details",
                 "/cases/co-1", "/settings", "/protect", "/help"):  # fmt: skip
        assert client.get(path).status_code == 200, path
    gc.collect()
    assert alive and not [ref for ref in alive if ref() is not None]


def test_pages_dont_alter_what_they_share(client, profile, monkeypatch):
    """Every answer the memo hands out is the same at the end of the page as when it was read."""
    import copy

    for n in range(4):
        transition(profile.conn, make(profile.conn, n), Status.QUEUED)
    make(profile.conn, 8)
    real_once, real_init = snapshot.Snapshot.once, snapshot.Snapshot.__init__
    seen, changed = [], []

    def once(self, load, *given):
        answer = real_once(self, load, *given)
        if isinstance(answer, list | dict) or hasattr(answer, "__dataclass_fields__"):
            seen.append((load, answer, copy.deepcopy(answer)))
        return answer

    monkeypatch.setattr(snapshot.Snapshot, "once", once)
    assert real_init
    for path in ("/", "/cases", "/cases?sort=due", "/brokers", "/needs", "/needs/one", "/reports",
                 "/approve", "/scan", "/details", "/cases/co-1", "/settings", "/protect",
                 "/activity", "/setup/companies", "/setup/finish", "/people"):  # fmt: skip
        seen.clear()
        assert client.get(path).status_code in (200, 303, 400), path
        changed += [(path, str(load)) for load, now, then in seen if now != then]
    assert not changed


# The broker list --------------------------------------------------------------------------------


def test_list_follows_its_files_and_key(tmp_path, monkeypatch):
    from .test_updates import _key_pair, _published

    monkeypatch.setenv("STEALTH_HOME", str(tmp_path))
    private, public = _key_pair()
    before = loader.load_registry()
    before["mine"] = None
    assert "mine" not in loader.load_registry()  # each caller has a dict of its own
    data, sig = _published(loader.packaged_document()["version"] + 1, private)
    folder = updater.folder()
    folder.mkdir(parents=True)
    (folder / "brokers.json.sig").write_bytes(sig)
    assert "newly-added" not in loader.load_registry()  # half written
    (folder / "brokers.json").write_bytes(data)
    assert "newly-added" not in loader.load_registry()  # signed by someone else
    with monkeypatch.context() as trusted:
        trusted.setattr(signing, "BROKER_LIST_PUBLIC_KEY", public)
        assert "newly-added" in loader.load_registry()
    assert "newly-added" not in loader.load_registry()
    monkeypatch.setattr(signing, "BROKER_LIST_PUBLIC_KEY", public)
    assert "newly-added" in loader.load_registry()
    (folder / "brokers.json").unlink()
    assert "newly-added" not in loader.load_registry()


def test_broken_extra_file_is_refused_each_time(tmp_path):
    extra = tmp_path / "extra.json"
    extra.write_text("{", "utf-8")
    for _ in range(3):
        with pytest.raises(loader.RegistryError):
            loader.load_registry(extra)
    extra.unlink()
    assert loader.load_registry(extra)


# Opening ----------------------------------------------------------------------------------------


def test_a_newer_schema_is_refused_and_left_as_it_is(store, profile):
    newest_ = connection.newest_migration()
    assert newest_ == connection.available_migrations()[-1][0]
    profile.conn.execute(f"PRAGMA user_version = {newest_ + 5}")
    with pytest.raises(NewerProfileError):
        connection.migrate(profile.conn)
    with pytest.raises(NewerProfileError), store.open():
        pass
    assert profile.conn.execute("PRAGMA user_version").fetchone()[0] == newest_ + 5


def test_names_are_kept_out_of_the_log_however_it_is_opened(store, profile, client):
    profile.save_person(
        replace(profile.person(), date_of_birth="1980-02-03", names=["Zebedee Quux"])
    )
    logging_scrub.clear_known_values()
    assert "Zebedee" in logging_scrub.scrub("Zebedee Quux")
    with store.open():
        assert logging_scrub.scrub("Zebedee Quux 1980-02-03") == "[personal] [personal]"
    logging_scrub.clear_known_values()
    client.get("/cases")
    assert logging_scrub.scrub("Zebedee Quux 1980-02-03") == "[personal] [personal]"
    with store.open() as p:
        p.save_person(replace(p.person(), names=["Ophelia Newname"]))
        assert logging_scrub.scrub("Ophelia Newname") == "[personal]"
    logging_scrub.clear_known_values()


def test_no_details_yet(store):
    store.create()
    ws = RealWorkspace(store)
    app = create_app("t", 8765, workspace=ws)
    c = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)
    c.cookies.set(COOKIE, "t")
    page = c.get("/")
    assert page.status_code == 400 and "no personal details" in page.text


def test_switching_person_shows_the_other_one(client, store, profile):
    make(profile.conn, 1, "firstco")
    assert "firstco" in client.get("/cases").text
    second, _code = store.create()
    with store.open(second) as other:
        other.save_person(replace(profile.person(), display_name="Second One"))
        make(other.conn, 1, "secondco")
    csrf = client.app.state.dashboard.csrf
    for pid, mine, theirs in ((second, "secondco", "firstco"), (profile.id, "firstco", "secondco")):
        client.post("/people/switch", data={"csrf": csrf, "profile": pid})
        page = client.get("/cases").text
        assert mine in page and theirs not in page


def test_pages_while_another_thread_writes(client, store, profile):
    """Every page, over and over, while cases are opened and moved on another connection."""
    for n in range(5):
        make(profile.conn, n)
    stop, failed = threading.Event(), []

    def check():
        with store.open() as p:
            n = 0
            while not stop.is_set() and n < 150:
                n += 1
                stop.wait(0.02)
                case = make(p.conn, n, "race")
                transition(p.conn, case, Status.QUEUED)

    thread = threading.Thread(target=check)
    thread.start()
    try:
        for _ in range(3):
            for path in ("/", "/cases", "/brokers", "/needs", "/reports", "/approve", "/activity",
                         "/details", "/scan"):  # fmt: skip
                page = client.get(path)
                if page.status_code != 200:
                    failed.append((path, page.status_code))
    finally:
        stop.set()
        thread.join()
    assert not failed
    assert len(all_cases(profile.conn)) > 5


def test_every_kind_of_letter_has_its_words_under_activity():
    """Without them the page showed the kind's own name: "form"."""
    from stealth import followups
    from stealth_app import views

    sent = {"request", "complaint", "response", "extra_email", "chase", *followups.NEW_KINDS}
    sent.discard("phone")  # kept as an answer to their request
    assert all(("out", kind) in views.MESSAGE_TEXT for kind in sent)
