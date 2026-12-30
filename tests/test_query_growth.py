"""No page may ask the database more questions because the person has more companies, and what a
page reads for every company at once must be what it would read one company at a time.

The quick tests make one small made-up profile with a company of every kind, and compare it with
the same profile holding every company three times over. The slow ones use profiles of 50 and 150
companies, which take a few minutes, so they only run when asked for. The counts are the same on
any machine, however busy.

    STEALTH_SLOW_TESTS=1 pytest tests/test_query_growth.py          (Git Bash, macOS, Linux)
    $env:STEALTH_SLOW_TESTS=1; pytest tests/test_query_growth.py    (PowerShell)
"""

import json
import os
import shutil
from dataclasses import replace
from datetime import date, timedelta

import pytest
from tools import big_profile, page_saver, page_timer
from tools.big_profile import (
    ASKED_AGAIN,
    COMPLAINED,
    DELETED_TWICE,
    FORM_TO_CONFIRM,
    LATEST,
    LINK_TO_CONFIRM,
    NOTHING,
    SILENT,
    WAITING,
    Story,
)

from stealth import addresses, autopilot, emails, relevance, senders, unsure
from stealth.cases import engine, waiting
from stealth.cases.state import Status, all_cases, find_case, get_case
from stealth.core import clock
from stealth.custom import store as custom
from stealth.db import events
from stealth.forms import flow
from stealth.inbox import responses
from stealth.scan import results as scans
from stealth_app import insights, newest, snapshot, tasks, views

slow = pytest.mark.skipif(
    not os.environ.get("STEALTH_SLOW_TESTS"), reason="slow: set STEALTH_SLOW_TESTS=1 to run it"
)

SMALL, BIG, TIMES = 50, 150, 3
TODAY = date(2026, 12, 24)
# One company of every kind that a page treats differently.
KINDS = (
    SILENT,
    DELETED_TWICE,
    Story(100, ((5, "sender"),)),  # only looked for the address it was written to from
    Story(LATEST - 3, ((3, "refused"),)),  # refused today
    Story(100, kind="us-form", category="people-search"),
    Story(100, kind="form", category="people-search"),
    Story(100, kind="extended", category="marketing-list"),  # its letter waits for an OK
    Story(100, ((10, "id"),)),
    Story(100, ((9, "unsure"),)),
    Story(60, ((8, "unsure"),)),  # not read, and now past its deadline
    Story(100, ((4, "bounce"),)),
    Story(70, ((12, "deleted"),), kind="added", category="other"),
    COMPLAINED,
    NOTHING,
    WAITING,
    ASKED_AGAIN,
    FORM_TO_CONFIRM,  # its web form's "click to confirm" email has come
    LINK_TO_CONFIRM,
)


