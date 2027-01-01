"""The dashboard's pages and the actions behind its buttons.

Plain HTML forms, no JavaScript framework: every action is a POST carrying a CSRF token, answered
with a redirect, so the back button and keyboard work as people expect. Anything slow (a cycle,
a batch of sends) runs as a background job with a progress page that refreshes itself.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import date
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from importlib import resources
from typing import Annotated, Any
from urllib.parse import parse_qs, quote, urlencode

import sqlcipher3
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from jinja2 import Environment, PackageLoader, select_autoescape
from starlette.responses import Response

from stealth import (
    __version__,
    addresses,
    alerts,
    autopilot,
    backup,
    cycle,
    emails,
    relevance,
    unsure,
)
from stealth.cases import deliveries, engine, waiting
from stealth.cases.fence import keep_to
from stealth.cases.state import Case, Status, all_cases, find_case
from stealth.core.errors import ProfileError, StealthError
from stealth.db import events
from stealth.db.connection import is_locked, one_step
from stealth.forms import flow
from stealth.guard import Guard
from stealth.inbox import responses, stuck
from stealth.inbox.processor import answer_bounce, answered_already
from stealth.mail import google_oauth
from stealth.mail.factory import open_drive
from stealth.profiles.store import Profile
from stealth.templates.render import format_date
from stealth_app import (
    app_update,
    appearance,
    autostart,
    insights,
    monthly,
    snapshot,
    tasks,
    updates,
    views,
)
from stealth_app.turn import STUCK_AFTER, BusyError, Turn
from stealth_app.turn import Status as Doing
from stealth_app.workspace import (
    BACKUP_PATIENCE,
    DemoWorkspace,
    Job,
    Jobs,
    RealWorkspace,
    Workspace,
    watch_for,
)
from stealth_app.workspace import forget as forget_form

log = logging.getLogger("stealth.app.dashboard")

# What can't be undone: a letter sent, someone deleted, a company skipped. While Stealth is busy
# these wait only where the person can see them waiting (app.js), and never go by themselves from
# the "one moment" page. app.js has the same list. By path, with what the button there says, or
# what it says for each of its choices.
FINAL: dict[str, str | tuple[str, dict[str, str]]] = {
    "/approve": ("action", {"approve": "Approve and send", "skip": "Skip them"}),
    "/cycle": "Check now",
    "/people/delete": "Delete for good",
    "/setup/restore": "Restore",
    "/updates/install": "Install now",
    "/details/remove": "Remove",
    "/details/follow-up": (
        "choice",
        {"send": "Send to the ticked companies", "skip": "Don't send a follow-up"},
    ),
    "/details/follow-up/again": "Send it again anyway",
    "/companies/add": "Find their privacy address",  # on Autopilot, a letter can follow
    "/companies/add/[^/]+": "Add this company",
    "/companies/add/[^/]+/forget": "Don't add them",
    "/cases/[^/]+/complain": "Send formal complaint",
    "/cases/[^/]+/respond": "Send this reply",
    "/cases/[^/]+/skip": "Skip this company",
    "/cases/[^/]+/outcome": "Save answer",
    "/cases/[^/]+/form-done": "I've filled in their form",
    "/cases/[^/]+/unsure": ("went", {"yes": "It went", "no": "It didn't go: send it again"}),
    "/forms/[^/]+/send": "Send the form",
    "/forms/[^/]+/sent": "I've sent the form myself",
    "/forms/[^/]+/robot": "Go to the robot check",  # opens the way out for the form
    "/forms/[^/]+/went": "It went",
    "/forms/[^/]+/not-gone": "It didn't go",  # so it can be sent again
    "/old-accounts/[^/]+/delete": "Delete my data",
    "/recovery/[^/]+/delete": "Delete this log",
    "/recovery/[^/]+/log/[^/]+/delete": "Delete this entry",
    "/protect/cifas/forget": "Stop tracking it",
    "/protect/breaches/key/forget": "Remove key",
}


def final_action(path: str, form: dict[str, list[str]]) -> str:
    """What the button says for something that can't be undone, or "" for anything else."""
    for pattern, label in FINAL.items():
        if re.fullmatch(pattern, path):
            if isinstance(label, str):
                return label
            field, choices = label
            return choices.get(first(form, field), next(iter(choices.values())))
    return ""


CSRF_FIELD = "csrf"
STAND_DOWN_TRIES = 20

TEMPLATES = Environment(
    loader=PackageLoader("stealth_app", "templates"),
    autoescape=select_autoescape(["html"], default=True),
    trim_blocks=True,
    lstrip_blocks=True,
)


def _static_version() -> str:
    """Changes whenever a static file does, so the window can keep its copies until then."""
    digest = hashlib.sha256()
    folder = resources.files("stealth_app") / "static"
    for entry in sorted(folder.iterdir(), key=lambda e: e.name):
        if entry.is_file():
            digest.update(entry.name.encode())
            digest.update(entry.read_bytes())
    return digest.hexdigest()[:12]


STATIC_VERSION = _static_version()
TEMPLATES.globals["static_v"] = STATIC_VERSION
# Read when a page is drawn: web forms are held back in this version (forms.flow.AVAILABLE).
TEMPLATES.globals["forms_mode"] = flow.mode
TEMPLATES.globals["forms_available"] = lambda: flow.AVAILABLE


def _mail_date(raw: str) -> str:
    """An email's Date header ("Mon, 21 Dec 2026 09:00:00 +0000") as the app writes dates."""
    try:
        sent = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return raw
    return f"{format_date(sent.date())}, {sent:%H:%M}"


TEMPLATES.filters["mail_date"] = _mail_date
TEMPLATES.filters["day"] = lambda d: format_date(d) if d else ""
TEMPLATES.filters["score_words"] = views.score_words
TEMPLATES.filters["when"] = lambda dt: views.local_time(dt)


ACTIVITY_SHOWN = 200  # the newest entries, on the Activity page


class CsrfError(StealthError):
    """A form arrived without the token of this launch and of the person on show: a page made for
    somebody else, a stale one, or another site's form."""

    def __init__(self) -> None:
        super().__init__(
            "This page was out of date, so nothing was changed.",
            hint="Go back, refresh the page and try again.",
        )


# Whose page the form being answered was on, and whose profile this request has opened. Both are
# told as `State.whose` does, and last as long as the request.
_FORM_OF: ContextVar[str | None] = ContextVar("form_of", default=None)
_OPENED: ContextVar[str | None] = ContextVar("opened", default=None)


@dataclass
class State:
    """Everything the pages share for the life of one server."""

    real: Workspace
    secret: str  # this launch's own; `token_for` makes each person's token from it
    jobs: Jobs
    demo: DemoWorkspace | None = None
    form_confirmation: tuple[str, str] | None = None
    phone: Any = None  # a running phone.PhoneView, if phone view is on
    # Whether this launch's look for updates is still running, and the version turned down since
    # launch. "Not now" lasts until Stealth next starts, so it isn't saved.
    updates_pending: Callable[[], bool] = lambda: False
    update_declined: str | None = None
    # The newest change to each tick on the approve page that Stealth has saved
    # (`/approve/hold`): whose, which open page and which company, and that page's own count.
    # One page's changes can arrive out of order or twice; an older one is dropped.
    ticks: dict[tuple[str, str, str], int] = field(default_factory=dict)

    @property
    def workspace(self) -> Workspace:
        return self.demo or self.real

    def whose(self, profile_id: str | None) -> str:
        """Whose page it is, in a word that says nothing about them: "" for nobody's."""
        return f"{profile_id}{' demo' if self.workspace.demo else ''}" if profile_id else ""

    def token_for(self, whose: str) -> str:
        """What every form on a page of theirs carries. It is no use on anyone else's: a button
        on a page left open while the window was switched to another person must do nothing."""
        return hmac.new(self.secret.encode(), whose.encode(), hashlib.sha256).hexdigest()

    @property
    def csrf(self) -> str:
        """The token of whoever is on show now."""
        return self.token_for(self.whose(_on_show(self)))


def offered_update(state: State) -> str | None:
    """The newer version to ask about in the window, unless it was turned down since launch."""
    found = updates.load()
    version = updates.newer_app(found) if found.enabled else None
    if state.workspace.demo or not app_update.supported() or version == state.update_declined:
        return None
    return version


# Pages the window always loads whole, never swaps in place (`data-full-load`, see app.js): the
# setup steps and Google's sign-in, which hold a recovery code, passwords and a run of steps that
# mustn't be kept or gone back to; and the style guide, which has a stylesheet of its own.
FULL_LOAD = ("/setup", "/settings/google", "/styleguide")


def _on_show(state: State) -> str | None:
    """Whose pages the window shows now; None if nobody's, or it can't be told."""
    try:
        return state.workspace.store.active_id()
    except Exception:  # no profile yet, or the list can't be read
        return None


def sidebar_numbers(state: State, profile: Profile) -> dict[str, int]:
    """How many things need the person, for the sidebar."""
    snap = snapshot.of(profile)
    return {
        "/needs": tasks.count(tasks.for_profile(snap, brokers=state.workspace.brokers())),
        "/protect": len(alerts.open_alerts(snap)),
    }


