"""Prepare one request for review, or process a bounded daily batch.

What is on record about a form, in the case's history: `form_attempt` is written before the way
out is opened, so whatever happens next (a crash, a closed window, a page that says nothing
clear) the request counts as "may have gone" until the company confirms it, Stealth knows that
nothing left, or the person says which it was (`form_unsent`). While it may have gone, nothing
fills it in or sends it again. `form_ready` is a form filled in and waiting for the person, until
`form_closed`. While a form is `pending` either way, nothing else is sent to that company.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from stealth import autopilot
from stealth.cases import engine
from stealth.cases.state import Case, Status, all_cases, get_case
from stealth.core import clock
from stealth.core.errors import StealthError
from stealth.core.paths import ensure_private_dir
from stealth.core.watch import Stopped, Watch
from stealth.db import events
from stealth.forms import receipt
from stealth.forms.plan import Plan, allowed, plan
from stealth.forms.window import Blocked, FormWindow
from stealth.profiles.models import Settings
from stealth.profiles.store import Profile
from stealth.registry.forms import FormRecord, records
from stealth.registry.loader import Broker

# record validates actions against the shared display labels.

Brokers = dict[str, Broker]
log = logging.getLogger("stealth.forms")

MAYBE = "It may have gone: check for an email from them."


@dataclass
class Prepared:
    case: Case
    plan: Plan
    picture: bytes
    seen_url: str
    window: FormWindow
    before: str = field(repr=False)
    used: bool = False
    handed: bool = False  # the person has been let through to tick the robot check


@dataclass(frozen=True)
class Outcome:
    sent: bool
    reason: str
    maybe: bool = False  # it may have gone, and only the person can find out
    again: bool = False  # nothing has happened yet, and the window is still good


@dataclass
class Report:
    sent: list[str] = field(default_factory=list)
    ready: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)


# Filling in and sending a company's web form is held back in this version, for everyone,
# until the form window's second safety review has passed it. Nothing in the app can switch
# it on: whatever a profile's setting says, it counts as off, and a form to fill in goes to
# the person with the steps, as it did in 0.4.1.
AVAILABLE = False
HELD_BACK = (
    "Filling in web forms for you isn't in this version of Stealth. It is held back while "
    "it has a further safety check."
)


def mode(settings: Settings) -> str:
    """How web forms are handled: the person's setting, or "off" while this is held back."""
    if settings.forms == "auto" and not AUTO_ALLOWED:
        return "show" if AVAILABLE else "off"
    return settings.forms if AVAILABLE else "off"


def can_offer_auto(settings: Settings) -> bool:
    return AUTO_ALLOWED and mode(settings) == "show" and settings.forms_approved >= 3


# Opening a form on somebody else's site is held back as well, for its own safety review: only
# an exact address in `registry/forms.json` is ever used. Nothing in the app can switch it on.
OTHER_SITES_ALLOWED = False


def recorded(broker: Broker) -> FormRecord | None:
    """Where this company's form was last seen, if Stealth may go by that: with form filling on,
    when all of it is on the company's own site, and otherwise only with other sites on too."""
    record = records().get(broker.id) if AVAILABLE else None
    return record if record and (OTHER_SITES_ALLOWED or on_own_site(record, broker)) else None


def on_own_site(record: FormRecord, broker: Broker) -> bool:
    """By the same test as the broker list's own address."""
    return not record.moved_to and all(allowed(u, broker.all_domains) for u in record.pages)


def _eligible(settings: Settings, c: Case) -> bool:
    return (
        mode(settings) in ("auto", "show")
        and c.status is Status.AWAITING_FORM
        and c.broker_id not in settings.forms_off
    )


def waiting(
    profile: Profile, brokers: Brokers, skip: Callable[[Case], bool] | None = None
) -> list[Case]:
    """skip is the relevance hook for unlikely cases."""
    s = profile.settings()
    return [
        c
        for c in all_cases(profile.conn)
        if _eligible(s, c)
        and (c.custom_url or (c.broker_id in brokers and brokers[c.broker_id].form_url))
        and not (skip and skip(c))
    ]


