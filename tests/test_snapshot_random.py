"""Random small histories, each bulk loader against its one-company function, and
a Dashboard read for real while another thread opens cases."""

import json
import random
import threading
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from stealth import emails, senders
from stealth.cases import engine, waiting
from stealth.cases.state import Status, all_cases, find_case, transition
from stealth.core import clock
from stealth.custom import store as custom
from stealth.db import events
from stealth.inbox import classifier, responses
from stealth.scan import results as scans
from stealth_app import insights, newest, snapshot, tasks
from stealth_app.server import COOKIE, create_app
from stealth_app.workspace import RealWorkspace

from .helpers import email_broker, registry
from .test_query_growth import check_mail_is_as_one_by_one, told
from .test_snapshot_checks import make

NOW = datetime(2026, 10, 25, 1, 0, 10, tzinfo=UTC)  # just after the UK clocks go back
KINDS = [*classifier.LABELS, "no-such-kind"]
STATES = ["queued", "sent", "sent", "replied", "replied", "needs_you", "awaiting_form", "removed"]


def fill(profile, r):
    conn = profile.conn
    letters = {}
    for n, text in enumerate(["old.address@example.org", "test.person@example.org", "nobody"]):
        path = profile.folder / f"letter{n}.eml"
        path.write_text(f"Subject: x\nContent-Type: text/plain\n\n{text}\n", "utf-8")
        letters[n] = path.name
    for n in range(8):
        with clock.frozen_at(NOW - timedelta(days=r.randrange(40))):
            make(conn, n)
        conn.execute(
            "UPDATE cases SET status=?, contact=?, method=?, tier=?, broker_name=?, "
            "last_request_on=? WHERE broker_id=?",
            (r.choice(list(Status)).value, r.choice([None, "p@x.test", "p@x.test"]),
             r.choice(["email", "email", "form"]), r.choice(["core", "extended"]),
             r.choice(["Same", "Same", f"Ünique {n}", "数据"]),
             r.choice([None, "2026-10-01"]), f"co-{n}"),
        )  # fmt: skip
    n = 0
    for case in all_cases(conn):
        shared = NOW - timedelta(seconds=r.randrange(200))
        for _ in range(r.choice([0, 0, 1, 2, 5])):
            n += 1
            incoming = r.random() < 0.6
            reading = r.choice([None, "", json.dumps({
                "kind": r.choice([classifier.SENDER_ONLY, *KINDS]), "confident": r.random() < 0.8,
                "proven": r.random() < 0.8, "quote": "", "urls": [],
                "sender": r.choice(["", "confirmed", "failed"]), "earlier": r.random() < 0.1,
                "notice": r.random() < 0.2})])  # fmt: skip
            conn.execute(
                "INSERT INTO message (case_id, direction, kind, rfc_message_id, sender, subject, "
                "occurred_at, path, sha256, classification) VALUES (?,?,?,?,?,?,?,?,'0',?)",
                (r.choice([case.id] * 6 + [None]), "in" if incoming else "out",
                 r.choice(["reply", "reply", "reply", "bounce", "unmatched_bounce"]
                          if incoming else ["request", "complaint"]),
                 f"<{n}>", r.choice([None, "", "test.person@example.org", "Stealth"]), "s",
                 r.choice([shared, NOW - timedelta(days=r.randrange(9))]).isoformat(),
                 letters[r.randrange(3)] if r.random() < 0.9 else "gone.eml", reading),
            )  # fmt: skip
        rare = r.choice([
            ["note"], [waiting.BOUNCE_UNSURE], ["link_opening"], ["link_opening", "note"],
            [waiting.BOUNCE_UNSURE, waiting.BOUNCE_ANSWERED], [waiting.LINK_CONFIRMED],
            [waiting.REPLY_READ, "address_search", "link_repeated", "verify_skipped"]])  # fmt: skip
        for _ in range(r.choice([0, 1, 4, 9])):
            with clock.frozen_at(r.choice([shared, NOW - timedelta(seconds=r.randrange(400))])):
                kind = r.choice(["status_changed", "reply_received", "autopilot", *rare, *rare])
                events.append(conn, kind, case_id=case.id, before=r.choice(STATES),
                              after=r.choice(STATES), actor=r.choice(["you", "stealth"]),
                              reading=r.choice(KINDS), what=r.choice(["request", "verify"]),
                              message=n, contact=r.choice(["p@x.test", "other@x.test"]),
                              bounced=r.random() < 0.5)  # fmt: skip
        for address in profile.person().emails:
            for table in ("sender_request", "email_followup"):
                if r.random() < 0.4:
                    conn.execute(
                        f"INSERT INTO {table} (case_id, address, state, queued_at) "
                        "VALUES (?,?,?,'x')",
                        (case.id, r.choice([address, address.upper()]),
                         r.choice(["queued", "sending", "sent", "skipped"])),
                    )  # fmt: skip
        for _ in range(r.choice([0, 0, 1, 3])):
            conn.execute(
                "INSERT INTO scan_result (site, broker_id, url, outcome, captured_at) "
                "VALUES ('s', ?, 'https://s.test', ?, ?)",
                (r.choice([None, case.broker_id]), r.choice(["pending", "listed", "not_listed"]),
                 r.choice([shared, NOW]).isoformat()),
            )  # fmt: skip