def numbers_now(state: State, profile: Profile | None = None) -> dict[str, int]:
    """The same, for a page that isn't about one person: of the person on show, whose `profile`
    may be open already. Never the numbers of an earlier page: a check may have run since. None
    at all if they can't be worked out, which mustn't cost the person the page."""
    try:
        if profile is not None:
            return sidebar_numbers(state, profile)
        with opened(state) as found:
            return sidebar_numbers(state, found) if found is not None else {}
    except Exception as exc:
        log.info("no numbers for the sidebar: %s", type(exc).__name__)
        return {}


def render(
    request: Request,
    name: str,
    status_code: int = 200,
    profile: Profile | None = None,
    **context: Any,
) -> HTMLResponse:
    """Render a page. Given the open profile (or `nav_counts`), the sidebar shows how many things
    need the person."""
    state: State = request.app.state.dashboard
    if profile is not None:
        profile = snapshot.of(profile)  # the page's own, so nothing it read is read again
        context["nav_counts"] = sidebar_numbers(state, profile)
    jurisdiction = views.jurisdiction_for(profile)
    if profile is not None:
        whose = state.whose(profile.id)
    else:  # what this request has read is theirs, whoever is on show by now
        whose = _OPENED.get() or state.whose(_on_show(state))
    page = TEMPLATES.get_template(name).render(
        # Whose page it is: an id that says nothing about them. What the page's script keeps of
        # theirs is only ever put back on a page of theirs.
        whose=whose,
        csrf=state.token_for(whose),
        demo=state.workspace.demo,
        # Only then does the page's script ask for the "Install now?" sheet.
        ask_for_update=state.updates_pending() or offered_update(state) is not None,
        version=__version__,
        theme=appearance.theme(),
        working=state.workspace.lock.status().doing,
        path=request.url.path,
        # An error, or the answer to a form, can't be asked for again as a page either.
        full_load=status_code != 200
        or request.method != "GET"
        or request.url.path.startswith(FULL_LOAD),
        jurisdiction=jurisdiction,
        **context,
    )
    # Half a letter, in something an email or a website said, mustn't cost the person the page.
    shown = views.regulator_wording(page, jurisdiction).encode("utf-8", "replace")
    return HTMLResponse(shown, status_code=status_code)


# The sidebar's pages, for before there's a profile: say why they're empty instead of bouncing
# back to the start, which looked like the click did nothing.
EMPTY_PAGES: dict[str, tuple[str, str, str]] = {
    "/brokers": (
        "Data brokers",
        "Every company on your list, what it does and how it has treated your requests.",
        "building-2",
    ),
    "/cases": (
        "Requests",
        "Every request Stealth has sent or will send, and where each one stands.",
        "send",
    ),
    "/scan": (
        "Exposure",
        "Your exposure score, and what people-search sites show about you.",
        "search",
    ),
    "/protect": (
        "Protect yourself",
        "A UK checklist of steps you can take yourself, with reminders.",
        "shield",
    ),
    "/old-accounts": (
        "Find my old accounts",
        "Companies you signed up with, found in your Gmail.",
        "search",
    ),
    "/recovery": (
        "Something's gone wrong",
        "Step-by-step help if you've been hacked, scammed or had your identity used.",
        "triangle-alert",
    ),
    "/needs": ("Needs you", "Replies to read and letters to approve.", "inbox"),
    "/approve": ("Waiting for your OK", "Letters Stealth has written for you to read.", "mail"),
    "/reports": ("Reports", "Monthly reports, your exposure score and evidence.", "file-text"),
    "/sent-automatically": (
        "Sent automatically",
        "Everything Autopilot sent without asking you.",
        "send",
    ),
}


def not_set_up(request: Request) -> HTMLResponse:
    title, about, glyph = EMPTY_PAGES[request.url.path]
    return render(request, "not_set_up.html", title=title, about=about, glyph=glyph)


STATIC_TYPES = {
    ".css": "text/css",
    ".js": "text/javascript",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}


def static_response(name: str) -> Response:
    """One file from the static folder. Names only, never paths; dot-files are refused."""
    entry = resources.files("stealth_app") / "static" / name
    suffix = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    if name.startswith(".") or suffix not in STATIC_TYPES or not entry.is_file():
        return PlainTextResponse("Not found.", status_code=404)
    return Response(entry.read_bytes(), media_type=STATIC_TYPES[suffix])


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


SWITCH = "/people/switch"


async def read_form(request: Request) -> dict[str, list[str]]:
    """Parse a posted form and check its CSRF token, which is the person's on show and nobody
    else's. Every state-changing route calls this, or asks for it with `Posted`."""
    state: State = request.app.state.dashboard
    form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
    sent = form.get(CSRF_FIELD, [""])[0]
    whose = state.whose(_on_show(state))
    # Switching says itself who to show, and changes nothing of anyone's: from any page of ours.
    pages = [whose, *_everyone(state)] if request.url.path == SWITCH else [whose]
    given = sent.encode("utf-8", "replace")
    if not any(secrets.compare_digest(given, state.token_for(each).encode()) for each in pages):
        raise CsrfError
    if request.url.path != SWITCH:
        _FORM_OF.set(whose)  # and it is answered for them, or not at all (`opened_afresh`)
    request.state.form = form  # so nothing typed is lost if it isn't this form's turn (busy.html)
    return form


def _everyone(state: State) -> list[str]:
    """Everyone whose page there may be, and nobody (before there is a profile)."""
    return ["", *(state.whose(each) for each in state.workspace.store.list_ids())]


def acting_for(state: State) -> str:
    """The id of the person the form being answered is about, or else of the one on show."""
    now = state.workspace.store.active_id()
    if _FORM_OF.get() not in (None, state.whose(now)):
        raise CsrfError
    return now


# The posted form, for a route that may take a while: a mail server, Google, a lot of files. Such a
# route is a plain `def`, so it gets a thread to itself. An `async def` that waited would stop
# every other page, and Autopilot's Off button with them.
Posted = Annotated[dict[str, list[str]], Depends(read_form)]


def first(form: dict[str, list[str]], name: str, default: str = "") -> str:
    return form.get(name, [default])[0]


PAGE_WAITS = 250  # milliseconds a page may wait for the database: it holds up every other page


@contextmanager
def opened(state: State) -> Iterator[Profile | None]:
    """The active profile of the current workspace, or None if there isn't one yet. For looking
    at: what it reads is read once and shared by the whole page (see `snapshot`)."""
    with opened_afresh(state) as profile:
        yield snapshot.Snapshot(profile, profile.person_at_opening) if profile else None


@contextmanager
def opened_afresh(
    state: State, *, page: bool = True, profile_id: str | None = None
) -> Iterator[Profile | None]:
    """The same, reading from the database every time: for work that takes a while or changes
    things, and must see what another program has changed meanwhile.

    For a `page`, writing gives up quickly if something else is writing to the database, and
    the page says so calmly (`server.error_page`). Work in the background waits longer, and says
    whose it is (`profile_id`): someone else may be on show by the time it starts."""
    store = state.workspace.store
    index = store.read_index()
    if not index["profiles"]:
        yield None
        return
    # Opening it tells the log scrubber about the person: anything about them that reaches a
    # log or a copied error report gets redacted.
    with store.open(profile_id, index=index) as profile:
        whose = state.whose(profile.id)
        if profile_id is None and _FORM_OF.get() not in (None, whose):
            raise CsrfError  # the window was switched while this form was on its way
        _OPENED.set(whose)
        if page:
            profile.conn.execute(f"PRAGMA busy_timeout = {PAGE_WAITS}")
        if profile.person_at_opening is None:
            profile.person()  # says that there are no details yet
        yield profile


@contextmanager
def changing(
    state: State, *, alone: bool = False, patience: float | None = STUCK_AFTER
) -> Iterator[Profile]:
    """A profile opened for a change that must not collide with a check, in its own turn.

    `BusyError` if something else has the turn. It never waits: most forms are served one at a time,
    so waiting here would stop them all. The page's script does the waiting."""
    with (
        state.workspace.lock.claim(patience=patience, alone=alone),
        the_profile(state) as profile,
    ):
        can_write(profile, alone=alone)
        yield profile


def can_write(profile: Profile, *, alone: bool = False) -> None:
    """`BusyError` if something else is writing to the database: found out before anything is
    changed, so a form that has to go again hasn't already half happened."""
    try:
        with one_step(profile.conn):
            pass
    except sqlcipher3.OperationalError as exc:
        if not is_locked(exc):
            raise
        raise BusyError(Doing(busy=True), alone=alone) from exc


@contextmanager
def saving(state: State) -> Iterator[Profile]:
    """A profile opened to save a setting, whatever else is going on.

    A setting is written in one go, and a check reads the settings again before each thing they
    decide, so there's nothing to collide with. If the database is being written to for longer
    than a moment, that is a `BusyError` like any other."""
    try:
        with the_profile(state) as profile:
            yield profile
    except sqlcipher3.OperationalError as exc:
        if not is_locked(exc):
            raise
        raise BusyError(Doing(busy=True)) from exc


@contextmanager
def the_profile(
    state: State, *, page: bool = True, profile_id: str | None = None
) -> Iterator[Profile]:
    """The profile for work that changes things or takes a while: read from the database every
    time, never a page's snapshot, so it sees what a check has changed meanwhile."""
    with opened_afresh(state, page=page, profile_id=profile_id) as profile:
        if profile is None:
            raise ProfileError("There's no profile yet.")
        yield profile