def multiply(home, times):
    """Hold every company in a finished made-up profile `times` times: its case, history,
    letters and captures, under other names. Nothing is sent or read to do it."""
    note = big_profile.marker(home)
    made = big_profile.read(home)

    def copies(conn, table, columns, change):
        names = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
        kept = [n for n in names if n != "id" or table == "custom_company"]
        for row in conn.execute(f"SELECT * FROM {table} WHERE {columns} ORDER BY rowid").fetchall():
            new = {**dict(row), **change(dict(row))}
            conn.execute(
                f"INSERT INTO {table} ({', '.join(kept)}) VALUES ({', '.join('?' * len(kept))})",
                [new[n] for n in kept],
            )

    with made.store().open() as profile:
        conn = profile.conn
        first = {c.id: c.broker_id for c in all_cases(conn)}
        last = [
            conn.execute(f"SELECT max(id) FROM {t}").fetchone()[0]
            for t in ("event", "message", "scan_result")
        ]
        own = tuple(r["id"] for r in conn.execute("SELECT id FROM custom_company"))
        conn.execute("BEGIN")
        for n in range(2, times + 1):
            copies(
                conn, "cases", f"id IN ({', '.join(map(str, first))})",
                lambda r, n=n: {
                    "broker_id": f"{r['broker_id']}-{n}", "ref": f"{r['ref']}-{n}",
                    "broker_name": f"{r['broker_name']} {n}",
                },
            )  # fmt: skip
            ids = {old: find_case(conn, f"{broker}-{n}").id for old, broker in first.items()}
            copies(
                conn, "event", f"case_id IS NOT NULL AND id <= {last[0]}",
                lambda r, ids=ids: {"case_id": ids[r["case_id"]]},
            )  # fmt: skip
            copies(
                conn, "message", f"case_id IS NOT NULL AND id <= {last[1]}",
                lambda r, ids=ids, n=n: {
                    "case_id": ids[r["case_id"]], "rfc_message_id": f"{r['rfc_message_id']}-{n}"
                },
            )  # fmt: skip
            copies(
                conn, "scan_result", f"id <= {last[2]}",
                lambda r, n=n: {"broker_id": f"{r['broker_id']}-{n}"},
            )  # fmt: skip
            copies(
                conn, "custom_company", f"id IN {own!r}",
                lambda r, n=n: {"id": f"{r['id']}-{n}", "domain": f"{n}.{r['domain']}"},
            )  # fmt: skip
        conn.execute("COMMIT")
    brokers = [
        {**raw, "id": raw["id"] + (f"-{n}" if n > 1 else "")}
        for n in range(1, times + 1)
        for raw in note["brokers"]
    ]
    (home / big_profile.MARKER).write_text(
        json.dumps({**note, "brokers": brokers}), encoding="utf-8"
    )


@pytest.fixture(scope="module")
def homes(tmp_path_factory):
    """The small profile, and the same with every company three times."""
    folder = tmp_path_factory.mktemp("kinds")
    big_profile.build(folder / "once", companies_wanted=len(KINDS), today=TODAY, stories=KINDS)
    shutil.copytree(folder / "once", folder / "thrice")
    multiply(folder / "thrice", TIMES)
    return folder / "once", folder / "thrice"


def grew(small, big):
    assert small.keys() == big.keys()
    return [
        f"{page}: {small[page].queries} queries, then {big[page].queries} with more companies"
        for page in small
        if big[page].queries > small[page].queries
    ]


@pytest.mark.timeout(600)
def test_no_page_asks_more_when_there_are_more_companies(homes):
    once, thrice = (page_timer.count_queries(home) for home in homes)
    assert not (more := grew(once, thrice)), "\n" + "\n".join(more)
    for page, tally in thrice.items():
        # The company's own page asks the most: what waits, what may have gone, what bounced.
        assert tally.openings == 1 and tally.queries < 70, page
        # Who the person is, and every company, is read once for the whole page.
        if page != "People":
            assert tally.statements["SELECT * FROM person"] == 1, page


def one_letter(profile, case):
    """A case's letter from the one-company functions, looking up everything for it alone."""
    law = engine.jurisdiction_of(profile)
    return engine.request_message(
        profile.person(),
        profile.mail_account(),
        law,
        contact=case.contact,
        tier=case.tier,
        ref=case.ref,
        today=clock.local_date(law.tz),
        details=engine.details_for(profile, case),
        listing=case.custom_url,
    )


def with_held_back_features(homes, folder, monkeypatch):
    """Copies whose pages are drawn as they would be with web forms and links on buttons on."""
    copies = [shutil.copytree(home, folder / str(n)) for n, home in enumerate(homes)]
    for home in copies:
        made = big_profile.read(home)
        with clock.frozen_at(made.noon), made.store().open() as profile:
            page_saver.forms_on(profile)
    monkeypatch.setattr(flow, "AVAILABLE", True)
    monkeypatch.setattr(tasks, "LINK_BUTTON", True)
    return copies


@pytest.mark.timeout(600)
def test_no_page_asks_more_with_the_held_back_features_on(homes, tmp_path, monkeypatch):
    copies = with_held_back_features(homes, tmp_path, monkeypatch)
    with page_timer.app_on(copies[0]) as app, app.workspace.store.open() as profile:
        found = tasks.for_profile(profile, brokers=app.workspace.brokers())
        assert any(t.external for t in found)  # the link is on a button
        assert any("'s form needs you" in t.text for t in found)  # and a web form was tried
    once, thrice = (page_timer.count_queries(home) for home in copies)
    assert not (more := grew(once, thrice)), "\n" + "\n".join(more)