def _save(profile: Profile, c: Case, kind: str, png: bytes) -> None:
    path = ensure_private_dir(profile.evidence / "forms") / f"{uuid4().hex}.png"
    path.write_bytes(png)
    profile.conn.execute(
        "INSERT INTO artifact (case_id, kind, path, sha256, created_at) VALUES (?, ?, ?, ?, ?)",
        (
            c.id,
            kind,
            str(path.relative_to(profile.folder)),
            hashlib.sha256(png).hexdigest(),
            clock.now().isoformat(),
        ),
    )


def _save_if_possible(profile: Profile, c: Case, kind: str, window: FormWindow) -> None:
    """The picture is evidence, not the request: failing to take it changes nothing else."""
    try:
        _save(profile, c, kind, window.picture())
    except Exception:
        log.warning("couldn't keep a picture of a web form", exc_info=True)


History = list[dict[str, Any]]  # a case's events, for a page that has read many cases' at once


def attempt(profile: Profile, case: Case, log: History | None = None) -> dict[str, Any] | None:
    """This round's form, if it was sent or may have been: the event that says so."""
    found = None
    for e in events.for_case(profile.conn, case.id) if log is None else log:
        if e["payload"].get("round") == case.round:
            if e["type"] == "form_attempt":
                found = e
            elif e["type"] == "form_unsent":
                found = None
    return found


def _of_round(profile: Profile, case: Case, log: History | None = None) -> History:
    """What has happened with this round's form, oldest first."""
    found = events.for_case(profile.conn, case.id) if log is None else log
    return [
        e
        for e in found
        if e["type"].startswith("form_") and e["payload"].get("round", case.round) == case.round
    ]


def pending(profile: Profile, case: Case, log: History | None = None) -> bool:
    """This round's form is filled in and waiting for the person, being sent, or may have gone.
    Nothing else may be sent to the company meanwhile."""
    ready = False
    for e in _of_round(profile, case, log):
        if e["type"] == "form_ready":
            ready = True
        elif e["type"] in ("form_closed", "form_unsent"):
            ready = False
    return ready or _tried(profile, case, log)


def trouble(profile: Profile, case: Case, log: History | None = None) -> str:
    """Why this round's form is one for the person, unless something has changed that since."""
    for e in reversed(_of_round(profile, case, log)):
        if e["type"] == "form_blocked":
            return str(e["payload"].get("reason", ""))
        if e["type"] in ("form_ready", "form_attempt", "form_filled", "form_unsent"):
            break
    return ""


def _tried(profile: Profile, case: Case, log: History | None = None) -> bool:
    return attempt(profile, case, log) is not None


def may_have_gone(profile: Profile, case: Case, log: History | None = None) -> bool:
    """A form that was being sent, with no word on whether it arrived. The person decides."""
    return case.status is Status.AWAITING_FORM and _tried(profile, case, log)


def _unsent(profile: Profile, case: Case, actor: str, reason: str) -> None:
    events.append(
        profile.conn, "form_unsent", case_id=case.id, actor=actor, round=case.round, reason=reason
    )
    profile.conn.commit()


def _day_it_left(profile: Profile, case: Case, left: datetime | None = None) -> date:
    """The day the form left, where the person lives: when Stealth saw it leave, or else when
    the way out was opened for it. Never the day somebody said so."""
    tried = attempt(profile, case)
    if left is None and tried is not None:
        seen = [
            e["payload"]["left"]
            for e in _of_round(profile, case)
            if e["id"] > tried["id"] and e["payload"].get("left")
        ]
        left = datetime.fromisoformat(seen[-1] if seen else tried["at"])
    return clock.to_local_date(left or clock.now(), engine.jurisdiction_of(profile).tz)


def it_went(profile: Profile, case: Case) -> Case:
    """The person found that a form which may have gone did go: its clock starts that day."""
    if not may_have_gone(profile, case):
        raise StealthError("Stealth isn't waiting to hear about this form.")
    return engine.form_done(profile, case.broker_id, _day_it_left(profile, case))


def it_did_not_go(profile: Profile, case: Case) -> None:
    if not may_have_gone(profile, case):
        raise StealthError("Stealth isn't waiting to hear about this form.")
    _unsent(profile, case, "you", "You said the form didn't go.")


