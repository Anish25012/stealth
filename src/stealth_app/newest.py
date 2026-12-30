"""The newest steps of every company's story, without telling every story in full.

A company's page shows its whole story (`views.story`). The Dashboard, Activity and Requests want
only the newest few steps. What a story leaves out depends only on what else happened to that
company in the same minute, and a minute in which anything happened nearly always leaves at least
one step. So this finds out when everything happened, picks the newest minutes, and reads just
those. There are two exceptions, and neither counts as a step here. The note that the person is
asked about a bounce is never shown. And Autopilot opening a link several times in a row is one
step, however long it takes, so a company whose links were opened more than once has its whole
story read.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime

from stealth.cases import waiting
from stealth.cases.state import Case
from stealth.db import events
from stealth.profiles.store import Profile
from stealth_app import snapshot, views

Minute = tuple[datetime, int]  # a minute, and the case it happened to
LINK_OPENING = "link_opening"


class _When:
    """The minute of everything that has happened, for each case."""

    def __init__(self, snap: snapshot.Snapshot) -> None:
        self.events: dict[Minute, list[int]] = {}
        self.messages: dict[Minute, list[int]] = {}
        types: dict[Minute, set[str]] = {}
        openings: Counter[int] = Counter()
        for row_id, case_id, at, type_ in events.times(snap.conn):
            minute = (_minute(at), case_id)
            self.events.setdefault(minute, []).append(row_id)
            types.setdefault(minute, set()).add(type_)
            openings[case_id] += type_ == LINK_OPENING
        for row_id, case_id, at in views.message_times(snap):
            self.messages.setdefault((_minute(at), case_id), []).append(row_id)
        self.all = {*self.events, *self.messages}
        # Those that leave a step for certain. A change of status does, unless a link was opened
        # in the same minute: that says it instead, and may itself be left out.
        self.certain = set(self.messages)
        for minute, found in types.items():
            hidden = {waiting.BOUNCE_UNSURE, LINK_OPENING}
            if LINK_OPENING in found:
                hidden.add("status_changed")
            if found - hidden:
                self.certain.add(minute)
        self.whole = {case_id for case_id, n in openings.items() if n > 1}


def _minute(at: str) -> datetime:
    moment = datetime.fromisoformat(at).replace(second=0, microsecond=0)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _stories(snap: snapshot.Snapshot, chosen: Iterable[Minute]) -> dict[int, list[views.Step]]:
    """Each case's story, newest first, told only for these minutes, or in full (`_When.whole`)."""
    when = snap.once(_When)
    minutes = set(chosen)
    if whole := {case_id for _minute, case_id in minutes} & when.whole:
        minutes |= {m for m in when.all if m[1] in whole}
    happened = events.some(snap.conn, [n for m in minutes for n in when.events.get(m, ())])
    by_form = {case.id for case in snap.cases if case.method == "form"}
    letters = views.some_messages(snap, [n for m in minutes for n in when.messages.get(m, ())])
    return {
        case_id: views.steps(
            snap,
            happened.get(case_id, []),
            letters.get(case_id, []),
            by_form=case_id in by_form,
        )
        for case_id in {case_id for _minute, case_id in minutes}
    }


def last_steps(profile: Profile, cases: Iterable[Case]) -> dict[int, views.Step]:
    """The first step of `views.story` for each case that has one (without its `doubtful`)."""
    snap = snapshot.of(profile)
    when = snap.once(_When)
    wanted = {case.id for case in cases}
    latest: dict[int, datetime] = {}
    for minute, case_id in when.certain:
        if case_id in wanted and minute >= latest.get(case_id, minute):
            latest[case_id] = minute
    stories = _stories(
        snap, [m for m in when.all if m[1] in wanted and m[0] >= latest.get(m[1], m[0])]
    )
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
    minutes = {m for m in when.all if m[1] in known}
    certain = sorted((m[0] for m in when.certain if m[1] in known), reverse=True)
    if len(certain) > limit:
        # Each has a step at least, so nothing older than this one's minute can be shown.
        minutes = {m for m in minutes if m[0] >= certain[limit - 1]}
    stories = _stories(snap, minutes)
    found = [(case, step) for case in snap.cases for step in stories.get(case.id, ())]
    found.sort(key=lambda item: _moment(item[1]), reverse=True)
    return found[:limit]


def _moment(step: views.Step) -> datetime:
    return step.at if step.at.tzinfo else step.at.replace(tzinfo=UTC)