def set_autopilot(state: State, on: bool, **others: Any) -> str:
    """Save Autopilot on or off. Off works at once, always: whatever is being sent for them
    stops before its next email, whether or not the setting can be saved this instant, and it
    stays off if Stealth is closed the next moment. That goes for emails the person approved
    too: they stay approved, and go from the next check. Returns what there is to say about it,
    for `stopped_note`: something is stopping, an email had already left, emails the person
    approved are still to go, letters are back to waiting for their OK, or (switched on) letters
    that waited for their OK now go by themselves."""
    ws = state.workspace
    profile_id = acting_for(state)

    def save() -> None:
        with saving(state) as profile:
            profile.save_settings(autopilot=on, **others)

    if on:
        with ws.switched_off.switching_on(profile_id), saving(state) as profile:
            before = profile.settings()
            taken_on = bool(_taken_on(profile, replace(before, autopilot=True)))
            profile.save_settings(autopilot=on, **others)  # last: nothing after it can fail
        return "autopilot=on" if taken_on and not autopilot.is_on(before) else ""
    sending = ws.lock.sending_for(profile_id)
    ws.switched_off.press(profile_id)

    durable, was_on, last = _hold_off(state)
    if was_on:
        ws.switched_off.stop_work(profile_id)
        ws.lock.stopping(profile_id)

    def save_this_one() -> None:  # the person on show may have changed by the time it runs
        with ws.store.open(profile_id) as profile:
            if others:
                profile.save_settings(**others)
            if durable:
                profile.settle_autopilot_off()
            elif profile_id in ws.switched_off:
                profile.save_settings(autopilot=False)

    try:
        save()
    except BusyError:
        ws.switched_off.save_later(save_this_one, profile_id)
        if not durable:  # not off for good yet, so don't say that it is
            raise
    else:
        ws.switched_off.saved(profile_id)
    # Looked at once the work has been told to stop: every email is noted as going first, and
    # only then asks whether it still may (`engine._go`), so one that isn't noted by now doesn't go.
    with ws.store.open(profile_id) as profile:
        going = unsure.on_its_way(profile) if was_on else []
        if was_on:  # and any that the mail server has said yes to since: they had left too
            going += engine.written_to_since(profile, last)
    _stand_down(ws, profile_id)
    if going:
        to = dict.fromkeys(case.broker_id for case in going)
        return urlencode([("autopilot", "going"), *(("to", each) for each in to)])
    if not was_on or sending:
        return "autopilot=stopped" if was_on else ""
    with ws.store.open(profile_id) as profile:
        return "autopilot=off" if back_to_waiting(profile) or approved_and_waiting(profile) else ""


def stopped_note(profile: Profile, request: Request) -> str:
    """What to say after Autopilot was switched off, part-way through something or with letters
    lined up, or switched on with letters waiting for an OK."""
    said = request.query_params.get("autopilot", "")
    if said not in ("stopped", "going", "off", "on"):
        return ""  # the usual case: nothing to work out
    # The address may be an old one, opened again after Autopilot was switched the other way.
    if (said == "on") != autopilot.is_on(profile.settings()):
        return ""
    if said == "on":
        return now_going(profile)
    waiting = f"{back_to_waiting(profile)} {approved_and_waiting(profile)}".strip()
    if said == "off":
        return f"Autopilot is off. {waiting}" if waiting else ""
    if said == "stopped":
        return f"{STOPPED} {waiting}".strip()
    chosen = request.query_params.getlist("to")
    names = [c.broker_name for c in all_cases(profile.conn) if c.broker_id in chosen]
    if said != "going" or not names:
        return ""
    if len(names) == 1:
        going = f"Autopilot is off. One email to {names[0]} was already on its way."
    else:
        them = f"{_names(names[:-1])} and {names[-1]}"
        going = f"Autopilot is off. Emails to {them} were already on their way."
    return f"{going} {waiting}".strip()


def _taken_on(profile: Profile, settings: Any = None) -> list[Case]:
    """The letters waiting for the person's OK that Autopilot sends itself: as it is set now, or
    as `settings` would have it."""
    settings = settings or profile.settings()
    return [c for c in engine.drafts_waiting(profile) if autopilot.handles_draft(settings, c)]


def now_going(profile: Profile) -> str:
    """Autopilot has just been switched on with letters waiting for an OK: how many of them go by
    themselves now, from when, and how many still wait."""
    going = len(_taken_on(profile))
    if not going:
        return ""
    when = from_when(profile)
    them = (
        "1 letter that was waiting for your OK now goes by itself"
        if going == 1
        else f"{going} letters that were waiting for your OK now go by themselves"
    )
    said = f"Autopilot is on. {them}, {when}, within your daily limit."
    left = len(engine.drafts_waiting(profile)) - going
    if left:
        still = "1 letter still waits" if left == 1 else f"{left} letters still wait"
        said += f" {still} for your OK."
    return said


def from_when(profile: Profile) -> str:
    """When Autopilot's first letters start to go: the start date the person chose, if that is
    still to come, or the next check."""
    settings = profile.settings()
    start = autopilot.starts_on(settings)
    later = start is not None and start > views.today_for(profile)
    due = views.next_daily_check(settings)
    if due is None:  # Stealth doesn't check by itself
        on_or_after = f", on or after {format_date(start)}" if start and later else ""
        return f"the next time you press Check now{on_or_after}"
    if start and later:  # nothing brings that forward, Check now included
        return f"from {format_date(start)}"
    return f"from the next daily check, on {format_date(due)}, or sooner if you press Check now"


def back_to_waiting(profile: Profile) -> str:
    """Autopilot has been switched off: how many letters it would have sent wait for the
    person's OK instead. Those it had lined up count, whether or not they have been handed back
    yet (`_stand_down`); one the person had unticked was waiting for them anyway."""
    held = profile.settings().held_back
    lined_up, _requests = autopilot.lined_up(profile)
    drafts = [
        c for c in engine.drafts_waiting(profile) if c.tier == "core" and c.broker_id not in held
    ]
    n = len(drafts) + len(lined_up)
    if not n:
        return ""
    them = "1 letter is" if n == 1 else f"{n} letters are"
    return f"{them} back to waiting for your OK."


def approved_and_waiting(profile: Profile) -> str:
    """The emails the person has approved themselves, which switching Autopilot off only puts
    off: how many there are, and when they go."""
    letters, requests = autopilot.lined_up(profile)
    not_theirs = {c.id for c in letters} | {d.case_id for d in deliveries.under_way(profile.conn)}
    theirs = [
        c for c in all_cases(profile.conn) if c.status is Status.QUEUED and c.id not in not_theirs
    ]
    others = profile.conn.execute(
        "SELECT COUNT(*) FROM sender_request WHERE state = 'queued'"
    ).fetchone()[0] - len(requests)
    n = len(theirs) + len(emails.queued(profile)) + others
    if not n:
        return ""
    them = "email you approved yourself is" if n == 1 else "emails you approved yourself are"
    return f"{n} {them} still waiting, to go from the next check, within your daily limit."


def _hold_off(state: State) -> tuple[bool, bool, int]:
    """Autopilot is off on the disk from now on (False if the disk wouldn't take even that),
    whether it was on until then, and the last email on file before any of it."""
    with the_profile(state) as profile:
        last = engine.last_message(profile)
        was_on = autopilot.is_on(profile.settings())
        try:
            profile.hold_autopilot_off()
        except OSError:
            log.exception("couldn't note that Autopilot is off")
            return False, was_on, last
    return True, was_on, last


def _stand_down(ws: Workspace, profile_id: str) -> None:
    """What Autopilot had lined up waits for the person instead: now if nothing is part-way
    through, otherwise once that's done. A check that is stopping does it itself, and says so."""

    def hand_back(*, wait: int) -> bool:
        with ws.store.open(profile_id) as profile:
            profile.conn.execute(f"PRAGMA busy_timeout = {wait}")
            if not autopilot.is_on(profile.settings()):  # it may be on again by now
                autopilot.stand_down(profile)
        return True

    hold = None if ws.lock.sending_for(profile_id) else ws.lock.take()
    if hold is not None:
        with hold:
            try:
                hand_back(wait=PAGE_WAITS)
                return
            except sqlcipher3.OperationalError:
                pass  # something else is writing: a moment later will do

    def later() -> None:
        try:
            for _ in range(STAND_DOWN_TRIES):
                while ws.lock.sending_for(profile_id):
                    time.sleep(ws.switched_off.RETRY)
                with ws.store.open(profile_id) as profile:
                    if not any(autopilot.lined_up(profile)):
                        return  # the check did it: nothing is left to take a turn for
                with ws.lock:
                    try:
                        hand_back(wait=1000)
                        return
                    except sqlcipher3.OperationalError:
                        pass
                time.sleep(ws.switched_off.RETRY)
        except Exception:  # the next check does it before anything else
            log.exception("couldn't hand Autopilot's letters back")

    threading.Thread(target=later, name="stealth-stand-down", daemon=True).start()


def raise_due_alerts(state: State, profile: Profile) -> None:
    """Turn reminders that have come due into alerts. Skipped if it isn't a good moment: the
    page is shown without them, and the next one that opens tries again."""
    hold = state.workspace.lock.take()
    if hold is not None:
        with hold:
            try:
                alerts.raise_due(profile, views.today_for(profile))
            except sqlcipher3.OperationalError as exc:
                if not is_locked(exc):
                    raise


