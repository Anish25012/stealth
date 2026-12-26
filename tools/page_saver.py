# ruff: noqa: E402 - src/ has to be on the path before Stealth can be imported
"""Save every page's HTML, to prove that a change to the code changes nothing the person sees.

    python tools/page_saver.py C:/somewhere/big C:/somewhere/before           # the old code
    python tools/page_saver.py C:/somewhere/big C:/somewhere/after            # the new code
    python tools/page_saver.py --compare C:/somewhere/before C:/somewhere/after

The profile is one made by `tools/big_profile.py`. The app runs on a throwaway copy of it with the
clock stopped, and what is new in every run (the form token, the copy's folder) is blanked, so
two runs of the same code give the same bytes. To run it on an older version, unpack that version
in a folder of its own, copy this file into its `tools`, and run it there.

The same profile is shown in several ways (see `VARIANTS`), so pages with different settings, in
another country and with untidy histories are compared too. Kept out of the repository: the pages
are made up, but there are thousands of them.
"""

from __future__ import annotations

import argparse
import dataclasses
import http.client
import json
import re
import sys
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for _folder in (str(ROOT), str(ROOT / "src")):
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

from stealth import emails
from stealth.cases import waiting
from stealth.cases.state import Case, Status, all_cases
from stealth.core import clock
from stealth.db import events
from stealth.forms import flow
from stealth.profiles.store import Profile
from stealth_app import tasks, views
from stealth_app.server import COOKIE
from tools import page_timer

TOKEN = re.compile(rb'(name="csrf" value=")[^"]*')
MESSAGES = 40  # opened one by one, of the hundreds there are


# The same profile, shown in other ways ---------------------------------------------------------


def _as_it_is(_profile: Profile) -> None:
    pass


def _asks_first(profile: Profile) -> None:
    profile.save_settings(autopilot=False)


def forms_on(profile: Profile) -> None:
    """With web forms on, as many ways as there are for one to have gone so far, and each reply
    to read as if a link in it had just been left for the person."""
    profile.save_settings(forms="show", forms_approved=3)
    cases = all_cases(profile.conn)
    for case in cases:
        if case.status is Status.REPLIED:
            events.append(profile.conn, "verify_skipped", case_id=case.id, reason="Left for you.")
    waiting = [c for c in cases if c.status is Status.AWAITING_FORM]
    for n, case in enumerate(waiting):
        for happened in (
            ("form_blocked",),
            ("form_ready", "form_blocked"),
            ("form_blocked", "form_attempt"),
            (),
        )[n % 4]:
            events.append(
                profile.conn, happened, case_id=case.id, round=case.round, reason="It asks for ID."
            )


def _elsewhere(profile: Profile) -> None:
    profile.save_person(dataclasses.replace(profile.person(), country="DE"))


def untidy(profile: Profile) -> None:
    """What the made-up days never leave: things seconds apart, on both sides of a minute, at the
    same moment, out of order, with no reading, and two companies with one name."""
    conn = profile.conn
    cases = all_cases(conn)
    now = clock.now()
    for n, case in enumerate(cases):
        for step in range(n % 4):
            moment = now - timedelta(days=n % 9, seconds=31 * step + n, microseconds=n % 3)
            with clock.frozen_at(moment):
                events.append(conn, "note", case_id=case.id, actor="you", reason=f"Note {step}")
        if n % 5 == 0:
            for order in range(2):  # at the same moment: the later row is the newer one
                _reply(conn, case.id, now - timedelta(days=1), f"{n}-{order}", n % 10 == 0)
        if n % 7 == 0:
            late = now - timedelta(minutes=n)
            with clock.frozen_at(late):
                events.append(
                    conn, "status_changed", case_id=case.id, before="sent", after="replied"
                )
                events.append(conn, "reply_received", case_id=case.id, reading="removed")
            _reply(conn, case.id, late + timedelta(seconds=n % 60), f"late-{n}", False)
    for one, other in zip(cases[::6], cases[1::6], strict=False):
        conn.execute("UPDATE cases SET broker_name = ? WHERE id = ?", (one.broker_name, other.id))
    conn.execute("UPDATE sender_request SET state = 'skipped' WHERE case_id % 2 = 0")
    # One of their addresses now has a mailbox of its own, which letters can be sent from.
    person = profile.person()
    address = person.emails[-1]
    conn.execute(
        "INSERT OR REPLACE INTO extra_mailbox VALUES (?, 'icloud-password', 'smtp.test', 1, "
        "'none', 'imap.test', 1, 'none', ?, ?)",
        (address, address, now.isoformat()),
    )
    emails.sync(profile)