@pytest.mark.timeout(600)
def test_no_page_asks_more_with_questions_for_the_person(homes, tmp_path):
    copies = [shutil.copytree(home, tmp_path / str(n)) for n, home in enumerate(homes)]
    for home in copies:
        # At the moment the app is opened at, as the page saver does it: by the computer's own
        # clock the email that may have gone was "just now" for four minutes of 26 December 2026.
        made = big_profile.read(home)
        with clock.frozen_at(made.noon), made.store().open() as profile:
            page_saver.questions(profile)
    with page_timer.app_on(copies[1]) as app, app.workspace.store.open() as profile:
        found = tasks.for_profile(profile, brokers=app.workspace.brokers())
        kinds = {task.key.split("-")[0] for task in found}
        assert {"arrived", "look", "unsure", "later", "form", "read"} <= kinds
    once, thrice = (page_timer.count_queries(home) for home in copies)
    assert not (more := grew(once, thrice)), "\n" + "\n".join(more)


def may_have_gone(profile):
    """Every company that has been written to has an email in doubt: a letter's answer or the
    phone number, one from another address, and one about another address. Returns how many."""
    conn, then = profile.conn, (clock.now() - timedelta(days=1)).isoformat()
    cases = [case for case in all_cases(conn) if case.last_request_on]
    for case in cases:
        conn.execute(
            "INSERT OR REPLACE INTO delivery SELECT id, 'response', 'phone', 'you', status, round, "
            "'<in-doubt-' || id || '@example.test>', X'00', ? FROM cases WHERE id = ?",
            (then, case.id),
        )
        for table in ("sender_request", "email_followup"):
            conn.execute(
                f"INSERT OR REPLACE INTO {table} (case_id, address, state, queued_at, sent_at, raw)"
                " VALUES (?, 'second@example.test', 'sending', ?, ?, X'00')",
                (case.id, then, then),
            )
    return len(cases)


@pytest.mark.timeout(600)
def test_no_page_asks_more_when_more_emails_may_have_gone(homes, tmp_path):
    copies = [shutil.copytree(home, tmp_path / str(n)) for n, home in enumerate(homes)]
    for home in copies:
        made = big_profile.read(home)
        with clock.frozen_at(made.noon), made.store().open() as profile:
            written_to = may_have_gone(profile)
            kinds = {each.kind for each in unsure.every(profile)}
            assert len(kinds) == 3 and len(unsure.find(profile)) > 5
            for each in unsure.every(profile):  # with the right company
                assert each.case == get_case(profile.conn, each.case.id)
    assert written_to > 30
    once, thrice = (page_timer.count_queries(home) for home in copies)
    assert not (more := grew(once, thrice)), "\n" + "\n".join(more)


def check_mail_is_as_one_by_one(profile):
    """What waits on the person, worked out from the mail read for every case at once."""
    conn, cases = profile.conn, all_cases(profile.conn)
    some = snapshot.of(profile).mail
    for mail in (some, waiting.Mail(conn, [case.id for case in cases])):
        for case in cases:
            assert waiting.replies(conn, case, mail) == waiting.replies(conn, case)
            assert waiting.silent(conn, case, mail) == waiting.silent(conn, case)
            assert waiting.unsure_bounce(conn, case, mail) == waiting.unsure_bounce(conn, case)
            bounces = waiting.bounces(conn, case)
            assert waiting.bounces(conn, case, mail=mail) == bounces
            assert bounces.asked is None or case.id in mail.asked
            for one in (
                responses.message_to_read,
                responses.reading_to_show,
                responses.link_to_confirm,
            ):
                assert one(profile, case, mail) == one(profile, case), one.__name__
            log = events.for_case(conn, case.id)
            assert addresses.looked_for(profile, case, log) == addresses.looked_for(profile, case)