def start_job(
    state: State,
    title: str,
    work: Callable[[Profile, Job], None],
    next_url: str,
    *,
    alone: bool = False,
    first: Callable[[Profile], object] | None = None,
) -> Job:
    """Run `work` in the background, for the person it was asked for whoever is on show by then.
    `first` and `alone`: see `Jobs.start`."""
    profile_id = acting_for(state)

    def run(job: Job) -> None:
        with the_profile(state, page=False, profile_id=profile_id) as profile:
            work(profile, job)

    def before() -> None:
        if first is not None:
            with the_profile(state, profile_id=profile_id) as profile:
                can_write(profile, alone=alone)
                first(profile)

    return state.jobs.start(
        state.workspace, title, run, next_url=next_url, alone=alone, first=before
    )


def letters_watch(state: State, profile: Profile, job: Job) -> Guard:
    """For a job that sends emails: it gives way between them, and stops if Autopilot is
    switched off meanwhile, though the person asked for these."""
    assert job.hold is not None
    return Guard(watch_for(state.workspace, job.hold, profile), profile, on_autopilot=False)


@contextmanager
def saying_who_was_written_to(profile: Profile, job: Job) -> Iterator[None]:
    """If the work breaks off, its page still says which emails had gone by then."""
    last = engine.last_message(profile)
    already = {case.id for case in unsure.everywhere(profile)}
    try:
        yield
    except Exception:
        try:
            if gone := engine.written_to_since(profile, last):
                job.lines.append(
                    f"Before it stopped, emails went to: {_names([c.broker_name for c in gone])}."
                )
            if doubt := [c.broker_name for c in unsure.everywhere(profile) if c.id not in already]:
                job.lines.append(MAY_HAVE_GONE_TO.format(_names(doubt)))
        except sqlcipher3.Error:
            log.warning("couldn't look up which emails had gone")
        raise


def back_to(origin: str | None) -> str:
    """The to-do page someone came from ("needs", or "one-2" for the third of the one-by-one
    run), or "" if they came from elsewhere. In the run, the same place is the next thing once
    this one is done, and anything skipped earlier stays skipped."""
    found = re.fullmatch(r"needs|one(?:-(\d{1,4}))?", origin or "")
    if not found:
        return ""
    if origin == "needs":
        return "/needs"
    return f"/needs/one?at={found.group(1) or 0}"


def after(form: dict[str, list[str]], broker_id: str) -> str:
    """Where to go once it's done: back to the to-do list if that's where the person came from,
    and on to the next thing if they were doing them one by one."""
    return back_to(first(form, "from")) or f"/cases/{quote(broker_id)}"


def out_of_date(form: dict[str, list[str]], broker_id: str) -> str:
    """The company's page, saying that the page an answer came from no longer held, so nothing was
    done with it. It shows what waits now, and leads back to where the person came from."""
    came = first(form, "from")
    query = {"changed": "1", **({"from": came} if back_to(came) else {})}
    return f"/cases/{quote(broker_id)}?{urlencode(query)}"


def _complaint_draft(profile: Profile, case: Case, today: date) -> EmailMessage | None:
    """The complaint as it would go, to read before pressing send. Building it sends nothing."""
    account = profile.mail_account()
    if not (account and case.last_request_on):
        return None
    if engine.why_no_complaint(profile, case, today) is not None:
        return None
    grievance = engine.REFUSED if case.status is Status.REFUSED else engine.NO_REPLY
    try:
        return engine.complaint_message(
            profile.person(),
            account,
            engine.jurisdiction_of(profile),
            case,
            grievance=grievance,
            details=engine.details_for(profile, case),
        )
    except Exception as exc:  # the page is still wanted without it
        keep_to(exc, "a complaint couldn't be written")
        return None


def _answer_draft(profile: Profile, case: Case, asked: str) -> EmailMessage | None:
    """Stealth's answer to what they asked, to read before sending it."""
    try:
        return responses.response_message(profile, case, asked)
    except Exception as exc:
        keep_to(exc, "an answer couldn't be written")
        return None


def _names(items: list[str]) -> str:
    return ", ".join(items)


