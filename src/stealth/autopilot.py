"""Autopilot: Stealth runs itself, and leaves the person only what a person must do.

With Autopilot on, the daily check (in the desktop app) does without asking:

- first letters to core companies, in daily batches within the daily send limit;
- repeat requests when they fall due;
- formal complaints after a missed deadline or a refusal (the inbox, spam included, is read
  first, so a reply that arrived late still counts).

Still the person's, even on Autopilot: anything involving ID documents, web forms (unless they
chose to have those sent by themselves: `stealth.forms.flow`), deleting old accounts they
haven't marked Delete, replies Stealth can't read with confidence, ICO complaints (the ICO only
takes them through its own website), and letters to optional (extended) companies.

It answers or chases a company once per request (see `followups`): polite pushback on an ID
request that names no documents, the first letter's details when asked for more, a chase when a
reply only confirms an opt-out, "an email request is valid" when they point to a web form, an
answer to "how do you know us?", and the phone number in international form when they ask for
the country code. A reply saying they can only find people by a device ID is held nothing, not a
refusal, so no complaint goes. When a letter bounces, or a reply names the company that really
controls the data, it finds the address on that company's own website (see `addresses`).

A start date (`autopilot_from`) holds first letters and repeats until that day; everything else
carries on.

It also opens a company's "click to confirm your request" link, under the strict rules in
`inbox.verify`.

Every letter Autopilot sends is in the audit trail as an `autopilot` event by `ACTOR`, which is
what the "Sent automatically" list reads.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from stealth.cases import deliveries
from stealth.cases.state import (
    Case,
    MovedOnError,
    Status,
    all_cases,
    get_case,
    transition,
)
from stealth.db import events
from stealth.profiles.models import Settings
from stealth.profiles.store import Profile

ACTOR = "stealth (autopilot)"
EVENT = "autopilot"

WHAT = {
    "request": "First letter",
    "repeat": "Repeat request",
    "complaint": "Formal complaint",
    "response": "Reply to their request",
    "chase": "Chased a vague answer",
    "verify": "Confirmation link opened",
    "custom": "Letter to a company you added",
    "readdress": "Wrote again to a new address",
    "email_first": "Found an email address for a web form",
    "form": "Web form filled in and sent",
}


def is_on(settings: Settings) -> bool:
    return settings.autopilot


def starts_on(settings: Settings) -> date | None:
    """The day Autopilot may start sending first letters and repeats, if the person chose one."""
    if not settings.autopilot_from:
        return None
    try:
        return date.fromisoformat(settings.autopilot_from)
    except ValueError:
        return None


def sends_letters(settings: Settings, today: date) -> bool:
    """Autopilot is on, and its start date (if any) has come."""
    start = starts_on(settings)
    return settings.autopilot and (start is None or today >= start)


def complaints_automatic(settings: Settings) -> bool:
    """Complaints go without asking on Autopilot, or when the person chose just that."""
    return settings.autopilot or settings.auto_complaints


def handles_draft(settings: Settings, case: Case) -> bool:
    """A draft Autopilot will send by itself: core companies only. Optional ones still ask, and
    so does one the person unticked on the approve page: that waits until they tick it again."""
    return (
        settings.autopilot
        and case.status is Status.DRAFT
        and case.tier == "core"
        and case.broker_id not in settings.held_back
    )


def queued_it(profile: Profile, case: Case) -> bool:
    """Whether this letter is waiting to go because Autopilot said so, not the person."""
    if case.status is not Status.QUEUED:
        return False
    moves = [e for e in events.for_case(profile.conn, case.id) if e["type"] == "status_changed"]
    return bool(moves) and moves[-1]["actor"] == ACTOR


def lined_up(profile: Profile) -> tuple[list[Case], list[tuple[int, str]]]:
    """What Autopilot has queued and not sent: letters, and requests from the person's other
    addresses (case and address)."""
    conn = profile.conn
    going = {d.case_id for d in deliveries.under_way(conn)}
    letters = [c for c in all_cases(conn) if c.id not in going and queued_it(profile, c)]
    requests = []
    for row in conn.execute("SELECT case_id, address FROM sender_request WHERE state = 'queued'"):
        if asked_for(profile, row["case_id"], row["address"]):
            requests.append((row["case_id"], row["address"]))
    return letters, requests


def asked_for(profile: Profile, case_id: int, address: str) -> bool:
    """Whether a request from this other address of theirs was Autopilot's idea, not theirs."""
    asked = [
        e["actor"]
        for e in events.for_case(profile.conn, case_id)
        if e["type"] == "sender_request_queued" and address in e["payload"].get("addresses", [])
    ]
    return bool(asked) and asked[-1] == ACTOR


def stand_down(profile: Profile) -> list[str]:
    """Autopilot is off: everything it had lined up and not sent waits for the person instead.

    A letter it queued goes back to "Waiting for your OK", keeping any new address it was given.
    A request it was about to send from another of the person's addresses is taken back, so they
    are asked. Anything the person approved stays as it is, and so does a letter that is on its
    way or may have gone: only its answer, or the person, can say. Safe to call again. Returns
    the companies it held."""
    conn = profile.conn
    held = []
    letters, requests = lined_up(profile)
    for case in letters:
        try:
            transition(conn, case, Status.DRAFT, reason="Autopilot was switched off")
        except MovedOnError:
            continue  # it went, or was dealt with, this instant
        held.append(case.broker_name)
    for case_id, address in requests:
        conn.execute(
            "DELETE FROM sender_request WHERE case_id = ? AND address = ? AND state = 'queued'",
            (case_id, address),
        )
        held.append(get_case(conn, case_id).broker_name)
    return held


def record(profile: Profile, case: Case, what: str, detail: str = "", **extra: Any) -> None:
    """Note in the audit trail that Autopilot did this, for the "Sent automatically" list."""
    assert what in WHAT, what
    events.append(
        profile.conn, EVENT, case_id=case.id, actor=ACTOR, what=what, reason=detail, **extra
    )


@dataclass(frozen=True)
class Done:
    case: Case
    what: str  # a key of WHAT
    label: str
    detail: str
    at: datetime


def sent_automatically(profile: Profile, limit: int = 500) -> list[Done]:
    """Everything Autopilot sent or did, newest first."""
    rows = profile.conn.execute(
        "SELECT e.at, e.payload, c.broker_id FROM event e JOIN cases c ON c.id = e.case_id "
        "WHERE e.type = ? ORDER BY e.id DESC LIMIT ?",
        (EVENT, limit),
    ).fetchall()
    # Read after the events, so every company named there is among them.
    cases = {case.broker_id: case for case in all_cases(profile.conn)}
    done = []
    for row in rows:
        payload: dict[str, Any] = json.loads(row["payload"])
        what = str(payload.get("what", ""))
        done.append(
            Done(
                case=cases[row["broker_id"]],
                what=what,
                label=WHAT.get(what, what),
                detail=str(payload.get("reason", "")),
                at=datetime.fromisoformat(row["at"]),
            )
        )
    return done