def _blocked(profile: Profile, case: Case, reason: str, **extra: Any) -> None:
    events.append(
        profile.conn, "form_blocked", case_id=case.id, reason=reason, round=case.round, **extra
    )


def blocked_because(plan: Plan) -> str:
    reasons = list(plan.blockers)
    if plan.robot_check:
        reasons.append("Complete the robot check and send the form yourself.")
    return " ".join(reasons)


def note_blocked(profile: Profile, item: Prepared) -> None:
    """Remember that this round's form is one for the person, so that it isn't tried daily."""
    _blocked(
        profile, item.case, blocked_because(item.plan), robot=item.plan.robot_check, person=True
    )


def wait_for_person(profile: Profile, item: Prepared) -> None:
    """The form stays open for the person: to check and send, or to do themselves."""
    if not item.plan.blockers:
        events.append(profile.conn, "form_ready", case_id=item.case.id, round=item.case.round)
    if blocked_because(item.plan):
        note_blocked(profile, item)


def prepare(profile: Profile, case: Case, window: FormWindow, brokers: Brokers) -> Prepared:
    case = get_case(profile.conn, case.id)
    if not AVAILABLE:
        raise StealthError(HELD_BACK)
    if not _eligible(profile.settings(), case):
        raise StealthError("Form filling is off or this case is no longer waiting.")
    if _tried(profile, case):
        raise StealthError(f"This form was being sent before. {MAYBE}")
    broker = brokers.get(case.broker_id)
    # The company's own form, never the page about the person that a scan found: that is what
    # `custom_url` holds, except in the demo, whose made-up form is on this computer.
    record = recorded(broker) if broker else None
    url = record.url if record else broker.form_url if broker else None
    if window.demo_origin and case.custom_url:
        url = case.custom_url
    window.domains = set(broker.all_domains if broker else (case.broker_domain,))
    window.listed = ()
    if broker and record and not on_own_site(record, broker):
        window.listed = (record.url, *filter(None, [record.sends_to]))
    if not url or not window.accepts(url):
        raise StealthError("This is not an approved company form address.")
    window.open(url)
    seen = window.read()
    facts = (
        profile.person(),
        profile.mail_account(),
        engine.details_for(profile, case, brokers),
        engine.jurisdiction_of(profile),
    )
    # What a page says can be made slow to read, so this has the same time limit as the page.
    demo, listed = window.demo_origin, window.listed
    p = window.within(lambda: plan(seen, *facts, window.domains, demo_origin=demo, listed=listed))
    before = window.result()[1]
    address = urlsplit(seen.url)._replace(query="", fragment="").geturl()
    png = b""
    if not p.blockers:
        window.fill(p)
        try:
            png = window.picture()
        except Blocked as exc:
            p = Plan({}, None, [exc.message], p.robot_check, [])
            return Prepared(case, p, png, address, window, before)
        _save(profile, case, "form_filled", png)
        # The site only: a form's address can carry a token or an email address in its path.
        site = urlsplit(seen.url)._replace(path="/", query="", fragment="").geturl()
        events.append(
            profile.conn,
            "form_filled",
            case_id=case.id,
            round=case.round,
            fields=p.filled,
            url=site,
        )
    return Prepared(case, p, png, address, window, before)


# Sending without the person looking first stays locked until the form window has had a
# second independent safety review. Nothing in the app can switch this on.
AUTO_ALLOWED = False


def _stopped(
    profile: Profile, item: Prepared, window: FormWindow, actor: str, manual: bool
) -> bool:
    """Whether anything at all says this form isn't to be sent."""
    if not AVAILABLE:
        raise StealthError(HELD_BACK)
    now, s = get_case(profile.conn, item.case.id), profile.settings()
    by_itself = actor != "you"
    return (
        item.used
        or item.window is not window
        or bool(item.plan.blockers)
        or not _eligible(s, now)
        or now.round != item.case.round
        or (not manual and item.plan.robot_check)
        or (by_itself and not (AUTO_ALLOWED and mode(s) == "auto"))
    )