def install(app: FastAPI, real: Workspace | None = None) -> State:
    state = State(real=real or RealWorkspace(), secret=secrets.token_urlsafe(32), jobs=Jobs())
    app.state.dashboard = state

    # Pages ----------------------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def overview(request: Request) -> Response:
        with opened(state) as profile:
            if profile is None:
                return render(request, "welcome.html", title="Stealth")
            if profile.settings().setting_up:
                current = request.app.state.setup_drafts.get("current")
                if current is None or current.profile_id != profile.id:
                    return redirect("/setup/companies")
            raise_due_alerts(state, profile)
            rows = views.rows(profile)
            groups = views.grouped(rows)
            today = views.today_for(profile)
            points = insights.progress(profile, today)
            return render(
                request,
                "overview.html",
                totals=(totals := insights.totals(profile, today)),
                progress_head=insights.headline(totals),
                points=points,
                chart=insights.chart(points),
                activity=insights.recent(profile, 6),
                profile=profile,
                title="Stealth",
                person=profile.person(),
                groups=groups,
                summary=views.summary(groups),
                group_text=views.GROUPS,
                total=len(rows),
                running=state.jobs.running(),
                settings=profile.settings(),
                autopilot_suggest=_suggested_start(profile, groups),
                last_run=views.last_run(profile.settings()),
                note=stopped_note(profile, request),
                score=views.exposure(profile),
                alerts=alerts.open_alerts(profile),
            )

    @app.get("/cases", response_class=HTMLResponse)
    def case_list(
        request: Request, group: str = "", show: str = "", q: str = "", sort: str = "updated"
    ) -> Response:
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            show = show if show in views.FILTERS else ""
            group = group if not show and group in views.GROUPS else ""
            q = q.strip()[:80]
            sort = sort if sort in ("company", "status", "due") else "updated"
            return render(
                request,
                "cases.html",
                profile=profile,
                title="Requests",
                requests=views.requests(profile, show=show, group=group, q=q, sort=sort),
                counts=views.request_counts(profile),
                filters=views.FILTERS,
                show=show,
                group=group,
                q=q,
                sort=sort,
                group_text=views.GROUPS,
            )

    @app.get("/brokers", response_class=HTMLResponse)
    def broker_list(request: Request, risk: str = "", q: str = "") -> Response:
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            risk = risk if risk in ("higher", "medium", "lower") else ""
            q = q.strip()[:80]
            return render(
                request,
                "brokers.html",
                profile=profile,
                title="Data brokers",
                brokers=views.brokers(profile, risk=risk, q=q),
                total=len(views.rows(profile)),
                risk=risk,
                q=q,
            )

    @app.get("/cases/{broker_id}", response_class=HTMLResponse)
    def case_detail(request: Request, broker_id: str) -> Response:
        with opened(state) as profile:
            if profile is None:
                return redirect("/")
            case = _case(profile, broker_id)
            broker = state.workspace.brokers().get(case.broker_id)
            going = deliveries.find(profile.conn, case.id)
            stopped_partway = unsure.for_case(profile, case)
            asked = views.can_respond(profile, case)
            draft = _answer_draft(profile, case, asked) if asked else None
            today = views.today_for(profile)
            settings = profile.settings()
            origin = request.query_params.get("from")
            # The page reads the company's mail once, however many of its parts ask about it.
            mail = waiting.Mail(profile.conn, [case.id])
            arrived_unsure = waiting.unsure_bounce(profile.conn, case, mail)
            heard = case.id in waiting.later_replies(profile.conn)
            link = responses.link_to_confirm(profile, case, mail)
            shown = responses.message_to_read(profile, case, mail)
            confirmed = state.form_confirmation == (profile.id, broker_id)
            if confirmed:
                state.form_confirmation = None
            return render(
                request,
                "case.html",
                profile=profile,
                title=case.broker_name,
                came_from=origin if back_to(origin) else "",
                back=back_to(origin),
                complaint=_complaint_draft(profile, case, today),
                case=case,
                info=views.MAY_NOT_HAVE_ARRIVED
                if arrived_unsure
                else views.IN_DOUBT
                if views.in_doubt(stopped_partway)
                else views.status_info(case, today, settings),
                arrived_unsure=arrived_unsure,
                bounce_question=waiting.bounce_question(profile.id, arrived_unsure),
                question=responses.question(profile, case, mail),
                changed=bool(request.query_params.get("changed")),
                arrived=waiting.bounces(profile.conn, case, mail=mail).answered,
                explanation=(
                    views.MAY_NOT_HAVE_ARRIVED_TEXT
                    if arrived_unsure
                    else MAY_HAVE_GONE
                    if stopped_partway
                    else SENDING_NOW
                    if case.id in deliveries.handing_over(profile.id)
                    else WILL_ASK
                    if going
                    else views.explain(case, today, settings)
                ),
                sending=going is not None,
                unsure=stopped_partway,
                goes_again=stopped_partway and unsure.goes_again(profile, stopped_partway),
                story=views.story(profile, case),
                form_maybe=flow.may_have_gone(profile, case),
                form_goes=broker is not None
                and bool(broker.form_url)
                and not relevance.unlikely(profile, case, broker)
                and flow.goes_by_itself(profile, case),
                journey=views.JOURNEY,
                stage=views.stage(case),
                record=insights.record(profile, case),
                risk=insights.risk(broker.category if broker else None),
                kind=views.KINDS.get(broker.category) if broker else None,
                outcomes=views.outcomes_for(case, link=link is not None, heard=heard),
                link=link.message_id if link else "",
                # Its own words, when the reply shown is a newer one: the answer about a link
                # is about this email.
                link_email=views.readable(profile, case, link.message_id)
                if link and link.message_id != shown
                else None,
                reply=views.latest_reply(profile, case),
                suggestion=views.suggestion(
                    profile, case, set(broker.all_domains) if broker else set()
                ),
                asked=asked,
                draft=draft,
                can_skip=views.can_skip(case),
                can_complain=going is None
                and engine.why_no_complaint(profile, case, today) is None,
                late=views.overdue(case, today),
                can_ico=case.status in (Status.ICO_READY, Status.ESCALATED),
                form_url=case.custom_url
                if state.workspace.demo
                else (broker.form_url if broker else None),
                settings=settings,
                confirmed=confirmed and case.status is Status.SENT,
                offer=flow.can_offer_auto(settings),
                auto_ready=flow.AUTO_ALLOWED,
                dead_contact=views.dead_contact_link(profile, case),
            )

    @app.get("/cases/{broker_id}/messages/{message_id}", response_class=HTMLResponse)
    def message(request: Request, broker_id: str, message_id: int) -> Response:
        with opened(state) as profile:
            if profile is None:
                return redirect("/")
            case = _case(profile, broker_id)
            return render(
                request,
                "message.html",
                profile=profile,
                title=f"Email: {case.broker_name}",
                case=case,
                message=views.readable(profile, case, message_id),
            )

    @app.get("/cases/{broker_id}/evidence.zip")
    def evidence(broker_id: str) -> Response:
        with opened(state) as profile:
            if profile is None:
                return redirect("/")
            case = _case(profile, broker_id)
            return Response(
                views.evidence_pack(profile, case),
                media_type="application/zip",
                headers={"Content-Disposition": attachment(f"stealth-{case.broker_id}.zip")},
            )

    @app.get("/activity", response_class=HTMLResponse)
    def activity_log(request: Request) -> Response:
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            newest = insights.recent(profile, ACTIVITY_SHOWN + 1)
            return render(
                request,
                "activity.html",
                profile=profile,
                title="Activity",
                activity=newest[:ACTIVITY_SHOWN],
                shown=ACTIVITY_SHOWN if len(newest) > ACTIVITY_SHOWN else 0,
            )

    @app.get("/approve", response_class=HTMLResponse)
    def approve_page(request: Request, start: str = "") -> Response:
        origin = request.query_params.get("from")
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            settings = profile.settings()
            written = engine.drafts_waiting(profile)
            # On Autopilot, letters to core companies don't wait for an OK.
            drafts = [c for c in written if not autopilot.handles_draft(settings, c)]
            letters = list(zip(drafts, engine.draft_letters(profile, drafts), strict=True))
            return render(
                request,
                "approve.html",
                profile=profile,
                title="Waiting for your OK",
                letters=letters,
                held=set(settings.held_back),
                autopilot_sends=len(written) - len(drafts),
                autopilot_when=from_when(profile) if start else "",
                came_from=origin if back_to(origin) else "",
                back=back_to(origin),
                started=bool(start),
                gone=_gone_already(profile, request.query_params.getlist("gone")),
                account=profile.mail_account(),
                daily_limit=settings.daily_send_limit,
                settings=settings,
            )

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: str) -> Response:
        job = state.jobs.get(job_id)
        if job is None:
            return redirect("/")
        state.jobs.running()  # lets go of one that nothing has been heard from for too long
        title = {"running": job.title, "done": f"Finished: {job.title}"}.get(
            job.state,
            f"Taking too long: {job.title}" if job.late else f"Didn't finish: {job.title}",
        )
        if job.state == "running":
            now = numbers_now(state)
            return render(request, "job.html", title=title, job=job, nav_counts=now)
        with opened(state) as profile:  # finished: the sidebar's numbers may have changed
            return render(request, "job.html", title=title, job=job, profile=profile)

    @app.get("/needs", response_class=HTMLResponse)
    def needs(request: Request) -> Response:
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            found = tasks.for_profile(profile, brokers=state.workspace.brokers())
            must = [t for t in found if t.group != tasks.OPTIONAL]
            return render(
                request,
                "needs.html",
                profile=profile,
                title="Needs you",
                offer=flow.can_offer_auto(profile.settings()),
                auto_ready=flow.AUTO_ALLOWED,
                settings=profile.settings(),
                tasks=found,
                groups=tasks.grouped(found),
                group_text=tasks.GROUPS,
                waiting=len(must),
                minutes=views.duration(sum(t.minutes for t in must)),
            )

    @app.get("/needs/one", response_class=HTMLResponse)
    def needs_one(request: Request, at: int = 0) -> Response:
        """One thing at a time, quickest first. Optional things aren't in the run."""
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            must = [
                t
                for t in tasks.for_profile(profile, brokers=state.workspace.brokers())
                if t.group != tasks.OPTIONAL
            ]
            # One past the end: the last thing was just done, and what's left was skipped.
            ended = bool(must) and at == len(must)
            at = max(0, min(at, len(must) - 1))
            return render(
                request,
                "needs_one.html",
                profile=profile,
                title=f"Needs you: {must[at].company}" if must else "Needs you",
                task=must[at] if must and not ended else None,
                skipped=len(must) if ended else 0,
                position=at + 1,
                total=len(must),
                previous=at - 1 if at > 0 else None,
                next=at + 1 if at + 1 < len(must) else None,
            )

    @app.get("/reports", response_class=HTMLResponse)
    def reports(request: Request) -> Response:
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            rows = views.rows(profile)
            groups = views.grouped(rows)
            by_month = insights.by_month(profile)
            return render(
                request,
                "reports.html",
                title="Reports",
                groups=groups,
                group_text=views.GROUPS,
                summary=views.summary(groups),
                total=len(rows),
                ico=[r for r in rows if r.case.status in (Status.ICO_READY, Status.ESCALATED)],
                sent=[r for r in rows if r.case.last_request_on],
                score=views.exposure(profile),
                months=monthly.available(profile),
                figures={m.key: m for m in by_month},
                bars=insights.bars(by_month),
                totals=insights.totals(profile, views.today_for(profile)),
                profile=profile,
            )

    # Registered before the page, so "2026-10.pdf" isn't read as a month called that.
    @app.get("/reports/monthly/{key}.pdf")
    def monthly_pdf(key: str) -> Response:
        with opened(state) as profile:
            if profile is None:
                return redirect("/")
            report = monthly.build(profile, monthly.Month.parse(key))
        from stealth_app import monthly_pdf as pdf  # ReportLab loads only when asked for

        return Response(
            pdf.render(report),
            media_type="application/pdf",
            headers={"Content-Disposition": attachment(f"stealth-report-{report.month.key}.pdf")},
        )

    @app.get("/reports/monthly/{key}", response_class=HTMLResponse)
    def monthly_page(request: Request, key: str) -> Response:
        with opened(state) as profile:
            if profile is None:
                return redirect("/")
            report = monthly.build(profile, monthly.Month.parse(key))
            months = monthly.available(profile)
            newer = report.month.next()
            return render(
                request,
                "monthly.html",
                title=f"{report.month.label} report",
                report=report,
                outcomes=insights.outcomes(profile, report.month),
                older=report.month.previous() if report.month.previous() in months else None,
                newer=newer if newer in months else None,
                profile=profile,
            )

    def update_context() -> dict[str, Any]:
        phone = state.phone if state.phone is not None and state.phone.active() else None
        return {
            "updates": updates.load(),
            "new_app": updates.newer_app(updates.load()),
            "can_install": app_update.supported(),
            "list_version": updates.list_version(),
            "phone": phone,
        }

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request) -> Response:
        with opened(state) as profile:
            if profile is None:
                return render(request, "settings.html", title="Settings", **update_context())
            return render(
                request,
                "settings.html",
                profile=profile,
                title="Settings",
                saved=request.query_params.get("saved", ""),
                saved_more=stopped_note(profile, request)
                or SAVED_MORE.get(request.query_params.get("then", ""), ""),
                person=profile.person(),
                account=profile.mail_account(),
                settings=profile.settings(),
                offer=flow.can_offer_auto(profile.settings()),
                auto_ready=flow.AUTO_ALLOWED,
                last_run=views.last_run(profile.settings()),
                autostart_available=autostart.available(),
                autostart_on=autostart.is_enabled(),
                hours=range(6, 23),
                google_available=google_oauth.client() is not None,
                **update_context(),
            )

    @app.post("/settings/theme")
    async def choose_theme(request: Request) -> Response:
        form = await read_form(request)
        appearance.set_theme(first(form, "theme"))
        # The page's script changes the colours itself and wants no page back.
        if request.headers.get("x-requested-with") == "stealth":
            return Response(status_code=204)
        back = first(form, "back")
        return redirect(back if back.startswith("/") and not back.startswith("//") else "/settings")

    @app.post("/settings/updates")
    async def update_setting(request: Request) -> Response:
        form = await read_form(request)
        updates.set_enabled(first(form, "check_updates") == "yes")
        return redirect("/settings?saved=updates#updates-h")

    @app.post("/updates/check")
    def check_now(form: Posted) -> Response:
        result = updates.check()
        if result.list_updated:
            state.real.forget_brokers()
        return redirect("/settings#updates-h")

    @app.get("/updates/offer")
    def update_offer(request: Request) -> Response:
        """The "Install now?" sheet, for the window to show. 202 means ask again shortly."""
        pending = state.updates_pending()  # before reading the result, or it could be missed
        version = offered_update(state)
        if version is None:
            return Response(status_code=202 if pending else 204)
        return render(
            request, "update_offer.html", new_app=version, page=app_update.release_page(version)
        )

    @app.post("/updates/later")
    async def update_later(request: Request) -> Response:
        await read_form(request)
        state.update_declined = updates.newer_app(updates.load())
        return Response(status_code=204)

    @app.post("/updates/install")
    async def update_install(request: Request) -> Response:
        """The person said yes: download the new version, check it and open its installer."""
        form = await read_form(request)
        version = updates.newer_app(updates.load())
        if not app_update.supported() or version is None or first(form, "version") != version:
            raise StealthError(
                "There's no update to install.", hint="Choose Check now in Settings to look again."
            )

        def work(job: Job) -> None:
            def progress(done: int, total: int | None) -> None:
                size = (
                    f"{done // 1_000_000} of {total // 1_000_000}" if total else done // 1_000_000
                )
                job.lines[-1] = f"Downloading from GitHub: {size} MB"

            app_update.install(version, job.lines.append, progress)

        # The job holds the real profiles' lock until the installer closes, so Stealth can't be
        # in the middle of a check or a send when the installer asks it to quit.
        # However long that takes: the installer may be waiting for the person.
        job = state.jobs.start(
            state.real,
            f"Updating to Stealth {version}",
            work,
            next_url="/settings#updates-h",
            patience=None,
            alone=True,
        )
        return redirect(f"/jobs/{job.id}")

    @app.post("/settings/automation")
    async def automation(request: Request) -> Response:
        form = await read_form(request)
        if state.workspace.demo:
            raise StealthError(
                "The demo doesn't run by itself.", hint="Leave the demo to change this."
            )
        hour = first(form, "hour", "9")
        if not hour.isdigit() or not 0 <= int(hour) <= 23:
            raise ProfileError("Choose a time from the list.")
        with saving(state) as profile:
            profile.save_settings(
                auto_run=first(form, "auto_run") == "yes", auto_run_hour=int(hour)
            )
        autostart.set_enabled(first(form, "autostart") == "yes")
        return _saved("auto", "next")

    @app.post("/settings/autopilot")
    async def autopilot_setting(request: Request) -> Response:
        form = await read_form(request)
        on = first(form, "autopilot") == "yes"
        try:
            dated = {"autopilot_from": _start_date(first(form, "autopilot_from"))}
        except ProfileError:
            if on:
                raise
            dated = {}  # nothing on the page may get in the way of switching it off
        if stopping := set_autopilot(state, on, autopilot_explained=True, **dated):
            return redirect(f"/settings?saved=autopilot&{stopping}#autopilot-h")
        return _saved("autopilot", "next" if on else "")

    @app.post("/autopilot/choose")
    async def autopilot_choose(request: Request) -> Response:
        """The one-time explanation's answer: on or off, and don't explain again."""
        form = await read_form(request)
        turn_on = first(form, "autopilot") == "yes"
        dated = {}
        if turn_on and "autopilot_from" in form:
            dated = {"autopilot_from": _start_date(first(form, "autopilot_from"))}
        stopping = set_autopilot(state, turn_on, autopilot_explained=True, **dated)
        return redirect(f"/?{stopping}" if stopping else "/")

    @app.get("/sent-automatically", response_class=HTMLResponse)
    def sent_automatically(request: Request) -> Response:
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            return render(
                request,
                "sent_automatically.html",
                profile=profile,
                title="Sent automatically",
                done=autopilot.sent_automatically(profile),
                settings=profile.settings(),
            )

    @app.post("/settings/complaints")
    async def complaint_setting(request: Request) -> Response:
        form = await read_form(request)
        with saving(state) as profile:
            profile.save_settings(auto_complaints=first(form, "auto_complaints") == "yes")
        return _saved("complaints", "now")

    @app.post("/settings/backup")
    def backup_setting(form: Posted) -> Response:
        if state.workspace.demo:
            raise StealthError("The demo has nothing to back up.", hint="Leave the demo first.")
        with saving(state) as profile:
            profile.save_settings(backup_drive=first(form, "backup_drive") == "yes")
        if first(form, "now") == "yes":
            with changing(state, patience=BACKUP_PATIENCE) as profile:
                backup.back_up(profile, open_drive(profile))
        return redirect("/settings?saved=backup#backup-h")

    def _saved(key: str, then: str) -> Response:
        """Back to a settings form that says "Saved", and if a check is running, when it counts."""
        during = state.workspace.lock.status(alone=True).busy
        more = f"&then={then}" if then and during else ""
        return redirect(f"/settings?saved={key}{more}#{key}-h")

    @app.get("/status")
    async def status(want: str = "", alone: str = "") -> Response:
        """What Stealth is doing, for the note on every page and for a form waiting its turn.

        `want`: that form is ready, so whatever is running gives way at its next safe point.
        `alone`: the form can't go in a gap. Answered from memory, never from a profile."""
        turn: Turn = state.workspace.lock
        if want and not alone:
            turn.want()
        now = turn.status(alone=bool(alone))
        return JSONResponse(
            {"busy": now.busy, "doing": now.doing, "left": now.left, "say": now.sentence}
        )

    @app.get("/help", response_class=HTMLResponse)
    def help_page(request: Request) -> Response:
        with opened(state) as profile:
            return render(request, "help.html", profile=profile, title="Help")

    # Actions --------------------------------------------------------------------------------

    @app.post("/cycle")
    async def run_cycle(request: Request) -> Response:
        await read_form(request)

        def work(profile: Profile, job: Job) -> None:
            assert job.hold is not None
            if profile.settings().setting_up:
                job.lines.append("Finish setting up before checking your mailbox.")
                return
            transport, mailbox = state.workspace.mail(profile)
            job.lines.append("Checking your mailbox for replies...")
            with saying_who_was_written_to(profile, job):
                report = cycle.run_cycle(
                    profile,
                    state.workspace.brokers(),
                    transport,
                    mailbox,
                    sleep=state.workspace.sleep,
                    hold_for_approval=True,
                    make_window=state.workspace.form_window,
                    mail_for=state.workspace.mail_for,
                    lookups=addresses.Lookups(
                        fetch=state.workspace.fetch, blocklist=state.workspace.blocklist()
                    ),
                    watch=watch_for(state.workspace, job.hold, profile),
                )
            job.lines += _cycle_summary(report)
            waiting = len(engine.drafts_waiting(profile))
            if waiting:
                job.lines.append(
                    views.plural(waiting, "letter is", "letters are")
                    + " waiting for your OK before being sent."
                )
            if report.stopped:
                job.lines.append(f"{report.stopped} {approved_and_waiting(profile)}".strip())
            elif len(job.lines) == 1:
                job.lines.append("Nothing needed doing today.")

        return redirect(f"/jobs/{start_job(state, 'Checking now', work, '/', alone=True).id}")

    @app.post("/approve/hold")
    async def hold_back(request: Request) -> Response:
        """A tick taken off a letter, or put back, the moment it is: the page's script tells
        us, so the letter is still unticked however the person comes back to the page."""
        form = await read_form(request)
        broker_id, number = first(form, "broker"), first(form, "n")
        which = (acting_for(state), first(form, "page")[:64], broker_id)
        count = int(number) if number.isdigit() and len(number) < 10 else 0
        if count and count <= state.ticks.get(which, 0):
            return Response(status_code=204)  # saved already, or from before one that was
        with saving(state) as profile:
            engine.hold_back(profile, broker_id, first(form, "held") == "yes")
        if count:
            state.ticks[which] = max(count, state.ticks.pop(which, 0))  # and the newest is last
            while len(state.ticks) > 5000:
                state.ticks.pop(next(iter(state.ticks)))  # the oldest: a page long closed
        return Response(status_code=204)

    @app.post("/approve")
    async def approve(request: Request) -> Response:
        form = await read_form(request)
        chosen = form.get("broker", [])
        action = first(form, "action", "approve")
        back = back_to(first(form, "from"))
        if not chosen:
            raise ProfileError("No letters were ticked.", hint="Tick the letters you want first.")
        came = first(form, "from") if back else ""
        if action == "skip":
            # Whatever can still be stopped is stopped. A letter that went while this page was
            # open (the daily check sends them too) must not keep the others from being skipped.
            too_late = []
            with changing(state) as profile:
                for case in (_case(profile, broker_id) for broker_id in chosen):
                    going = deliveries.find(profile.conn, case.id) is not None
                    if views.can_skip(case) and not going:
                        engine.skip(profile, case.broker_id)
                    elif case.status is not Status.SKIPPED:
                        too_late.append(case.broker_id)
            return redirect(_too_late(too_late, came) if too_late else back or "/approve")

        def let_go(profile: Profile) -> None:
            """The person's OK for every one that still waits for it. Not for a letter Stealth
            has as unticked (`/approve/hold`), whatever this page showed: a tick is saved as it
            is put back, so one that is still held was unticked somewhere else since, or
            couldn't be saved. It stays as it is, and they are told."""
            cases = [_case(profile, broker_id) for broker_id in chosen]
            held = profile.settings().held_back
            waiting = [
                c.broker_id for c in cases if c.status is Status.DRAFT and c.broker_id not in held
            ]
            queued = [
                c.broker_id
                for c in cases
                if c.status is Status.QUEUED and deliveries.find(profile.conn, c.id) is None
            ]
            too_late.extend(c for c in chosen if c not in {*waiting, *queued})
            if not waiting and not queued:
                raise _AllGoneError("Those letters have been dealt with since.")
            engine.approve(profile, waiting)

        too_late = []

        def work(profile: Profile, job: Job) -> None:
            left = len(chosen) - len(too_late)
            job.lines.append(f"Sending {views.plural(left, 'approved letter')}...")
            job.lines += _gone_already(profile, too_late)
            transport, _mailbox = state.workspace.mail(profile)
            watch = letters_watch(state, profile, job)
            with saying_who_was_written_to(profile, job):
                report = engine.send_requests(
                    profile,
                    state.workspace.brokers(),
                    transport,
                    sleep=state.workspace.sleep,
                    hold_for_approval=True,
                    watch=watch,
                )
            job.lines += _send_summary(report)
            if watch.stopped:
                job.lines.append(f"{watch.stopped} {approved_and_waiting(profile)}".strip())

        try:
            job = start_job(
                state, "Sending your letters", work, back or "/", alone=True, first=let_go
            )
        except _AllGoneError:
            return redirect(_too_late(too_late, came))
        return redirect(f"/jobs/{job.id}")

    @app.post("/cases/{broker_id}/outcome")
    async def outcome(request: Request, broker_id: str) -> Response:
        form = await read_form(request)
        choice = first(form, "outcome")
        with changing(state) as profile:
            case = _case(profile, broker_id)
            if first(form, "about") != responses.question(profile, case):
                return redirect(out_of_date(form, broker_id))
            heard = case.id in waiting.later_replies(profile.conn)
            allowed = {value for value, _label in views.outcomes_for(case, heard=heard)}
            if views.only_by_device(profile, case):
                allowed.add("cant_find")
            if choice not in allowed:
                raise ProfileError("Choose one of the answers listed.")
            shown = None
            if choice == "link_confirmed":  # about the email the page named, and no other
                link = responses.link_to_confirm(profile, case)
                if link is None or first(form, "link") != str(link.message_id):
                    return redirect(out_of_date(form, broker_id))
                shown = link.message_id
            engine.confirm(profile, case.broker_id, choice, message=shown)
        return redirect(after(form, broker_id))

    @app.post("/cases/{broker_id}/bounce")
    async def bounce(request: Request, broker_id: str) -> Response:
        form = await read_form(request)
        answer = first(form, "bounced")
        with changing(state) as profile:
            if answer not in ("yes", "no"):
                raise ProfileError("Choose one of the answers listed.")
            case = _case(profile, broker_id)
            asked = waiting.unsure_bounce(profile.conn, case)
            again = asked is None and answered_already(profile, case, answer == "yes")
            about = waiting.bounce_question(profile.id, asked)
            if not again and (asked is None or first(form, "about") != about):
                return redirect(out_of_date(form, broker_id))
            answer_bounce(profile, case.broker_id, bounced=answer == "yes")
        return redirect(after(form, broker_id))

    @app.post("/needs/looked")
    async def looked_at(request: Request) -> Response:
        """The person has looked, in their own mailbox, at emails that Stealth couldn't read."""
        form = await read_form(request)
        with changing(state) as profile:
            stuck.looked(profile, [int(n) for n in first(form, "emails").split() if n.isdecimal()])
        return redirect(back_to(first(form, "from")) or "/needs")

    @app.post("/cases/{broker_id}/read")
    async def read_later(request: Request, broker_id: str) -> Response:
        """Open an email that came after a company was settled, and stop saying that it's there."""
        shown = first(await read_form(request), "message")
        with changing(state) as profile:
            case = _case(profile, broker_id)
            later = waiting.later_replies(profile.conn).get(case.id)
            if later is None or str(later.message_id) != shown:
                return redirect(f"/cases/{quote(case.broker_id)}")  # opened before, or a newer one
            events.append(profile.conn, waiting.REPLY_READ, case_id=case.id, actor="you")
        return redirect(f"/cases/{quote(case.broker_id)}/messages/{later.message_id}")

    @app.post("/cases/{broker_id}/form-done")
    async def form_done(request: Request, broker_id: str) -> Response:
        form = await read_form(request)
        with changing(state) as profile:
            engine.form_done(profile, _case(profile, broker_id).broker_id)
            ws = state.workspace
            if (
                ws.review
                and ws.review.profile_id == profile.id
                and ws.review.item.case.broker_id == broker_id
            ):
                forget_form(ws, profile)
        return redirect(after(form, broker_id))

    @app.post("/cases/{broker_id}/skip")
    async def skip(request: Request, broker_id: str) -> Response:
        form = await read_form(request)
        with changing(state) as profile:
            engine.skip(profile, _case(profile, broker_id).broker_id)
        return redirect(after(form, broker_id))

    @app.post("/cases/{broker_id}/complain")
    async def complain(request: Request, broker_id: str) -> Response:
        form = await read_form(request)
        target = after(form, broker_id)

        def same_as_shown(profile: Profile, case: Case) -> bool:
            """Pressed twice, the second is told that the complaint has gone."""
            now = responses.question(profile, case)
            return case.complained or first(form, "about") == now

        with the_profile(state, page=False) as profile:
            case = _case(profile, broker_id)
            if not same_as_shown(profile, case):
                return redirect(out_of_date(form, broker_id))
            if refusal := engine.why_no_complaint(profile, case, views.today_for(profile)):
                raise refusal  # and the job looks again, when its turn comes

        def work(profile: Profile, job: Job) -> None:
            case = _case(profile, broker_id)
            if not same_as_shown(profile, case):
                raise ProfileError(
                    f"{case.broker_name} has written since you opened that page. Nothing was sent.",
                    hint="Open the company's page to see where it stands now.",
                )
            transport, _mailbox = state.workspace.mail(profile)
            refused = case.status is Status.REFUSED
            grievance = engine.REFUSED if refused else engine.NO_REPLY
            watch = letters_watch(state, profile, job)
            engine.send_complaint(
                profile, case, transport, grievance=grievance, may_go=watch.carry_on
            )
            job.lines.append(f"Formal complaint sent to {case.broker_name}.")

        return redirect(f"/jobs/{start_job(state, 'Sending a complaint', work, target).id}")

    @app.post("/cases/{broker_id}/respond")
    async def respond(request: Request, broker_id: str) -> Response:
        form = await read_form(request)

        def still_asked(profile: Profile) -> None:
            case = _case(profile, broker_id)
            if first(form, "about") != responses.question(profile, case):
                raise _OutOfDateError("Something newer has come from them.")
            if views.can_respond(profile, case) is None:
                raise ProfileError("There's nothing for Stealth to answer here.")

        try:
            return send_answer(broker_id, after(form, broker_id), still_asked)
        except _OutOfDateError:
            return redirect(out_of_date(form, broker_id))

    def send_answer(
        broker_id: str, target: str, check: Callable[[Profile], None] | None = None
    ) -> Response:
        def work(profile: Profile, job: Job) -> None:
            case = _case(profile, broker_id)
            transport, _mailbox = state.workspace.mail(profile)
            watch = letters_watch(state, profile, job)
            case = responses.send_response(profile, case, transport, may_go=watch.carry_on)
            job.lines.append(f"Your answer was sent to {case.broker_name}.")
            if case.reply_by:
                job.lines.append(f"They now have until {format_date(case.reply_by)} to act.")

        job = start_job(state, "Sending your answer", work, target, first=check)
        return redirect(f"/jobs/{job.id}")

    @app.post("/cases/{broker_id}/unsure")
    async def say_what_happened(request: Request, broker_id: str) -> Response:
        """An email that may have gone: the person says that it did, or has it sent again. The
        answer is only ever about the email the page asked about: if that has been settled since
        (the mail server has answered, say), it changes nothing, and they see the page as it is."""
        form = await read_form(request)
        with changing(state) as profile:
            case = _case(profile, broker_id)
            email = unsure.asked_about(profile, case, first(form, "email"))
            if email is not None:
                if first(form, "went") == "yes":
                    unsure.it_went(profile, email)
                    return redirect(after(form, broker_id))
                again = unsure.send_again(profile, email) and email.kind in unsure.ANSWERS
                answer = views.can_respond(profile, _case(profile, broker_id)) if again else None
        if email is None:
            return redirect(out_of_date(form, broker_id))
        if answer:
            return send_answer(broker_id, after(form, broker_id))
        return redirect(f"/cases/{quote(broker_id)}")

    @app.post("/cases/{broker_id}/ico")
    async def ico(request: Request, broker_id: str) -> Response:
        await read_form(request)
        with changing(state) as profile:
            case = _case(profile, broker_id)
            path = engine.draft_ico_complaint(profile, case.broker_id)
            text = path.read_text("utf-8")
        return Response(
            text,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": attachment(f"ico-complaint-{case.broker_id}.txt")},
        )

    def _wait_for_jobs() -> None:
        """The demo swaps what every page works on, so a job has to finish first."""
        if job := state.jobs.running():
            now = state.workspace.lock.status(alone=True)
            raise BusyError(now if now.doing else Doing(True, job.title), alone=True)

    demo_changes = threading.Lock()

    @app.post("/demo/start")
    def demo_start(form: Posted) -> Response:
        with demo_changes:  # a second press waits for the first, and finds the demo there
            if state.demo is None:
                _wait_for_jobs()
                forget_form(state.real)
                state.demo = DemoWorkspace()
        return redirect("/")

    @app.post("/demo/stop")
    def demo_stop(form: Posted) -> Response:
        with demo_changes:
            _wait_for_jobs()
            demo, state.demo = state.demo, None
        if demo is not None:
            demo.close()
        return redirect("/")

    return state