def _reply(conn: Any, case_id: int, at: datetime, name: str, read: bool) -> None:
    path = conn.execute(
        "SELECT path FROM message WHERE direction = 'in' AND kind = 'reply' LIMIT 1"
    ).fetchone()["path"]
    reading = {
        "kind": "sender_only",
        "confident": True,
        "proven": True,
        "quote": "We only searched the address you wrote from.",
        "urls": ["https://example.test/confirm"],
    }
    conn.execute(
        "INSERT INTO message (case_id, direction, kind, rfc_message_id, sender, subject, "
        "occurred_at, path, sha256, classification) VALUES (?, 'in', 'reply', ?, ?, ?, ?, ?, ?, ?)",
        (
            case_id,
            f"<untidy-{name}@example.test>",
            "privacy@example.test",
            f"Untidy {name}",
            at.isoformat(),
            path,
            "0" * 64,
            json.dumps(reading) if read else None,
        ),
    )


def questions(profile: Profile) -> None:
    """Whatever only the person can answer, in each way it can stand: an email says a letter didn't
    arrive, a company wrote after its case was over, a link waits beside another reply, an email
    can't be read, and one may have gone."""
    conn = profile.conn
    began = clock.now() - timedelta(days=2)
    path = conn.execute("SELECT path FROM message WHERE direction = 'in' LIMIT 1").fetchone()[0]

    def note(case: Case, minutes: float, type_: str, **more: Any) -> None:
        with clock.frozen_at(began + timedelta(minutes=minutes)):
            events.append(conn, type_, case_id=case.id, **more)

    def came(case: Case, minutes: float, kind: str, reading: dict[str, Any]) -> int:
        """An email, and for a reply its event."""
        number: int = conn.execute(
            "INSERT INTO message (case_id, direction, kind, rfc_message_id, sender, subject, "
            "occurred_at, path, sha256, classification) "
            "VALUES (?, 'in', ?, ?, 'privacy@example.test', 'About you', ?, ?, ?, ?)",
            (
                case.id,
                kind,
                f"<question-{case.id}-{minutes}@example.test>",
                (began + timedelta(minutes=minutes)).isoformat(),
                path,
                "0" * 64,
                json.dumps(reading),
            ),
        ).lastrowid
        if kind == "reply":
            note(case, minutes, "reply_received", reading=reading["kind"])
        return number

    readings: list[dict[str, Any]] = [
        {"kind": "removed", "confident": True, "proven": True, "sender": "confirmed"},
        {"kind": "removed", "confident": True, "proven": True, "notice": True},
        {"kind": "removed", "confident": False, "proven": True, "marketing_only": True},
        {"kind": "no_data", "confident": True, "proven": True, "sender": "failed"},
        {"kind": "refused", "confident": True, "proven": False, "sender": "unconfirmed"},
        {"kind": "unknown", "confident": False, "proven": True, "unreadable": True},
        {"kind": "id_requested", "confident": True, "proven": True, "earlier": True},
        {"kind": "acknowledged", "confident": True, "proven": True},
    ]
    link = {
        "kind": "verify_link",
        "confident": True,
        "proven": True,
        "tied": True,
        "sender": "confirmed",
        "urls": ["https://example.test/confirm"],
    }
    met: Counter[Status] = Counter()
    for case in all_cases(conn):
        n = met[case.status]
        met[case.status] += 1
        reading = {**readings[n % len(readings)], "quote": "What they wrote.", "scores": {}}
        if case.status in waiting.CAN_BOUNCE:
            if n % 5 < 3:
                number = came(case, n, "unmatched_bounce", {"sender": ""})
                if n % 5 < 2:
                    contact = (case.contact or "").lower()
                    note(case, n + 3, waiting.BOUNCE_UNSURE, contact=contact, message=number)
                if n % 5 == 1:
                    note(case, n + 9, waiting.BOUNCE_ANSWERED, actor="you", bounced=False)
            else:
                conn.execute(
                    "INSERT INTO stuck_mail (name, mailbox, case_id, first_tried, last_tried, "
                    "tries, set_aside_at) VALUES (?, 'me@example.test', ?, '2026-12-01', "
                    "'2026-12-03', 3, '2026-12-03T09:00:00+00:00')",
                    (f"stuck-{case.id}", case.id if n % 5 == 3 else None),
                )
        elif case.status is Status.AWAITING_FORM or case.status in views.READS_REPLIES:
            came(case, n, "reply", link)
            note(case, n + 1, "verify_skipped", reason="the page asks for more")
            if n % 3 == 1:
                note(case, n + 2, waiting.LINK_CONFIRMED, actor="you", links=[])
            if n % 3 == 2:
                came(case, n + 4, "reply", reading)
        elif case.status not in (Status.DRAFT, Status.QUEUED):
            came(case, n, "reply", reading)
            if n % 3 == 1:
                note(case, n + 2, waiting.REPLY_READ, actor="you")
        if case.status is Status.BOUNCED:
            contact = (case.contact or "").lower()
            note(case, n + 5, "address_search", contact=contact, reason="None was found.")
        for again in range(n % 4):  # one link, by way of a page or two
            note(case, 30 + 2 * again, "link_opening", link_sha256="0")
    letter = conn.execute(
        "SELECT c.id FROM cases c WHERE c.status = 'sent' ORDER BY c.id LIMIT 1"
    ).fetchone()
    if letter is not None:
        conn.execute(
            "INSERT INTO delivery SELECT id, 'response', 'phone', 'you', status, round, "
            "'<may-have-gone@example.test>', X'00', ? FROM cases WHERE id = ?",
            (began.isoformat(), letter["id"]),
        )