def _record_attempt(profile: Profile, item: Prepared, actor: str, *, robot: bool = False) -> None:
    events.append(
        profile.conn,
        "form_attempt",
        case_id=item.case.id,
        actor=actor,
        round=item.case.round,
        robot=robot,  # the person was let through to its robot check, to press send themselves
    )
    profile.conn.commit()  # on record before anything leaves, so it is never sent twice


def hand_over(profile: Profile, item: Prepared, window: FormWindow) -> None:
    """Let the person tick a form's robot check and press the company's button themselves."""
    if (
        _stopped(profile, item, window, "you", True)
        or not item.plan.robot_check
        or item.handed
        or _tried(profile, item.case)
    ):
        raise StealthError("Stealth cannot send this form.")
    _record_attempt(profile, item, "you", robot=True)
    item.handed = True
    try:
        window.hand_over(item.plan)
    except StealthError as exc:
        raise StealthError(_not_sent(profile, item, window, exc.message).reason) from None


def _not_sent(profile: Profile, item: Prepared, window: FormWindow, why: str) -> Outcome:
    """Say what is known after a form didn't go through: nothing left, or it may have."""
    item.used = True
    if window.nothing_sent:
        _unsent(profile, item.case, "stealth", why)
        reason = f"{why} Nothing was sent."
        _blocked(profile, item.case, reason, person=True)
        return Outcome(False, reason)
    reason = f"{why} {MAYBE}"
    _blocked(profile, item.case, reason, person=True, left=window.left_at)
    return Outcome(False, reason, maybe=True)


def let_go(profile: Profile, item: Prepared) -> None:
    """The person closed a form without finishing it. If they had been let through to its
    robot check and nothing left, it isn't one that may have gone."""
    if item.used:
        return
    if not item.handed:
        now = get_case(profile.conn, item.case.id)
        done = now.status is not Status.AWAITING_FORM or now.round != item.case.round
        if not done and pending(profile, now) and not _tried(profile, now):
            events.append(
                profile.conn,
                "form_closed",
                case_id=item.case.id,
                actor="you",
                round=item.case.round,
            )
        return
    item.used = True
    item.window.stop()
    if item.window.nothing_sent:
        _unsent(profile, item.case, "you", "You closed the form before it was sent.")
    elif item.window.left_at:
        why = f"You closed the form after it was sent. {MAYBE}"
        _blocked(profile, item.case, why, person=True, left=item.window.left_at)


def _finish(
    profile: Profile, item: Prepared, window: FormWindow, actor: str, manual: bool
) -> Outcome:
    if _stopped(profile, item, window, actor, manual) or (
        not item.handed and (manual or _tried(profile, item.case))
    ):
        return Outcome(False, "Stealth cannot send this form.")
    outcome = _outcome(profile, item, window, actor, manual)
    if not outcome.again:
        window.close()  # its answer is on record, and the page has nothing more to do
    return outcome


def _outcome(
    profile: Profile, item: Prepared, window: FormWindow, actor: str, manual: bool
) -> Outcome:
    c = item.case
    if not manual:
        item.used = True
        _record_attempt(profile, item, actor)
    try:
        text = (window.answer() if manual else window.send(item.plan))[1]
    except Exception as exc:
        why = exc.message if isinstance(exc, StealthError) else "Something went wrong."
        raise StealthError(_not_sent(profile, item, window, why).reason) from exc
    if manual and window.nothing_sent:
        return Outcome(
            False,
            "The form hasn't gone yet. Press the company's send button in the browser window.",
            again=True,
        )
    item.used = True
    if window.nothing_sent:
        return _not_sent(profile, item, window, "Their page didn't send the form.")
    _save_if_possible(profile, c, "form_sent", window)
    if window.robot_after:
        return _not_sent(profile, item, window, "A robot check appeared when the form was sent.")
    verdict = receipt.verdict(text, item.before)
    if verdict != receipt.RECEIVED or window.doubt:
        why = {
            receipt.ERROR: "The page reported an error.",
            receipt.MORE: "They want one more thing first, such as a link in an email or proof "
            "of who you are.",
        }.get(verdict, window.doubt or "The page did not confirm receipt.")
        return _not_sent(profile, item, window, why)
    law = engine.jurisdiction_of(profile)
    day = _day_it_left(profile, c, window.left_at)
    today = clock.local_date(law.tz)
    sent = engine.mark_sent(profile, c, law, actor=actor, on=None if day == today else day)
    if actor != "you":
        autopilot.record(profile, sent, what="form")
    elif not manual:
        profile.save_settings(forms_approved=profile.settings().forms_approved + 1)
    return Outcome(True, "The company confirmed receipt.")


