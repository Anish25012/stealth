"""Prepare one request for review, or process a bounded daily batch."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import uuid4

from stealth import autopilot
from stealth.cases import engine
from stealth.cases.state import Case, Status, all_cases, get_case
from stealth.core import clock
from stealth.core.errors import StealthError
from stealth.core.paths import ensure_private_dir
from stealth.core.watch import Watch
from stealth.db import events
from stealth.forms.plan import Plan, plan
from stealth.forms.window import FormWindow
from stealth.profiles.models import Settings
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker

# record validates actions against the shared display labels.

Brokers = dict[str, Broker]
RECEIVED = re.compile(
    r"\b(?:your (?:erasure |deletion )?request (?:has been |was |is )?(?:successfully )?"
    r"(?:received|submitted)|we (?:have )?received your request|"
    r"request submitted successfully)\b",
    re.I,
)
ERROR = re.compile(
    r"\b(?:error|fail(?:ed|ure)?|invalid|unsuccessful|try again|unable|could not|not received)\b",
    re.I,
)


@dataclass
class Prepared:
    case: Case
    plan: Plan
    picture: bytes
    seen_url: str
    window: FormWindow
    before: str = field(repr=False)
    used: bool = False


@dataclass(frozen=True)
class Outcome:
    sent: bool
    reason: str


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
    return settings.forms if AVAILABLE else "off"


def can_offer_auto(settings: Settings) -> bool:
    return AUTO_ALLOWED and mode(settings) == "show" and settings.forms_approved >= 3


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


def _tried(profile: Profile, case: Case) -> bool:
    """Whether this round's form has already been sent, or may have been."""
    return any(
        e["type"] == "form_attempt" and e["payload"].get("round") == case.round
        for e in events.for_case(profile.conn, case.id)
    )


def prepare(profile: Profile, case: Case, window: FormWindow, brokers: Brokers) -> Prepared:
    case = get_case(profile.conn, case.id)
    if not AVAILABLE:
        raise StealthError(HELD_BACK)
    if not _eligible(profile.settings(), case):
        raise StealthError("Form filling is off or this case is no longer waiting.")
    broker = brokers.get(case.broker_id)
    url = case.custom_url or (broker.form_url if broker else None)
    window.domains = set(broker.all_domains if broker else (case.broker_domain,))
    if not url or not window.accepts(url):
        raise StealthError("This is not an approved company form address.")
    window.open(url)
    seen = window.read()
    p = plan(
        seen,
        profile.person(),
        profile.mail_account(),
        engine.details_for(profile, case, brokers),
        engine.jurisdiction_of(profile),
        window.domains,
        demo_origin=window.demo_origin,
    )
    address = urlsplit(seen.url)._replace(query="", fragment="").geturl()
    png = b""
    if not p.blockers:
        window.fill(p)
        png = window.picture()
        _save(profile, case, "form_filled", png)
        # The site only: a form's address can carry a token or an email address in its path.
        site = urlsplit(seen.url)._replace(path="/", query="", fragment="").geturl()
        events.append(profile.conn, "form_filled", case_id=case.id, fields=p.filled, url=site)
    return Prepared(case, p, png, address, window, window.result()[1])


# Sending without the person looking first stays locked until the form window has had a
# second independent safety review. Nothing in the app can switch this on.
AUTO_ALLOWED = False


def _finish(
    profile: Profile, item: Prepared, window: FormWindow, actor: str, manual: bool
) -> Outcome:
    if not AVAILABLE:
        raise StealthError(HELD_BACK)
    c = item.case
    s = profile.settings()
    if (
        item.used
        or item.window is not window
        or item.plan.blockers
        or not _eligible(s, get_case(profile.conn, c.id))
        or (
            not manual
            and (item.plan.robot_check or actor != {"auto": "stealth", "show": "you"}[s.forms])
        )
    ):
        return Outcome(False, "Stealth cannot send this form.")
    now = get_case(profile.conn, c.id)
    if now.round != c.round or (s.forms == "auto" and not AUTO_ALLOWED) or _tried(profile, now):
        return Outcome(False, "Stealth cannot send this form.")
    item.used = True
    events.append(profile.conn, "form_attempt", case_id=c.id, actor=actor, round=c.round)
    profile.conn.commit()  # on record before anything leaves, so it is never sent twice
    _, text = window.result() if manual else window.send(item.plan)
    _save(profile, c, "form_sent", window.picture())
    if window.robot_after:
        reason = "A robot check appeared when the form was sent. Please check it yourself."
        events.append(profile.conn, "form_blocked", case_id=c.id, reason=reason)
        return Outcome(False, reason)
    if ERROR.search(text) or not RECEIVED.search(text) or RECEIVED.search(item.before):
        reason = (
            "The page reported an error."
            if ERROR.search(text)
            else "The page did not confirm receipt."
        )
        events.append(profile.conn, "form_blocked", case_id=c.id, reason=reason)
        return Outcome(False, reason)
    sent = engine.mark_sent(profile, c, engine.jurisdiction_of(profile), actor=actor)
    if actor == "stealth":
        autopilot.record(profile, sent, what="form")
    elif not manual:
        profile.save_settings(forms_approved=s.forms_approved + 1)
    return Outcome(True, "The company confirmed receipt.")


def send(profile: Profile, prepared: Prepared, window: FormWindow, *, actor: str) -> Outcome:
    return _finish(profile, prepared, window, actor, False)


def sent_by_person(profile: Profile, prepared: Prepared, window: FormWindow) -> Outcome:
    return _finish(profile, prepared, window, "you", True)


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
    for c in waiting(profile, brokers, skip):
        if limit <= 0 or not watch.step():
            break
        # Never retry a possibly delivered request during the next daily cycle.
        if _tried(profile, c):
            continue
        limit -= 1
        window = make_window()
        try:
            item = prepare(profile, c, window, brokers)
            reasons = list(item.plan.blockers)
            if item.plan.robot_check:
                reasons.append("Complete the robot check and send the form yourself.")
            if reasons:
                events.append(profile.conn, "form_blocked", case_id=c.id, reason=" ".join(reasons))
                report.blocked.append(c.broker_id)
            elif mode(profile.settings()) == "auto" and AUTO_ALLOWED:
                result = send(profile, item, window, actor="stealth")
                (report.sent if result.sent else report.blocked).append(c.broker_id)
            else:
                events.append(
                    profile.conn, "form_ready", case_id=c.id, reason="Waiting for your approval."
                )
                report.ready.append(c.broker_id)
        except StealthError as exc:
            events.append(profile.conn, "form_blocked", case_id=c.id, reason=str(exc))
            report.blocked.append(c.broker_id)
        finally:
            window.close()
    return report