# What is done to the copy, and what is switched on while its pages are drawn.
VARIANTS: dict[str, tuple[Callable[[Profile], None], list[tuple[Any, str, Any]]]] = {
    "as-it-is": (_as_it_is, []),
    "asks-first": (_asks_first, []),
    "held-back-on": (forms_on, [(flow, "AVAILABLE", True), (tasks, "LINK_BUTTON", True)]),
    "elsewhere": (_elsewhere, []),
    "untidy": (untidy, []),
    "questions": (questions, []),
}


def paths(app: page_timer.Running, count: int) -> list[str]:
    """Every page there is to look at: the timed ones, each company's, each filter and step."""
    found = [*page_timer.pages(app).values()]
    with app.workspace.store.open() as profile:
        conn = profile.conn
        found += [f"/cases/{case.broker_id}" for case in all_cases(conn)]
        found += [
            f"/cases/{row['broker_id']}/messages/{row['id']}"
            for row in conn.execute(
                "SELECT m.id, c.broker_id FROM message m JOIN cases c ON c.id = m.case_id "
                "ORDER BY m.id LIMIT ?",
                (MESSAGES,),
            )
        ]
        found += [f"/scan/{row['id']}" for row in conn.execute("SELECT id FROM scan_result")]
        found += [f"/recovery/{row['id']}" for row in conn.execute("SELECT id FROM incident")]
        found += [
            f"/companies/add/{row['id']}" for row in conn.execute("SELECT id FROM custom_company")
        ]
        today = views.today_for(profile)
    found += [f"/reports/monthly/{today.year}-{month:02d}" for month in range(8, 13)]
    found += [f"/cases?show={key}" for key in views.FILTERS]
    found += [f"/cases?group={key}" for key in views.GROUPS]
    found += [f"/cases?sort={key}" for key in ("company", "status", "due")]
    found += ["/cases?q=data", "/cases?q=nothing-like-it", "/brokers?q=media", "/brokers?risk=no"]
    found += [f"/brokers?risk={level}" for level in ("higher", "medium", "lower")]
    found += [f"/needs/one?at={n}" for n in range(count + 2)]
    found += ["/details/follow-up", "/details?note=added", "/approve?from=needs", "/scan?opened=1"]
    return list(dict.fromkeys(found))