@pytest.mark.parametrize("seed", range(60))
def test_bulk_is_one_by_one(profile, seed):
    r = random.Random(seed)
    clock.set_time(NOW)
    fill(profile, r)
    conn, cases = profile.conn, all_cases(profile.conn)
    snap = snapshot.Snapshot(profile)
    for case in cases:
        assert snap.replies.reading(case) == responses.latest_reading(profile, case)
        assert tasks._history(snap, case) == events.for_case(conn, case.id)
    check_mail_is_as_one_by_one(profile)
    assert senders.wanted(profile) == [w for c in cases if (w := senders._wanted(profile, c))]
    known = profile.person().emails
    for states in (emails._OPEN, emails._SETTLED, set(Status)):
        alone = [
            emails.Missing(c, m) for c in cases if (m := emails._missing(profile, c, states, known))
        ]
        assert emails._find(profile, states) == alone
    ids = [c.broker_id for c in cases] + ["none"]
    for one, status in zip(ids, scans.statuses(profile, ids), strict=True):
        rows = [x for x in scans.all_results(profile) if x.broker_id == one]
        decided = [x for x in rows if x.outcome != scans.PENDING]
        assert status.last == (decided[0] if decided else None)
        assert status == scans.status_of(profile, one)
    stories = {c.id: told(profile, c) for c in cases}
    every = [(c, s) for c in cases for s in stories[c.id]]
    every.sort(key=lambda x: x[1].at, reverse=True)
    for limit in range(len(every) + 2):
        assert newest.steps(profile, limit) == every[:limit]
    assert newest.last_steps(profile, cases) == {k: v[0] for k, v in stories.items() if v}
    assert not custom.sent_automatically(profile)
    written = [c for c in cases if c.contact]
    for case, letter in zip(written, engine.draft_letters(profile, written), strict=True):
        assert letter.get_content() == engine.draft_letter(profile, case).get_content()
        assert find_case(conn, case.broker_id) == case


def test_dashboard_beside_a_real_writer(store, profile, monkeypatch):
    """No hook: a thread opens cases as `open_cases` does, and the Dashboard is read meanwhile."""
    for n in range(8):
        with clock.frozen_at(clock.now() - timedelta(minutes=60 + n)):
            transition(profile.conn, make(profile.conn, n), Status.QUEUED)
    ws = RealWorkspace(store)
    monkeypatch.setattr(ws, "_brokers", registry(email_broker("co-0")))
    app = create_app("t", 8765, workspace=ws)
    client = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)
    client.cookies.set(COOKIE, "t")
    client.get("/")
    stop = threading.Event()

    def check():
        with store.open() as p:
            n = 0
            while not stop.is_set() and n < 400:
                n += 1
                make(p.conn, n, "race")

    thread = threading.Thread(target=check)
    thread.start()
    counts = []
    try:
        for _ in range(12):
            text = client.get("/").text
            feed = text[text.index('id="activity-h"') :]
            counts.append(feed.count('<p class="what">'))
    finally:
        stop.set()
        thread.join()
    assert min(counts) >= 6, f"lines of recent activity shown each time: {counts}"
    assert insights.recent(profile, 6)