# After "Saved", when a check was running: which check the change counts from.
SAVED_MORE = {
    "next": "It applies from the next check.",
    "now": "It applies from now on.",
}
STOPPED = "Autopilot is off. Stealth stopped before sending anything else."


MAY_HAVE_GONE = (
    "Sending stopped partway, so Stealth can't tell whether its last email to them went. Say "
    "what happened below."
)
SENDING_NOW = "Stealth is sending them an email now."
WILL_ASK = (
    "Stealth was sending them an email moments ago, and doesn't know yet whether it went. If it "
    "can't tell, it will ask you here in a minute or two."
)
MAY_HAVE_GONE_TO = "Stealth can't tell whether its email went to: {}. It will ask you about it."


class _OutOfDateError(StealthError):
    """The email a page asked about is no longer the one waiting."""


class _AllGoneError(StealthError):
    """Every letter that was ticked has gone, or been skipped, since the page was opened."""


def _too_late(broker_ids: list[str], came_from: str) -> str:
    """Back to the letters, saying which had been dealt with before the button was pressed."""
    query = [("gone", broker_id) for broker_id in broker_ids]
    return "/approve?" + urlencode([*query, *([("from", came_from)] if came_from else [])])


def _gone_already(profile: Profile, broker_ids: list[str]) -> list[str]:
    """What had already happened to these letters, in a sentence or three."""
    skipped, going, gone, unticked = [], [], [], []
    held = profile.settings().held_back if broker_ids else []
    for case in all_cases(profile.conn):
        if case.broker_id not in broker_ids:
            continue
        if case.status is Status.DRAFT:
            if case.broker_id in held:
                unticked.append(case.broker_name)
            continue
        if case.status is Status.SKIPPED:
            skipped.append(case.broker_name)
        elif deliveries.find(profile.conn, case.id) is not None:
            going.append(case.broker_name)
        elif case.status is not Status.QUEUED:
            gone.append(case.broker_name)
    said = [
        (gone, "The letter to {} had already gone.", "The letters to {} had already gone."),
        (going, "The letter to {} is on its way.", "The letters to {} are on their way."),
        (skipped, "The letter to {} was skipped.", "The letters to {} were skipped."),
        (
            unticked,
            "The letter to {} wasn't sent, because it was unticked. To send it, tick it and "
            "press the button again.",
            "The letters to {} weren't sent, because they were unticked. To send them, tick "
            "them and press the button again.",
        ),
    ]
    return [
        (one if len(names) == 1 else many).format(_names(names))
        for names, one, many in said
        if names
    ]