def _get(app: page_timer.Running, connection: http.client.HTTPConnection, path: str) -> bytes:
    connection.request("GET", path, headers={"Cookie": f"{COOKIE}={app.server.token}"})
    response = connection.getresponse()
    body = response.read()
    body = TOKEN.sub(rb"\1BLANKED", body)
    for folder in (app.made.home.as_posix(), str(app.made.home)):
        body = body.replace(folder.encode(), b"FOLDER")
    where = response.getheader("Location") or ""
    return f"{response.status} {where}\n".encode() + body


def save(home: Path, out: Path, variants: list[str]) -> int:
    saved = 0
    for name in variants:
        prepare, switches = VARIANTS[name]
        with page_timer.app_on(home) as app:
            with app.workspace.store.open() as profile:
                prepare(profile)
            for target, attribute, value in switches:
                patch.object(target, attribute, value).start()
            try:
                connection = http.client.HTTPConnection("127.0.0.1", app.server.port, timeout=120)
                needs = _get(app, connection, "/needs").count(b"<article")
                listed = paths(app, max(needs, 60))
                folder = out / name
                folder.mkdir(parents=True, exist_ok=True)
                for path in listed[:21]:  # the first look at a page can settle things for the day
                    _get(app, connection, path)
                pages = {path: _get(app, connection, path) for path in listed}
            finally:
                patch.stopall()
        for n, (path, body) in enumerate(pages.items()):
            tidy = re.sub(r"[^A-Za-z0-9.=-]+", "_", path).strip("_") or "dashboard"
            (folder / f"{n:04d}-{tidy[:80]}.html").write_bytes(body)
        saved += len(pages)
        print(f"{name}: {len(pages)} pages", flush=True)
    return saved


def compare(before: Path, after: Path) -> int:
    """How many pages differ. Every difference is named."""
    old = {p.relative_to(before).as_posix(): p for p in before.rglob("*.html")}
    new = {p.relative_to(after).as_posix(): p for p in after.rglob("*.html")}
    different = [f"only in one: {name}" for name in sorted(old.keys() ^ new.keys())]
    different += [
        f"differs: {name}"
        for name in sorted(old.keys() & new.keys())
        if old[name].read_bytes() != new[name].read_bytes()
    ]
    for line in different:
        print(line)
    failed = sum(not p.read_bytes().startswith((b"200", b"303")) for p in old.values())
    print(f"{len(old.keys() & new.keys())} pages compared, {len(different)} differences.")
    print(f"{failed} of the pages before were errors.")
    return len(different)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("first", type=Path, help="the made-up profile, or the pages before")
    parser.add_argument("second", type=Path, help="where to save, or the pages after")
    parser.add_argument("--compare", action="store_true", help="compare two folders of pages")
    parser.add_argument("--only", choices=VARIANTS, action="append", help="just this variant")
    args = parser.parse_args()
    if args.compare:
        return 1 if compare(args.first, args.second) else 0
    print(f"{save(args.first, args.second, args.only or list(VARIANTS))} pages saved")
    return 0


if __name__ == "__main__":
    sys.exit(main())