def told(profile, case):
    """A case's story as the pages that show only its newest steps have it."""
    return [replace(step, doubtful=None) for step in views.story(profile, case)]


def check_together_is_as_one_by_one(profile, brokers):
    """Everything read for all companies at once, against the functions that take one company."""
    conn = profile.conn
    snap = snapshot.of(profile)
    cases = all_cases(conn)
    assert snap.cases == cases and snap.person() == profile.person()

    for case in cases:
        assert snap.replies.reading(case) == responses.latest_reading(profile, case)
    check_mail_is_as_one_by_one(profile)

    histories = events.for_cases(conn, [case.id for case in cases])
    assert histories == {case.id: events.for_case(conn, case.id) for case in cases}
    assert events.for_cases(conn, []) == {}

    asked = [item for case in cases if (item := senders._wanted(profile, case))]
    assert senders.wanted(profile) == asked
    assert senders.wanted(profile, snap.cases, snap.replies) == asked

    person = profile.person()
    for states, found in (
        (emails._OPEN, emails.missing(profile)),
        (emails._SETTLED, emails.settled_without(profile)),
    ):
        assert found == [
            emails.Missing(case, left)
            for case in cases
            if (left := emails._missing(profile, case, states, person.emails))
        ]

    ids = [*(c.broker_id for c in cases), "no-such-company"]
    assert scans.statuses(profile, ids) == [scans.status_of(profile, i) for i in ids]
    decided = scans.decided_by_company(profile)
    known = custom.with_custom(profile, brokers)
    for case in cases:
        if broker := known.get(case.broker_id):
            last = scans.status_of(profile, broker.id).last
            unlikely = relevance.unlikely(profile, case, broker, decided)
            assert unlikely == relevance.unlikely(profile, case, broker)
            assert not (unlikely and last and last.outcome == scans.LISTED)

    done = autopilot.sent_automatically(profile)
    assert done and all(d.case == find_case(conn, d.case.broker_id) for d in done)

    assert any(c.status is Status.DRAFT for c in cases) and custom.sent_automatically(profile)
    written = [case for case in cases if case.contact]
    for case, letter in zip(written, engine.draft_letters(profile, written), strict=True):
        alone = one_letter(profile, case)
        assert (letter["To"], letter["Subject"]) == (alone["To"], alone["Subject"])
        assert letter.get_content() == alone.get_content(), case.broker_name

    stories = {case.id: told(profile, case) for case in cases}
    last = newest.last_steps(profile, cases)
    assert last == {id_: story[0] for id_, story in stories.items() if story}
    everything = [(case, step) for case in cases for step in stories[case.id]]
    everything.sort(key=lambda item: item[1].at, reverse=True)
    for limit in (0, 1, 2, 6, 7, 50, 200, len(everything), len(everything) + 1):
        assert newest.steps(profile, limit) == everything[:limit], limit
    assert [a.text for a in insights.recent(profile, 200)] == [s.text for _c, s in everything[:200]]


@pytest.mark.parametrize("tidy", [True, False, "questions"])
def test_together_is_as_one_by_one(homes, tidy):
    with page_timer.app_on(homes[1]) as app, app.workspace.store.open() as profile:
        if tidy == "questions":
            page_saver.questions(profile)
        elif not tidy:
            page_saver.untidy(profile)
            assert senders.wanted(profile)
        check_together_is_as_one_by_one(profile, app.workspace.brokers())


def test_a_snapshot_forgets_when_something_is_written(homes):
    with page_timer.app_on(homes[0]) as app, app.workspace.store.open() as profile:
        snap = snapshot.of(profile)
        assert snapshot.of(snap) is snap
        before = views.rows(snap)
        assert views.rows(snap) is before and snap.settings() is snap.settings()
        case = next(c for c in snap.cases if c.status is Status.AWAITING_FORM)
        engine.skip(profile, case.broker_id)
        snap.save_settings(daily_send_limit=7)
        now = {row.case.id: row.case.status for row in views.rows(snap)}
        assert now[case.id] is Status.SKIPPED and snap.settings().daily_send_limit == 7