def send(profile: Profile, prepared: Prepared, window: FormWindow, *, actor: str) -> Outcome:
    return _finish(profile, prepared, window, actor, False)


def sent_by_person(profile: Profile, prepared: Prepared, window: FormWindow) -> Outcome:
    """After `hand_over`: the person says they have pressed the company's button."""
    return _finish(profile, prepared, window, "you", True)


def _for_the_person(profile: Profile, case: Case, log: History | None = None) -> bool:
    """This round's form has already turned out to be one only the person can do."""
    return any(
        e["type"] == "form_blocked" and e["payload"].get("person")
        for e in _of_round(profile, case, log)
    )


def goes_by_itself(profile: Profile, case: Case, log: History | None = None) -> bool:
    """Whether Stealth will fill in and send this form without the person: at the next daily
    check, or once the start date they chose for Autopilot has come. Once it has been tried in
    this round, however that went, it is theirs."""
    s = profile.settings()
    return (
        mode(s) == "auto"
        and autopilot.is_on(s)
        and _eligible(s, case)
        and case.tier == "core"
        and not pending(profile, case, log)
        and not _for_the_person(profile, case, log)
    )


def _may_open(profile: Profile, case: Case) -> bool:
    """Whether the daily check may open this form, as things stand now: Autopilot's rules, and
    nothing already tried."""
    s, now = profile.settings(), get_case(profile.conn, case.id)
    today = clock.local_date(engine.jurisdiction_of(profile).tz)
    return (
        autopilot.sends_letters(s, today)  # on, and the start date the person chose has come
        and _eligible(s, now)
        and now.round == case.round
        and now.tier == "core"
        and not pending(profile, now)
        and not _for_the_person(profile, now)
    )


def _due(profile: Profile, brokers: Brokers, skip: Callable[[Case], bool] | None) -> list[Case]:
    return [c for c in waiting(profile, brokers, skip) if _may_open(profile, c)]


def run(
    profile: Profile,
    brokers: Brokers,
    make_window: Callable[[], FormWindow],
    *,
    limit: int,
    skip: Callable[[Case], bool] | None = None,
    watch: Watch | None = None,
) -> Report:
    report = Report()
    watch = watch or Watch()
    j = engine.jurisdiction_of(profile)
    most = engine.sent_today(profile, j) + limit
    for c in _due(profile, brokers, skip):
        if limit <= 0 or not watch.step():
            break
        # The person may have had a turn at that safe point: changed a setting, answered for
        # this company, or sent something that took one of the day's places.
        if engine.sent_today(profile, j) >= most:
            break
        if not _may_open(profile, c):
            continue
        limit -= 1
        window = None
        try:
            window = make_window()
            item = prepare(profile, c, window, brokers)
            if blocked_because(item.plan):
                note_blocked(profile, item)
                report.blocked.append(c.broker_id)
            elif mode(profile.settings()) == "auto":
                if not watch.carry_on():  # opening and filling it in took a while
                    break
                if not _may_open(profile, c):  # and a setting can be saved meanwhile
                    continue
                result = send(profile, item, window, actor="stealth")
                (report.sent if result.sent else report.blocked).append(c.broker_id)
            else:
                report.ready.append(c.broker_id)
        except Stopped:  # this check has been let go of: it must do nothing more
            raise
        except Exception as exc:  # one company's page never stops the rest of the check
            if not _tried(profile, c) and not _for_the_person(profile, c):
                _blocked(
                    profile,
                    c,
                    exc.message
                    if isinstance(exc, StealthError)
                    else "Something went wrong with their page. Please check it yourself.",
                    person=True,  # one try for each request: not opened again every day
                )
            if not isinstance(exc, StealthError):
                log.warning("a web form failed", exc_info=True)
            report.blocked.append(c.broker_id)
        finally:
            if window is not None:
                with contextlib.suppress(Exception):
                    window.close()
    return report
