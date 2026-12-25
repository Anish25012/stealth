"""The newest steps of every company's story, without telling every story in full.

A company's page shows its whole story (`views.story`). The Dashboard, Activity and Requests want
only the newest few steps. What a story leaves out depends only on what else happened to that
company in the same minute, and a minute in which anything happened always leaves at least one
step. So this finds out when everything happened, picks the newest minutes, and reads just those.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

from stealth.cases.state import Case
from stealth.db import events
from stealth.profiles.store import Profile
from stealth_app import snapshot, views

Minute = tuple[datetime, int]  # a minute, and the case it happened to


class _When:
    """The minute of everything that has happened, for each case."""

    def __init__(self, snap: snapshot.Snapshot) -> None:
        self.events: dict[Minute, list[int]] = {}
        self.messages: dict[Minute, list[int]] = {}
        for found, rows in (
            (self.events, events.times(snap.conn)),
            (self.messages, views.message_times(snap)),
        ):
            for row_id, case_id, at in rows:
                moment = datetime.fromisoformat(at).replace(second=0, microsecond=0)
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=UTC)
                found.setdefault((moment, case_id), []).append(row_id)


def _stories(snap: snapshot.Snapshot, minutes: Iterable[Minute]) -> dict[int, list[views.Step]]:
    """Each case's story, newest first, told only for these minutes."""
    when = snap.once(_When)
    minutes = list(minutes)
    happened = events.some(snap.conn, [n for m in minutes for n in when.events.get(m, ())])
    letters = views.some_messages(snap, [n for m in minutes for n in when.messages.get(m, ())])
    return {
        case_id: views.steps(snap, happened.get(case_id, []), letters.get(case_id, []))
        for case_id in {case_id for _minute, case_id in minutes}
    }


def last_steps(profile: Profile, cases: Iterable[Case]) -> dict[int, views.Step]:
    """The first step of `views.story` for each case that has one."""
    snap = snapshot.of(profile)
    when = snap.once(_When)
    wanted = {case.id for case in cases}
    latest: dict[int, datetime] = {}
    for minute, case_id in (*when.events, *when.messages):
        if case_id in wanted and minute >= latest.get(case_id, minute):
            latest[case_id] = minute
    stories = _stories(snap, [(minute, case_id) for case_id, minute in latest.items()])
    return {case_id: story[0] for case_id, story in stories.items() if story}


def steps(profile: Profile, limit: int) -> list[tuple[Case, views.Step]]:
    """The newest steps of every case's story together, newest first. Steps at the same moment
    go in the order of the companies' names."""
    if limit <= 0:
        return []
    snap = snapshot.of(profile)
    when = snap.once(_When)
    # Only the companies this page knows: a check may have opened more since it read them, and
    # their minutes would take the newest places and then show nothing.
    known = {case.id for case in snap.cases}
    minutes = {m for m in (*when.events, *when.messages) if m[1] in known}
    ordered = sorted(minutes, key=lambda m: m[0], reverse=True)
    if len(ordered) > limit:
        # Each has a step at least, so nothing older than this one's minute can be shown.
        oldest = ordered[limit - 1][0]
        ordered = [m for m in ordered if m[0] >= oldest]
    stories = _stories(snap, ordered)
    found = [(case, step) for case in snap.cases for step in stories.get(case.id, ())]
    found.sort(key=lambda item: _moment(item[1]), reverse=True)
    return found[:limit]


def _moment(step: views.Step) -> datetime:
    return step.at if step.at.tzinfo else step.at.replace(tzinfo=UTC)