def _case(profile: Profile, broker_id: str) -> Any:
    # Exact ids only: the command line's name matching would let a URL pick a different company.
    row = profile.conn.execute("SELECT broker_id FROM cases WHERE broker_id = ?", (broker_id,))
    if row.fetchone() is None:
        raise ProfileError("Stealth has no case for that company.")
    return find_case(profile.conn, broker_id)


def attachment(filename: str) -> str:
    return f'attachment; filename="{filename}"'


def _suggested_start(profile: Profile, groups: dict[str, list[views.Row]]) -> str:
    """For a profile with letters already waiting: the first of next month, so turning Autopilot
    on doesn't send them all at the next check. Empty for a new profile."""
    if profile.settings().autopilot_explained or not groups.get("approve"):
        return ""
    today = views.today_for(profile)
    following = date(today.year + (today.month == 12), today.month % 12 + 1, 1)
    return following.isoformat()


def _start_date(value: str | None) -> str | None:
    """A start date from the Settings form: an ISO date, or None for "straight away"."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ProfileError("That start date isn't a date Stealth understands.") from exc


def _cycle_summary(report: cycle.CycleReport) -> list[str]:
    lines = report.form_lines + report.warnings()
    for company, meaning in report.inbox.resolved:
        lines.append(f"{company} replied: {meaning[0].lower()}{meaning[1:]}. Stealth recorded it.")
    if report.inbox.verified:
        lines.append(f"Confirmation links opened for: {_names(report.inbox.verified)}.")
    if report.inbox.acknowledged:
        lines.append(
            f"{_names(report.inbox.acknowledged)} confirmed they got your letter. "
            "Their time limit keeps running."
        )
    if report.to_read:
        lines.append(f"Replies from: {_names(report.to_read)}. They're under Needs you.")
    if report.inbox.bounces:
        lines.append(f"Emails that didn't arrive: {_names(report.inbox.bounces)}.")
    if report.inbox.doubtful:
        lines.append(
            f"An email says your letter didn't arrive: {_names(report.inbox.doubtful)}. Say under "
            "Needs you whether that's right."
        )
    if report.inbox.repeated:
        lines.append(
            f"A confirmation link that had already been used came again from: "
            f"{_names(report.inbox.repeated)}. There's nothing to do."
        )
    if report.inbox.unreadable:
        lines.append(
            f"{views.plural(report.inbox.unreadable, 'email')} couldn't be read, and nothing says "
            "which company sent it. Look in your own mailbox."
        )
    if report.inbox.unfinished:
        lines.append(
            f"{views.plural(report.inbox.unfinished, 'email')} will be tried again next time."
        )
    if report.complaints:
        lines.append(f"Formal complaints sent to: {_names(report.complaints)}.")
    if report.complaints_held:
        lines.append(
            f"{views.plural(report.complaints_held, 'complaint')} held back by your daily limit."
        )
    if report.autopilot_sent:
        lines.append(f"Sent by Autopilot: {_names(report.autopilot_sent)}.")
    if report.followups:
        lines.append(f"Autopilot answered or chased: {_names(report.followups)}.")
    if report.followups_failed:
        lines.append(
            f"Autopilot couldn't send a follow-up to: {_names(report.followups_failed)}. "
            "It will try again at the next check."
        )
    if report.may_have_gone:
        lines.append(MAY_HAVE_GONE_TO.format(_names(report.may_have_gone)))
    if report.email_followups:
        lines.append(f"Written to about your other addresses: {_names(report.email_followups)}.")
    if report.email_followups_failed:
        lines.append(
            "Stealth couldn't write about your other addresses to: "
            f"{_names(report.email_followups_failed)}. It will try again at the next check."
        )
    if report.email_followups_waiting and not report.stopped:
        n = views.plural(report.email_followups_waiting, "email")
        lines.append(f"{n} about your other addresses still to go, within your daily limit.")
    if report.addresses.readdressed:
        lines.append(
            f"Their old address bounced, so Autopilot found a new one and wrote again: "
            f"{_names(report.addresses.readdressed)}."
        )
    if report.addresses.redirected:
        lines.append(
            f"A reply named the company that controls your data, so Autopilot wrote to: "
            f"{_names(report.addresses.redirected)}."
        )
    if report.addresses.held:
        lines.append(
            f"Autopilot couldn't safely find an address for: {_names(report.addresses.held)}. "
            "They're under Needs you, with the reason."
        )
    if report.extra_mailboxes_failed:
        lines.append(
            "Stealth couldn't open the mailbox of one of your other addresses, so nothing was "
            "sent from it. Reconnect it under Your details."
        )
    if report.complaints_waiting:
        lines.append(
            f"Deadline passed, complaint waiting for your OK: {_names(report.complaints_waiting)}."
        )
    if report.ico_ready:
        lines.append(f"Ready for the ICO: {_names(report.ico_ready)}.")
    if report.needs_you:
        lines.append(f"Needs you: {_names(report.needs_you)}.")
    if report.resends:
        lines.append(f"Due a repeat request: {_names(report.resends)}.")
    lines += _send_summary(report.send, said=set(report.autopilot_sent))
    return lines


def _send_summary(report: engine.SendReport, said: Collection[str] = ()) -> list[str]:
    """`said`: companies an earlier line has already named as written to."""
    lines = []
    sent = [name for name in report.sent if name not in said]
    if sent:
        lines.append(f"Letters sent to: {_names(sent)}.")
    if report.failed:
        lines.append(f"Couldn't send to: {_names(report.failed)}. Stealth will try again.")
    if report.held_back:
        lines.append(
            views.plural(report.held_back, "letter waits", "letters wait")
            + " for tomorrow, to stay within your daily limit."
        )
    if report.forms:
        lines.append(f"Web forms to fill in: {_names(report.forms)}.")
    return lines