# The big ones -----------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def big_homes(tmp_path_factory):
    homes = {}
    for size in (SMALL, BIG):
        homes[size] = tmp_path_factory.mktemp("companies") / str(size)
        big_profile.build(homes[size], companies_wanted=size, today=TODAY)
    return homes


@slow
@pytest.mark.timeout(900)
def test_no_page_asks_more_with_a_hundred_more_companies(big_homes):
    small, big = (page_timer.count_queries(big_homes[size]) for size in (SMALL, BIG))
    assert not (more := grew(small, big)), "\n" + "\n".join(more)
    for page in small:
        assert big[page].openings == small[page].openings == 1, page
        assert big[page].opening_queries == small[page].opening_queries, page


@slow
@pytest.mark.timeout(900)
def test_nor_with_the_held_back_features_on(big_homes, tmp_path, monkeypatch):
    copies = with_held_back_features(big_homes.values(), tmp_path, monkeypatch)
    small, big = (page_timer.count_queries(home) for home in copies)
    assert not (more := grew(small, big)), "\n" + "\n".join(more)


@slow
@pytest.mark.timeout(900)
@pytest.mark.parametrize("tidy", [True, False])
def test_together_is_as_one_by_one_for_every_company(big_homes, tidy):
    test_together_is_as_one_by_one((None, big_homes[BIG]), tidy)


def read_one_by_one(monkeypatch):
    """Put back the way pages were made before: nothing remembered, every company asked about by
    itself, and every company's whole story told."""

    class Replies:
        def __init__(self, profile):
            self.profile = profile

        def reading(self, case):
            return responses.latest_reading(self.profile, case)

    class Everything:
        def __contains__(self, _):
            return True

    class Mail:
        """Nothing has been read, so everything is asked about each company by itself."""

        asked = unmatched = Everything()

        def __contains__(self, _):
            return False

    def wanted(profile, _cases=None, _replies=None):
        found = (senders._wanted(profile, case) for case in all_cases(profile.conn))
        return [item for item in found if item]

    def find(profile, states):
        addresses = profile.person().emails
        return [
            emails.Missing(case, left)
            for case in all_cases(profile.conn)
            if (left := emails._missing(profile, case, states, addresses))
        ]

    def steps(profile, limit):
        cases = all_cases(profile.conn)
        found = [(case, step) for case in cases for step in told(profile, case)]
        return sorted(found, key=lambda item: item[1].at, reverse=True)[:limit]

    def last_steps(profile, cases):
        stories = {case.id: told(profile, case) for case in cases}
        return {id_: story[0] for id_, story in stories.items() if story}

    monkeypatch.setattr(snapshot.Snapshot, "once", lambda self, load, *given: load(self, *given))
    monkeypatch.setattr(snapshot, "LatestReplies", Replies)
    monkeypatch.setattr(snapshot.Snapshot, "mail", Mail())
    monkeypatch.setattr(senders, "wanted", wanted)
    monkeypatch.setattr(tasks, "_history", lambda profile, c: events.for_case(profile.conn, c.id))
    monkeypatch.setattr(emails, "_find", find)
    monkeypatch.setattr(newest, "steps", steps)
    monkeypatch.setattr(newest, "last_steps", last_steps)
    monkeypatch.setattr(
        scans, "statuses", lambda profile, ids: [scans.status_of(profile, i) for i in ids]
    )
    monkeypatch.setattr(
        engine,
        "draft_letters",
        lambda profile, cases: [one_letter(profile, c) for c in cases],
    )


@slow
@pytest.mark.timeout(1800)
def test_every_page_is_the_same_read_together_or_one_by_one(big_homes, tmp_path, monkeypatch):
    variants = ["as-it-is", "asks-first", "held-back-on", "untidy", "questions"]
    page_saver.save(big_homes[SMALL], tmp_path / "together", variants)
    with monkeypatch.context() as patched:
        read_one_by_one(patched)
        page_saver.save(big_homes[SMALL], tmp_path / "apart", variants)
    assert page_saver.compare(tmp_path / "apart", tmp_path / "together") == 0
