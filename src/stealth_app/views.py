"""What the dashboard shows, in plain English, worked out from the engine's records.

No HTTP here, so the same numbers can feed the monthly report later without drifting from the
dashboard. Broker replies are hostile input: they're turned into plain text and never rendered as
HTML, and evidence paths are checked to stay inside the profile's folder.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage, Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from stealth import __version__, autopilot, score, unsure
from stealth.cases import deliveries, waiting
from stealth.cases.state import TRANSITIONS, Case, Status
from stealth.core import clock
from stealth.core.charsets import decoded
from stealth.core.errors import ProfileError
from stealth.core.jurisdictions import UK, Jurisdiction, for_country
from stealth.custom import store as custom
from stealth.db import events
from stealth.inbox import classifier, parsing, sender, verify
from stealth.inbox.responses import (
    Reading,
    message_to_read,
    reading_of,
    reading_to_show,
    what_they_asked,
)
from stealth.profiles.models import Settings
from stealth.profiles.store import Profile
from stealth.templates.render import format_date
from stealth_app import snapshot

if TYPE_CHECKING:
    from stealth_app import insights

# Statuses ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class StatusInfo:
    label: str  # short, shown in a badge
    group: str  # which list on the overview it belongs to
    tone: str  # badge style: action, waiting, good, held, problem or neutral


STATUS: dict[Status, StatusInfo] = {
    Status.DRAFT: StatusInfo("Waiting for your OK", "approve", "action"),
    Status.QUEUED: StatusInfo("Sending soon", "progress", "waiting"),
    Status.AWAITING_FORM: StatusInfo("Web form to fill in", "you", "action"),
    Status.SENT: StatusInfo("Letter sent", "progress", "waiting"),
    Status.REPLIED: StatusInfo("Reply to read", "you", "action"),
    Status.ID_REQUESTED: StatusInfo("They asked for ID or details", "you", "action"),
    Status.EXTENDED: StatusInfo("They took extra time", "progress", "waiting"),
    Status.REMOVED: StatusInfo("Deleted", "done", "good"),
    Status.NO_DATA: StatusInfo("Held nothing", "done", "held"),
    Status.CANT_FIND: StatusInfo("Can't find you without a device ID", "done", "neutral"),
    Status.REFUSED: StatusInfo("Refused", "you", "problem"),
    Status.BOUNCED: StatusInfo("Email didn't arrive", "problem", "problem"),
    Status.COMPLAINT_SENT: StatusInfo("Complaint sent", "progress", "waiting"),
    Status.ICO_READY: StatusInfo("Ready for the ICO", "you", "action"),
    Status.ESCALATED: StatusInfo("Reported to the ICO", "progress", "waiting"),
    Status.NEEDS_YOU: StatusInfo("Needs you", "you", "action"),
    Status.SKIPPED: StatusInfo("Skipped", "done", "neutral"),
}

FORM_SENT = StatusInfo("Form sent", "progress", "waiting")

GROUPS: dict[str, tuple[str, str]] = {
    "approve": (
        "Waiting for your OK",
        "Letters Stealth has written. They wait until you approve them.",
    ),
    "you": ("Needs you", "Things only you can do, like reading a reply or filling in a web form."),
    "progress": ("In progress", "Letters sent and waiting for an answer. Stealth keeps track."),
    "problem": ("Problems", "Letters that didn't arrive."),
    "done": ("Done", "Companies with nothing more to come for now."),
}


def _on(day: date | None) -> str:
    return format_date(day) if day else "a date not yet known"


# What each status means, with {deadline} and {next} filled in from the case's dates.
EXPLAIN: dict[Status, str] = {
    Status.DRAFT: "Stealth has written this letter. It won't be sent until you approve it.",
    Status.QUEUED: "Approved. It goes out at the next daily check, within your daily limit.",
    Status.AWAITING_FORM: (
        "This company only accepts requests through its own web form. Fill it in, then tell "
        "Stealth."
    ),
    Status.SENT: "They must reply by {deadline}.",
    Status.EXTENDED: "They took the extra time the law allows. They must reply by {deadline}.",
    Status.REPLIED: "They replied, and Stealth wasn't sure what it means. Read it and confirm.",
    Status.ID_REQUESTED: (
        "They asked for ID or more details. Their time limit is paused until you send what "
        "they reasonably need."
    ),
    Status.REMOVED: (
        "They deleted your data. Companies re-list people, so Stealth asks again on {next}."
    ),
    Status.NO_DATA: "They said they hold nothing about you. Stealth checks again on {next}.",
    Status.CANT_FIND: (
        "They only know people by a phone's advertising ID or a cookie, so they can't look you up "
        "by name or email. They haven't said whether they hold anything. Nothing more is sent."
    ),
    Status.REFUSED: "They refused. You can send them a formal complaint, which they must answer.",
    Status.BOUNCED: (
        "The email address Stealth has for them didn't work. When an update to the company list "
        "fixes it, Stealth tries again."
    ),
    Status.COMPLAINT_SENT: (
        "A formal complaint went to them. If it isn't put right by {next}, you can go to the ICO."
    ),
    Status.ICO_READY: (
        "They had their chance. You can now complain to the ICO, the UK's data protection "
        "regulator."
    ),
    Status.ESCALATED: "You've reported them to the ICO. Tell Stealth if they delete your data.",
    Status.NEEDS_YOU: "Their time limit has passed and there's a reply nobody has read yet.",
    Status.SKIPPED: "You chose to skip this company.",
}
LATE = "Their reply was due by {deadline}. The next daily check sends them a formal complaint."
LATE_ASK = (
    "Their reply was due by {deadline}. A formal complaint is ready: Stealth sends it when you say."
)
# This round's formal complaint has gone, and the case isn't at "complaint sent": it is
# waiting again and late again, or was refused. A company gets one complaint for each request.
COMPLAINED = (
    "A formal complaint went to them on {complaint}, and it hasn't been put right. They won't "
    "get a second complaint: once the first has had its time, Stealth will say that you can "
    "go to the ICO."
)
# A missed deadline, when complaints wait for the person's OK (the default).
COMPLAINT_WAITING = StatusInfo("Deadline passed", "you", "action")
# Sent, and an email nothing ties to our letter says it didn't arrive: `waiting.unsure_bounce`.
MAY_NOT_HAVE_ARRIVED = StatusInfo("May not have arrived", "you", "action")
MAY_NOT_HAVE_ARRIVED_TEXT = "Stealth sends this company nothing more until you answer."
# On Autopilot: letters to core companies, and complaints after a refusal, go by themselves.
AUTOPILOT_SENDS = StatusInfo("Autopilot sends soon", "progress", "waiting")
AUTOPILOT_COMPLAINS = StatusInfo("Complaint going out", "progress", "waiting")
AUTOPILOT_DRAFT = "Autopilot sends this letter at the next daily check, within your daily limit."
AUTOPILOT_REFUSED = "They refused. Autopilot sends them a formal complaint at the next daily check."
# The person used a company's confirmation link near its deadline or after it: it gets longer.
MORE_TIME = "They must reply by {deadline}, 14 days after you confirmed your request."
REFUSED_WAITS = StatusInfo("Refused", "progress", "waiting")
REFUSED_WAITS_TEXT = (
    "They refused. A formal complaint can go after {more}, 14 days after you confirmed "
    "your request."
)
FORM_LATE = "Their time limit has passed, and they can only be chased through their website."


# A letter or a complaint that may have gone (`stealth.unsure`): only the person can say.
IN_DOUBT = StatusInfo("May have gone", "you", "action")
IN_DOUBT_TEXT = "It may have gone. Stealth is asking you what happened."


def in_doubt(email: unsure.Unsure | None) -> bool:
    """Whether what the case's status says is coming may have happened already."""
    return email is not None and email.kind in (unsure.REQUEST, deliveries.COMPLAINT)


def plain_info(status: Status, *, by_form: bool) -> StatusInfo:
    """A status by itself. `by_form`: the company takes requests by its web form, so what was
    sent to it is no letter."""
    return FORM_SENT if by_form and status is Status.SENT else STATUS[status]


def overdue(case: Case, today: date) -> bool:
    return case.overdue(today)


def status_info(case: Case, today: date, settings: Settings) -> StatusInfo:
    """The badge and list for a case. A missed deadline needs the person, unless complaints
    go automatically; on Autopilot, core drafts and refusals don't need them either."""
    late = overdue(case, today) and can_complain(case, today)
    if late and not autopilot.complaints_automatic(settings):
        return COMPLAINT_WAITING
    if _refused_too_soon(case, today):
        return REFUSED_WAITS
    if autopilot.handles_draft(settings, case):
        return AUTOPILOT_SENDS
    if autopilot.is_on(settings) and case.status is Status.REFUSED and can_complain(case, today):
        return AUTOPILOT_COMPLAINS
    return plain_info(case.status, by_form=case.method == "form")


def _refused_too_soon(case: Case, today: date) -> bool:
    """Refused, and still within the 14 days from when the person confirmed the request."""
    return (
        case.status is Status.REFUSED and not case.complained and case.too_soon_to_complain(today)
    )


def explain(case: Case, today: date, settings: Settings | None = None) -> str:
    """One sentence on where a case stands and what happens next."""
    text = EXPLAIN[case.status]
    automatic = settings is not None and autopilot.complaints_automatic(settings)
    if settings is not None and autopilot.handles_draft(settings, case):
        start = autopilot.starts_on(settings)
        text = (
            f"Autopilot sends this letter from {format_date(start)}, within your daily limit."
            if start and start > today
            else AUTOPILOT_DRAFT
        )
    elif case.complained and (overdue(case, today) or case.status is Status.REFUSED):
        text = COMPLAINED
    elif _refused_too_soon(case, today):
        text = REFUSED_WAITS_TEXT
    elif settings is not None and autopilot.is_on(settings) and case.status is Status.REFUSED:
        text = AUTOPILOT_REFUSED if case.contact else text
    elif overdue(case, today):
        # With no address there is nobody to email a complaint to.
        text = FORM_LATE if not case.contact else LATE if automatic else LATE_ASK
    elif case.status is Status.NEEDS_YOU and (case.method == "form" or not case.contact):
        text = FORM_LATE
    if case.has_more_time and not overdue(case, today):
        if case.status in (Status.SENT, Status.EXTENDED):
            text = MORE_TIME
        elif case.status is Status.NEEDS_YOU:
            text = EXPLAIN[Status.REPLIED]  # their time isn't up after all
    return text.format(
        more=_on(case.more_time_until),
        deadline=_on(case.reply_by),
        next=_on(case.next_action_on),
        complaint=_on(case.complaint_on),
    )


# Overview ----------------------------------------------------------------------------------


@dataclass
class Row:
    case: Case
    info: StatusInfo
    explanation: str
    overdue: bool


READS_REPLIES = (Status.REPLIED, Status.NEEDS_YOU)


def rows(profile: Profile) -> list[Row]:
    return snapshot.of(profile).once(_rows)


def _rows(snap: snapshot.Snapshot) -> list[Row]:
    today, settings = snap.today, snap.settings()
    asked = {email.case.id for email in snap.unsure if in_doubt(email)}
    result = []
    for case in snap.cases:
        late = overdue(case, today)
        explanation = explain(case, today, settings)
        if case.status in READS_REPLIES:
            reading = reading_to_show(snap, case, snap.mail)
            if reading and reading.kind != classifier.UNKNOWN:
                explanation = f"Stealth's reading: {reading.label.lower()}. Check it and confirm."
        info = status_info(case, today, settings)
        if waiting.unsure_bounce(snap.conn, case, snap.mail) is not None:
            info, explanation = MAY_NOT_HAVE_ARRIVED, MAY_NOT_HAVE_ARRIVED_TEXT
        elif case.id in asked:
            info, explanation = IN_DOUBT, IN_DOUBT_TEXT
        result.append(Row(case, info, explanation, late))
    return result


def grouped(all_rows: list[Row]) -> dict[str, list[Row]]:
    groups: dict[str, list[Row]] = {key: [] for key in GROUPS}
    for row in all_rows:
        groups[row.info.group].append(row)
    return groups


def _companies(n: int) -> str:
    return f"{n} compan{'y' if n == 1 else 'ies'}"


@dataclass(frozen=True)
class Summary:
    """The answer to "am I protected, and is there anything I need to do?"."""

    removed: int  # removed, or said they held nothing
    progress: int
    needs: int  # letters to approve plus things only the person can do
    problems: int
    active: int  # every company except skipped ones
    percent: int  # removed as a share of active
    headline: str
    text: str
    tone: str  # "good" when nothing needs the person, otherwise "action"


def summary(groups: dict[str, list[Row]]) -> Summary:
    removed = sum(1 for r in groups["done"] if r.case.status in (Status.REMOVED, Status.NO_DATA))
    skipped = sum(1 for r in groups["done"] if r.case.status is Status.SKIPPED)
    needs = len(groups["approve"]) + len(groups["you"])
    problems = len(groups["problem"])
    progress = sum(in_progress(row) for row in groups["progress"])
    active = sum(len(rows) for rows in groups.values()) - skipped
    percent = round(100 * removed / active) if active else 0
    attention = needs + problems
    deleted = sum(1 for r in groups["done"] if r.case.status == Status.REMOVED)
    held = removed - deleted
    gone = f"{_companies(deleted)} {'has' if deleted == 1 else 'have'} deleted your data"
    if held:
        gone += f" and {held} held nothing"
    if not active:
        headline, text = "Nothing to track yet", "Stealth hasn't written to any companies."
    elif attention:
        headline = f"{attention} companies need you" if attention > 1 else "1 company needs you"
        text = f"{gone} so far."
    elif progress:
        headline = "You're protected"
        text = f"{gone}. Stealth is waiting on {progress} more and keeps checking."
    else:
        headline = "You're protected"
        text = f"{gone}."
        if removed:
            text += " Stealth will ask them again, in case they re-list you."
        elif unfound := sum(1 for r in groups["done"] if r.case.status is Status.CANT_FIND):
            can = "can't find you without a device ID"
            headline, text = "Nothing needs you", f"{_companies(unfound)} {can}."
    return Summary(
        removed,
        progress,
        needs,
        problems,
        active,
        percent,
        headline,
        text,
        "action" if attention else "good",
    )


@dataclass(frozen=True)
class LastRun:
    when: str  # "Today at 09:02", "Yesterday at 09:00", "3 November at 09:01", or ""
    result: str


def local_time(moment: datetime) -> str:
    """A moment as this computer's clock shows it: "21 December 2026, 09:00"."""
    here = (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone()
    return f"{format_date(here.date())}, {here:%H:%M}"


def duration(minutes: int) -> str:
    """How long something takes, roughly: "25 minutes", "1 hour 40 minutes", "5 hours"."""
    if minutes < 60:
        return plural(minutes, "minute")
    hours, left = divmod(10 * round(minutes / 10), 60)
    return plural(hours, "hour") + (f" {left} minutes" if left else "")


def last_run(settings: Any) -> LastRun:
    """When Stealth last checked by itself, in words, in this computer's time zone."""
    if not settings.last_auto_run:
        return LastRun("", settings.last_auto_result)  # none has got to its end
    when = datetime.fromisoformat(settings.last_auto_run).astimezone()
    today = clock.now().astimezone().date()
    if when.date() == today:
        day = "Today"
    elif (today - when.date()).days == 1:
        day = "Yesterday"
    else:
        day = format_date(when.date())
    return LastRun(f"{day} at {when:%H:%M}", settings.last_auto_result)


def score_words(result: score.Score) -> str:
    """The score in words. Without a check of listings it's only part of the picture, so say so."""
    return result.words if result.listings_checked else "Not complete: listings aren't checked yet"


def nav_counts(groups: dict[str, list[Row]]) -> dict[str, int]:
    """The number beside "Needs you" in the sidebar: everything waiting on the person."""
    return {"/needs": sum(len(groups[key]) for key in ("approve", "you", "problem"))}


def needs_count(profile: Profile, groups: dict[str, list[Row]] | None = None) -> int:
    """Everything waiting on the person, including companies Autopilot left for them."""
    groups = grouped(rows(profile)) if groups is None else groups
    return nav_counts(groups)["/needs"] + len(custom.held_for_you(profile))


def next_daily_check(settings: Any) -> date | None:
    """The day the next daily check is due, in this computer's time zone (as `scheduler.is_due`
    has it); None if Stealth doesn't check by itself."""
    if not settings.auto_run:
        return None
    today = clock.now().astimezone().date()
    if not settings.last_auto_run:
        return today
    last = datetime.fromisoformat(settings.last_auto_run).astimezone().date()
    return today + timedelta(days=1) if last >= today else today


def today_for(profile: Profile) -> date:
    return snapshot.of(profile).today


# What the person can do on a case ------------------------------------------------------------

# Reply outcomes, in the words a person would use.
OUTCOME_CHOICES: list[tuple[str, Status | None, str]] = [
    # For an email that asks for a click on a link, and only while one is waiting.
    ("link_confirmed", None, "I've confirmed it myself with the link they sent"),
    ("removed", Status.REMOVED, "They've deleted my data"),
    ("no_data", Status.NO_DATA, "They hold no data about me"),
    ("cant_find", Status.CANT_FIND, "They can't find me without a device ID"),
    ("refused", Status.REFUSED, "They refused"),
    ("id_requested", Status.ID_REQUESTED, "They asked for ID or more details"),
    ("extended", Status.EXTENDED, "They said they need more time"),
    ("info_supplied", None, "I've sent them the ID or details they asked for"),
    ("escalated", Status.ESCALATED, "I've complained to the ICO"),
]


def only_by_device(profile: Profile, case: Case) -> bool:
    """Recorded as holding nothing, as up to 0.5.3 a reply was that only says they can't find
    anyone without a device ID. The person can put it right; Stealth never does by itself."""
    if case.status is not Status.NO_DATA:
        return False
    reading = snapshot.of(profile).replies.reading(case)
    return reading is not None and reading.kind == classifier.CANT_IDENTIFY


def outcomes_for(case: Case, *, link: bool = True, heard: bool = False) -> list[tuple[str, str]]:
    """The reply outcomes that make sense for this case right now. `link`: a "click to confirm"
    email is waiting (`responses.link_to_confirm`). `heard`: they have written since the letter
    bounced (`waiting.later_replies`), so it can be said what they meant."""
    if case.status in (Status.DRAFT, Status.QUEUED, Status.AWAITING_FORM, Status.SKIPPED):
        return []
    if case.status in (Status.NO_DATA, Status.CANT_FIND):
        return []  # settled: see `only_by_device` for the one thing that can be put right
    bounced = case.status is Status.BOUNCED
    if bounced and not heard:
        return []
    allowed = TRANSITIONS[Status.SENT if bounced else case.status]
    choices = []
    for value, target, label in OUTCOME_CHOICES:
        if value == "link_confirmed":
            if link and case.status in READS_REPLIES and case.last_request_on:
                choices.append((value, label))
        elif target is None:
            if case.status is Status.ID_REQUESTED:
                choices.append((value, label))
        elif target is Status.ESCALATED:
            if case.status is Status.ICO_READY:
                choices.append((value, label))
        elif target in allowed and target is not case.status:
            choices.append((value, label))
    return choices


# Stealth's reading of a reply ------------------------------------------------------------------

SUGGESTED_OUTCOME = {
    classifier.REMOVED: "removed",
    classifier.NO_DATA: "no_data",
    classifier.REFUSED: "refused",
    classifier.ID_REQUESTED: "id_requested",
    classifier.INFO_REQUESTED: "id_requested",
    classifier.EXTENDED: "extended",
    classifier.CANT_IDENTIFY: "cant_find",
}
ADVICE = {
    classifier.OPT_OUT_ONLY: "They haven't confirmed erasure. You can ask them to confirm it.",
    classifier.SENDER_ONLY: "They haven't checked the other addresses in your letter.",
    classifier.REMOVED: "If that's right, save it below. Stealth still asks again later, because "
    "companies re-list people.",
    classifier.SUPPRESSED: "Suppressed usually means hidden or not used, and still kept. Don't "
    "choose deleted unless they also say that it has been deleted.",
    classifier.NO_DATA: "If that's right, save it below. Stealth checks again later.",
    classifier.REFUSED: "If that's right, save it below. You can then send them a formal "
    "complaint, which they must answer.",
    classifier.ID_REQUESTED: "Stealth has written a reply that gives them what the law allows "
    "them to ask for, and no more. Read it below before sending.",
    classifier.INFO_REQUESTED: "Stealth has written a reply with the details from your profile. "
    "Read it below before sending.",
    classifier.EXTENDED: "The law lets them take up to two extra months for a complex request. "
    "If that's right, save it below and Stealth moves the deadline.",
    classifier.FORM_REQUIRED: "Some companies insist on their own form. You don't have to use "
    "it, but it is often the quickest way. If you'd rather not, Stealth keeps the clock running "
    "on your email.",
    classifier.ACKNOWLEDGED: "Nothing to do: their time limit keeps running.",
    classifier.CANT_IDENTIFY: "They only know people by a phone's advertising ID or a cookie, so "
    "they can't find anything by your name and email. It isn't a refusal, and it doesn't say "
    "what they hold. To stop new tracking, see Turn off your phone's advertising ID under "
    "Protect yourself.",
    classifier.PROCESSOR: "They say they only handle data for another company. If they named it, "
    "Autopilot writes to that company after the usual four checks. If not, you can ask them who "
    "it is.",
    classifier.RELATIONSHIP: "On Autopilot, Stealth answers that you know of no relationship with "
    "them, and asks them to search everything using your first letter's details.",
    classifier.AUTO_REPLY: "Nothing to do: it's an automatic message.",
}
# For those two "nothing to do" readings when Stealth isn't sure that's all the reply says.
MAY_NEED_YOU = (
    "It may also ask you for something, send you somewhere else or say they won't deal with "
    "it by email. Read it before you choose."
)


@dataclass(frozen=True)
class Suggestion:
    kind: str
    label: str
    quote: str
    confident: bool
    outcome: str | None  # the answer to preselect, if it's one of the choices
    advice: str
    link: str | None  # a web form's address, where `can_show` allows it
    theirs: bool = True  # the email counts as the company's own words


def _own_domains(case: Case, known: Iterable[str] = ()) -> set[str]:
    """The company's own: its website, others Stealth's list gives it, and its contact's."""
    domains = {d.lower() for d in (*known, case.broker_domain) if d}
    if case.contact:
        domains.add(case.contact.rsplit("@", 1)[-1].lower())
    return {d for d in domains if not classifier.PUBLIC_MAIL.fullmatch(d)}


def can_show(url: str, origin: sender.Origin, domains: set[str]) -> bool:
    """Whether an address in an email may be shown for the person to use, as a link or as text.

    Only when the email is vouched for, addressed to them and answers our letter, and the address
    is on the company's own website. The first isn't enough: a contact form on that website
    signs, and sends to anyone, whatever a stranger types in it."""
    # The same test the inbox makes before it opens a link itself: plain HTTPS on the
    # company's own name, with no sign-in part, odd port or backslash. A browser reads
    # "https://elsewhere.test\\@company.example/" as elsewhere.test.
    return origin.trusted and origin.proven and verify.safe_url(url, domains, reserved=True)


def suggestion(profile: Profile, case: Case, domains: set[str]) -> Suggestion | None:
    """What Stealth thinks the latest reply means, for a case waiting on the person."""
    if case.status not in (*READS_REPLIES, Status.ID_REQUESTED):
        return None
    reading = reading_to_show(profile, case)
    if reading is None or reading.kind == classifier.UNKNOWN:
        return None
    choices = {value for value, _label in outcomes_for(case)}
    # A reply that only stops marketing emails is an opt-out, whatever word it uses.
    kind = classifier.OPT_OUT_ONLY if reading.only_marketing else reading.kind
    outcome = SUGGESTED_OUTCOME.get(kind)
    link = None
    if reading.kind == classifier.FORM_REQUIRED:
        own = _own_domains(case, domains)
        link = next((u for u in reading.urls if can_show(u, reading.origin, own)), None)
    return Suggestion(
        kind=reading.kind,
        label=reading.label,
        quote=reading.quote,
        confident=reading.confident,
        outcome=outcome if outcome in choices else None,
        advice=MAY_NEED_YOU
        if reading.kind in (classifier.ACKNOWLEDGED, classifier.AUTO_REPLY)
        and not reading.confident
        else ADVICE.get(kind, ""),
        link=link,
        theirs=reading.origin.counts,
    )


def can_respond(profile: Profile, case: Case) -> str | None:
    """ "id" or "info" when Stealth has a drafted answer to send for this case."""
    return what_they_asked(profile, case)


def can_skip(case: Case) -> bool:
    return Status.SKIPPED in TRANSITIONS[case.status]


def can_complain(case: Case, today: date) -> bool:
    """Going by the case alone, for the lists. See `engine.why_no_complaint` for the rest."""
    return case.can_complain(today)


def plural(count: int, one: str, many: str | None = None) -> str:
    """ "1 letter", "2 letters": never "letter(s)"."""
    return f"{count} {one if count == 1 else many or one + 's'}"


# Timeline and evidence -----------------------------------------------------------------------


EVENT_TEXT = {
    "case_created": "Stealth added this company",
    "reply_received": "Stealth found their reply",
    "auto_settled": "Stealth read their reply and recorded the answer",
    "email_first": "Stealth found an email address, so no web form is needed",
    "form_filled": "Stealth filled in their web form",
    "form_attempt": "Stealth started to send their web form",
    "form_ready": "Their web form is filled in and waiting for you",
    "form_blocked": "Their web form needs you",
    "form_unsent": "Their web form didn't go",
    "form_closed": "Their web form was closed, and nothing was sent",
    "form_sent": "Their web form was sent",
    "email_followup_queued": "A note about your other email address is waiting to go",
    "email_followup_sent": "Stealth told them about your other email address",
    "email_followup_skipped": "You chose not to tell them about your other email address",
    "address_search": "Stealth looked on their website for a new address",
    "controller_named": "They named another company as the one holding your data",
    "case_rebuilt": "Stealth rebuilt this company's history from your sent mail",
    "listing_found": "You found a page about you on their site",
    "sender_request_queued": "A request from your other address is waiting to go",
    "sender_request_sent": "Stealth wrote again from your other address",
    "sender_request_skipped": "You chose not to write from your other address",
    "link_opening": "Autopilot went to open their confirmation link",
    "link_replayed": "Stealth left the link in this old email unopened",
    "link_repeated": "They sent a confirmation link that had already been used",
    "verify_skipped": "Autopilot left their confirmation link for you",
    "auto_send_held": "Autopilot didn't write to them: a check didn't pass",
    "send_failed": "Sending failed",
    "delivery_went": "You said an email that may not have gone did go",
    "delivery_shown": "Stealth found that an email that may not have gone did go",
    "delivery_again": "An email that may not have gone is to be sent again",
    "delivery_failed": "You said an email that may have gone didn't go",
    deliveries.UNSETTLED: "Nobody said whether an email that may have gone did go",
    "ico_complaint_drafted": "ICO complaint drafted",
    waiting.LINK_CONFIRMED: "You confirmed the request with the link they sent",
    waiting.BOUNCE_ANSWERED: "You said your letter to them didn't arrive",
    waiting.BOUNCE_FILED: "An email said your letter couldn't be delivered, but nothing changed",
    waiting.REPLY_READ: "You read an email they sent later",
    waiting.BROUGHT_BACK: "Stealth read their earlier reply again, and it needs you",
    "note": "Your note",
}
MESSAGE_TEXT = {
    ("out", "request"): "Removal request sent",
    ("out", "complaint"): "Formal complaint sent",
    ("out", "response"): "Your answer to their request sent",
    ("out", "extra_email"): "Told them about your other email address",
    ("out", "chase"): "Asked them to confirm your data is deleted",
    ("out", "form"): "Told them a request by email is valid",
    ("out", "relationship"): "Told them to search everything they hold",
    ("in", "reply"): "Reply received",
    ("in", "bounce"): "Email bounced",
    ("in", "unmatched_bounce"): "An email says your letter didn't arrive",
}


@dataclass
class Entry:
    at: datetime
    text: str
    detail: str
    who: str
    message_id: int | None = None


TO_ROBOT_CHECK = "You went to the robot check on their web form"


def _status_text(payload: dict[str, Any], by_form: bool) -> str:
    by_form = by_form or payload.get("before") == Status.AWAITING_FORM.value
    try:
        after = plain_info(Status(payload.get("after", "")), by_form=by_form).label
    except ValueError:
        after = str(payload.get("after"))
    return f"Now: {after}"


def timeline(profile: Profile, case: Case) -> list[Entry]:
    """Everything that happened to a case, oldest first: the audit log plus every message."""
    return _entries(
        events.for_case(profile.conn, case.id),
        messages(profile, case),
        by_form=case.method == "form",
    )


def _entries(
    happened: list[dict[str, Any]], letters: list[dict[str, Any]], *, by_form: bool
) -> list[Entry]:
    entries = []
    for event in happened:
        payload = event["payload"]
        if event["type"] == waiting.BOUNCE_UNSURE:
            continue  # the email itself is in the list
        if event["type"] == "status_changed":
            text, detail = _status_text(payload, by_form), str(payload.get("reason", ""))
        elif event["type"] == autopilot.EVENT:
            what = str(payload.get("what", ""))
            done = "Done" if what == "verify" else "Sent"
            text = f"{done} automatically: {autopilot.WHAT.get(what, what).lower()}"
            detail = str(payload.get("reason", ""))
        elif event["type"] == "reply_received" and payload.get("reading"):
            label = classifier.LABELS.get(str(payload["reading"]), "")
            text, detail = EVENT_TEXT["reply_received"], f"Stealth's reading: {label}"
        else:
            text, detail = (
                EVENT_TEXT.get(event["type"], event["type"]),
                str(payload.get("reason", "")),
            )
        if event["type"] == "form_attempt" and payload.get("robot"):
            text = TO_ROBOT_CHECK
        if event["type"] == waiting.BOUNCE_ANSWERED and not payload.get("bounced"):
            text = "You said that email could be ignored"
        who = "You" if event["actor"] == "you" else "Stealth"
        entries.append(Entry(datetime.fromisoformat(event["at"]), text, detail, who))
    for message in letters:
        who = "Stealth" if message["direction"] == "out" else (message["sender"] or "Them")
        entries.append(
            Entry(
                datetime.fromisoformat(message["occurred_at"]),
                MESSAGE_TEXT.get((message["direction"], message["kind"]), message["kind"]),
                message["subject"] or "",
                who,
                message_id=message["id"],
            )
        )
    entries.sort(key=lambda e: e.at)
    return entries


def messages(profile: Profile, case: Case) -> list[dict[str, Any]]:
    rows = profile.conn.execute(
        "SELECT * FROM message WHERE case_id = ? ORDER BY occurred_at, id", (case.id,)
    )
    return [dict(r) for r in rows]


def message_times(profile: Profile) -> list[tuple[int, int, str]]:
    """(message, case, when) for every message in a case."""
    rows = profile.conn.execute(
        "SELECT id, case_id, occurred_at FROM message WHERE case_id IS NOT NULL ORDER BY id"
    )
    return [(r["id"], r["case_id"], r["occurred_at"]) for r in rows]


def some_messages(profile: Profile, message_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """These messages by case, each case's as `messages` gives them."""
    found: dict[int, list[dict[str, Any]]] = {}
    for row in profile.conn.execute(
        "SELECT * FROM message WHERE id IN (SELECT value FROM json_each(?)) "
        "ORDER BY occurred_at, id",
        (json.dumps(message_ids),),
    ):
        found.setdefault(row["case_id"], []).append(dict(row))
    return found


def _evidence_path(profile: Profile, relative: str) -> Path:
    path = (profile.folder / relative).resolve()
    if not path.is_relative_to(profile.folder.resolve()):
        raise ProfileError("That evidence file is outside this profile.")
    return path


class _TextOnly(HTMLParser):
    """Keeps the words of an HTML email and drops everything else, scripts and styles included."""

    SKIP = frozenset({"script", "style", "head", "title"})
    BREAKS = frozenset({"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "table"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self._skipping += 1
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self._skipping:
            self._skipping -= 1

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextOnly()
    try:
        parser.feed(html)
        text = "".join(parser.parts)
    except AssertionError:  # broken HTML: the page must still open
        text = classifier.without_tags(html)
    lines = (line.strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


@dataclass
class ReadableMessage:
    subject: str
    sender: str
    to: str
    date: str
    body: str
    sha256: str
    verified: bool  # the file still matches the hash recorded when it was saved
    warning: str = ""  # when nothing vouches for who sent it
    link_note: str = ""  # what to do with the link it asks the person to use...
    link: str = ""  # ...and its address, to copy: shown as text, never as a link
    missing: bool = False  # its file is gone: only what the database says of it is known


def link_to_use(case: Case, reading: Reading | None, body: str = "") -> tuple[str, str]:
    """What to tell the person about a confirmation link left for them, and its address if it's
    one Stealth can show (`can_show`). `body`: the email's words, if they are shown beside it."""
    if (
        reading is None
        or reading.kind != classifier.VERIFY_LINK
        or case.status not in (*READS_REPLIES, Status.AWAITING_FORM)
    ):
        return "", ""
    if not (reading.origin.trusted and reading.origin.proven):
        # Its address can still be read in the email's own words, so don't claim it's hidden.
        read = " Its address is in the email's words, but don't copy it."
        return (
            "This email has a link. Stealth won't let you click it, because it can't be sure who "
            f"wrote it.{read if '://' in body or 'www.' in body.lower() else ''} Go to their "
            "website yourself instead, from your own bookmarks or a search.",
            "",
        )
    domains = _own_domains(case)
    try:
        link = verify.link_to_copy(reading.urls, domains)
    except ValueError:
        link = None
    if link is None or not can_show(link, reading.origin, domains):
        return "Open the email in your own mailbox to use its link.", ""
    return "To use the link in this email, copy this address into your web browser:", link


def _words(message: EmailMessage) -> str:
    """The words of an email, to show. Raises if they can't be made out."""
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    content = decoded(payload, part.get_content_charset())
    if len(content) > classifier.MAX_HTML:
        content = content[: classifier.MAX_HTML] + "\n(Only the start is shown.)"
    return html_to_text(content) if part.get_content_type() == "text/html" else content


def _date_shown(message: Message, raw: bytes) -> str:
    value = sender.raw_header(message, "Date") or parsing.top_header(raw, "Date")
    try:
        parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return value  # shown as it is
    except Exception:  # one the page would fail on
        return ""
    return value


MISSING_FILE = "This email's file is missing from this computer."


def readable(profile: Profile, case: Case, message_id: int) -> ReadableMessage:
    row = profile.conn.execute(
        "SELECT * FROM message WHERE id = ? AND case_id = ?", (message_id, case.id)
    ).fetchone()
    if row is None:
        raise ProfileError("That message isn't part of this case.")
    try:
        raw = _evidence_path(profile, row["path"]).read_bytes()
    except OSError:  # deleted, or somebody else's program has it
        return ReadableMessage(
            subject=row["subject"] or "",
            sender=row["sender"] or "",
            to="",
            date="",
            body=MISSING_FILE,
            sha256=row["sha256"],
            verified=False,
            missing=True,
        )
    body = "(Stealth couldn't read this email. Open it in your own mailbox to read it.)"
    # Nothing an email holds may stop the page being drawn, so its headers are read as they
    # arrived, and any failure is only that part's.
    message = Message()
    with suppress(Exception):
        message = parsing.parse(raw)
        body = _words(message)
    reading = reading_of(row) if row["direction"] == "in" and row["classification"] else None
    link_note, link = link_to_use(case, reading, body)
    return ReadableMessage(
        subject=sender.shown(message, "Subject") or parsing.top_header(raw, "Subject"),
        sender=sender.shown(message, "From") or parsing.top_header(raw, "From"),
        to=sender.shown(message, "To") or parsing.top_header(raw, "To"),
        date=_date_shown(message, raw),
        body=body.strip() or "(This message has no readable text.)",
        sha256=row["sha256"],
        verified=hashlib.sha256(raw).hexdigest() == row["sha256"],
        warning=reading.origin.warning if reading else "",
        link_note=link_note,
        link=link,
    )


def latest_reply(profile: Profile, case: Case) -> ReadableMessage | None:
    """The reply to deal with, shown where the person decides what it meant."""
    message_id = message_to_read(profile, case)
    return readable(profile, case, message_id) if message_id else None


def evidence_pack(profile: Profile, case: Case) -> bytes:
    """A zip of everything about one company: each email as sent or received, and the log."""
    buffer = io.BytesIO()
    entries = timeline(profile, case)
    chain_ok = events.verify_chain(profile.conn)
    jurisdiction = jurisdiction_for(profile)
    zone = ZoneInfo(jurisdiction.tz)

    def said(moment: datetime) -> str:
        there = (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(zone)
        return f"{format_date(there.date())}, {there:%H:%M}"

    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as pack:
        lines = [
            f"Evidence pack: {case.broker_name} ({case.broker_domain})",
            f"Reference: {case.ref}",
            f"Status: {plain_info(case.status, by_form=case.method == 'form').label}",
            f"Exported: {said(clock.now())}",
            f"Audit log intact: {'yes' if chain_ok else 'NO - it has been altered'}",
            "",
            f"Timeline (times in {jurisdiction.name}):",
        ]
        lines += [
            f"  {said(e.at)}  {e.text}" + (f" - {e.detail}" if e.detail else "") for e in entries
        ]
        lines += [
            "",
            "Each .eml file opens in any email program. Its fingerprint, which shows whether it "
            "has been changed since, is in manifest.json (as sha256).",
        ]
        pack.writestr("README.txt", "\n".join(lines) + "\n")
        manifest = []
        pictures = profile.conn.execute(
            "SELECT kind, path, sha256, created_at FROM artifact WHERE case_id = ? ORDER BY id",
            (case.id,),
        )
        for picture in pictures:  # of their web form, before and after it was sent
            path = _evidence_path(profile, picture["path"])
            if path.exists():
                pack.write(path, f"pictures/{path.name}")
            manifest.append(
                {
                    "file": f"pictures/{path.name}",
                    "kind": picture["kind"],
                    "at": picture["created_at"],
                    "sha256": picture["sha256"],
                }
            )
        for message in messages(profile, case):
            path = _evidence_path(profile, message["path"])
            if path.exists():
                pack.write(path, f"emails/{path.name}")
            manifest.append(
                {
                    "file": f"emails/{path.name}",
                    "direction": message["direction"],
                    "kind": message["kind"],
                    "at": message["occurred_at"],
                    "sha256": message["sha256"],
                }
            )
        log_rows = [
            {k: e[k] for k in ("id", "type", "at", "actor", "payload", "prev_hash", "hash")}
            for e in events.for_case(profile.conn, case.id)
        ]
        pack.writestr("manifest.json", json.dumps(manifest, indent=2))
        pack.writestr(
            "audit-log.json", json.dumps({"chain_intact": chain_ok, "events": log_rows}, indent=2)
        )
        draft = profile.evidence / case.broker_id / "ico-complaint-draft.txt"
        if draft.exists():
            pack.write(draft, "ico-complaint-draft.txt")
    return buffer.getvalue()


def evidence_file(profile: Profile, relative: str) -> Path:
    return _evidence_path(profile, relative)


# Exposure score ------------------------------------------------------------------------------


def exposure(profile: Profile) -> score.Score:
    from stealth.breaches import store as breaches
    from stealth.scan import results as scans

    return score.exposure(
        (c.status for c in snapshot.of(profile).cases),
        open_listings=scans.open_listings(profile),
        listings_checked=scans.ever_scanned(profile),
        breaches=breaches.open_count(profile),
    )


ISSUES_URL = "https://github.com/Anish25012/stealth/issues/new"


def dead_contact_link(profile: Profile, case: Case) -> str | None:
    """A pre-filled GitHub issue telling the project a company's address no longer works.

    Only the company's details go in it: its name, its published address and what happened.
    Nothing about the person. GitHub shows the issue to them before anything is posted.
    """
    row = profile.conn.execute(
        "SELECT contact, reason, flagged_at FROM broker_contact_flag WHERE broker_id = ? "
        "ORDER BY flagged_at DESC LIMIT 1",
        (case.broker_id,),
    ).fetchone()
    if row is None:
        return None
    when = format_date(datetime.fromisoformat(row["flagged_at"]).date())
    what = {"bounced": "Email to this address bounced"}.get(row["reason"], row["reason"])
    body = "\n".join(
        [
            f"**Company:** {case.broker_name} (`{case.broker_id}`)",
            f"**Website:** {case.broker_domain}",
            f"**Address in the list:** {row['contact'] or 'none'}",
            f"**What happened:** {what}, {when}.",
            f"**Stealth version:** {__version__}",
            "",
            "If you know their current privacy address or removal form, add it here.",
        ]
    )
    query = urlencode(
        {
            "title": f"Dead contact: {case.broker_name}",
            "body": body,
            "labels": "dead-contact",
        }
    )
    return f"{ISSUES_URL}?{query}"


_ICO_WORD = re.compile(r"\bICO\b")


def jurisdiction_for(profile: Profile | None) -> Jurisdiction:
    if profile is None:
        return UK
    try:
        return for_country(profile.person().country)
    except ProfileError:
        return UK


def regulator_wording(text: str, jurisdiction: Jurisdiction) -> str:
    """Pages are written for the UK. Elsewhere, name that place's regulator instead of the ICO."""
    if jurisdiction.code == UK.code:
        return text
    text = text.replace(", the UK's data protection regulator", "")
    text = text.replace(", the UK regulator,", ",")
    text = text.replace("the ICO's", f"{jurisdiction.regulator_short}'s")
    text = text.replace(
        "The ICO", jurisdiction.regulator_short[:1].upper() + jurisdiction.regulator_short[1:]
    )
    text = text.replace("the ICO", jurisdiction.regulator_short)
    return _ICO_WORD.sub(jurisdiction.regulator_abbr, text)


# A company's page: its story, where it is in the journey, and what kind of company it is --------

_ISO_DAY = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
# Notes the engine keeps for itself. They say nothing the line above them doesn't.
_QUIET_REASONS = {"new broker", "reply received", "email bounced", "formal complaint sent"}


def plain_reason(reason: str) -> str:
    """An audit-log note in the app's own words: real dates, a capital letter, no shorthand."""
    if not reason or reason in _QUIET_REASONS:
        return ""

    def day(match: re.Match[str]) -> str:
        try:
            return format_date(date(*(int(g) for g in match.groups())))
        except ValueError:  # "2026-02-30": not a day, so leave it as it was written
            return match.group(0)

    text = _ISO_DAY.sub(day, reason)
    return text[:1].upper() + text[1:] + ("" if text.endswith((".", "?", "!")) else ".")


@dataclass(frozen=True)
class Step:
    at: datetime
    day: str  # "22 December 2026"
    time: str  # "09:00", in the person's own time zone
    text: str
    detail: str
    who: str
    tone: str  # "good", "waiting", "action", "problem", "accent" or ""
    glyph: str
    message_id: int | None = None
    # The latest email, if it says the letter didn't arrive and carries nothing of ours: anyone
    # could have sent it, so the person is told and nothing else happens.
    doubtful: ReadableMessage | None = None


def _look(entry: Entry) -> tuple[str, str]:
    if entry.message_id and entry.who == "Stealth":
        return "send", "accent"
    if entry.message_id:
        return ("circle-alert", "problem") if "bounced" in entry.text else ("mail-open", "waiting")
    if entry.who == "You":
        return "user", ""
    if "Deleted" in entry.text:
        return "circle-check", "good"
    if "Held nothing" in entry.text:
        return "circle-check", ""
    if "failed" in entry.text or "Refused" in entry.text or "didn't arrive" in entry.text:
        return "circle-alert", "problem"
    return "clock", ""


def story(profile: Profile, case: Case) -> list[Step]:
    """A case's history for reading, newest first.

    The audit log records a status change beside the letter or reply that caused it. Shown
    together they say the same thing twice, so a change is left out when something else happened
    in the same minute; a change on its own stays, in plain words.
    """
    happened, letters = events.for_case(profile.conn, case.id), messages(profile, case)
    told = steps(profile, happened, letters, by_form=case.method == "form")
    # An email that says our letter didn't arrive: the one the person is asked about, or else
    # the newest of all, if they haven't been asked about any.
    doubtful = waiting.unsure_bounce(profile.conn, case)
    if (
        doubtful is None
        and letters
        and letters[-1]["kind"] == "unmatched_bounce"
        and not any(event["type"] == waiting.BOUNCE_ANSWERED for event in happened)
    ):
        doubtful = letters[-1]["id"]
    if doubtful is None:
        return told
    return [
        replace(step, doubtful=readable(profile, case, doubtful))
        if step.message_id == doubtful
        else step
        for step in told
    ]


def steps(
    profile: Profile,
    happened: list[dict[str, Any]],
    letters: list[dict[str, Any]],
    *,
    by_form: bool,
) -> list[Step]:
    """`story`, from one case's events and messages: all of them, or all those of some minutes.
    It leaves out `doubtful`, which only the company's own page shows."""
    zone = ZoneInfo(snapshot.of(profile).jurisdiction.tz)
    entries = _entries(happened, letters, by_form=by_form)
    minutes: dict[datetime, int] = {}
    for entry in entries:
        if not entry.text.startswith("Now: "):
            minute = entry.at.replace(second=0, microsecond=0)
            minutes[minute] = minutes.get(minute, 0) + 1
    # "Stealth found their reply" and the reply itself are one step: the reply, with the reading.
    readings = {
        e.at.replace(second=0, microsecond=0): e.detail
        for e in entries
        if e.text == EVENT_TEXT["reply_received"]
    }
    replies = {
        e.at.replace(second=0, microsecond=0)
        for e in entries
        if e.message_id and e.who != "Stealth"
    }
    told = []
    opening, before = EVENT_TEXT["link_opening"], ""
    for entry in entries:
        again, before = entry.text == before == opening, entry.text
        if again:
            continue  # one link, by way of a page or two
        change = entry.text.startswith("Now: ")
        minute = entry.at.replace(second=0, microsecond=0)
        if change and minutes.get(minute):
            continue
        if entry.text == EVENT_TEXT["reply_received"] and minute in replies:
            continue
        if entry.message_id and entry.who != "Stealth" and readings.get(minute):
            entry = Entry(entry.at, entry.text, readings[minute], entry.who, entry.message_id)
        glyph, tone = _look(entry)
        moment = entry.at if entry.at.tzinfo else entry.at.replace(tzinfo=UTC)
        local = moment.astimezone(zone)
        told.append(
            Step(
                at=entry.at,
                day=format_date(local.date()),
                time=f"{local:%H:%M}",
                # A change on its own is said as its new status ("Needs you" alone is a label).
                text=(entry.text.removeprefix("Now: ").replace("Needs you", "This now needs you"))
                if change
                else entry.text,
                detail=plain_reason(entry.detail)
                if not entry.message_id or entry.detail.startswith("Stealth's reading")
                else "",
                who=entry.who,
                tone=tone,
                glyph=glyph,
                message_id=entry.message_id,
            )
        )
    told.reverse()
    return told


JOURNEY = ("Written", "Sent", "Answered", "Settled")
_STAGE = {
    Status.DRAFT: 1,
    Status.QUEUED: 1,
    Status.AWAITING_FORM: 1,
    Status.SENT: 2,
    Status.EXTENDED: 2,
    Status.BOUNCED: 2,
    Status.COMPLAINT_SENT: 2,
    Status.ESCALATED: 2,
    Status.REPLIED: 3,
    Status.ID_REQUESTED: 3,
    Status.NEEDS_YOU: 3,
    Status.REFUSED: 3,
    Status.ICO_READY: 3,
    Status.REMOVED: 4,
    Status.NO_DATA: 4,
    Status.CANT_FIND: 3,
}


def stage(case: Case) -> int:
    """How far along JOURNEY this company is: 1 to 4, or 0 for one that was skipped."""
    return _STAGE.get(case.status, 0)


# What each kind of company in the broker list does, in a sentence.
KINDS: dict[str, tuple[str, str]] = {
    "people-search": (
        "People-search site",
        "Lets anyone look a person up by name and shows addresses, phone numbers and relatives.",
    ),
    "public-records": (
        "Public-records company",
        "Collects records such as the electoral roll, court and company filings, and sells "
        "access to them.",
    ),
    "marketing-list": (
        "Marketing-list seller",
        "Sells lists of names and addresses to companies that send post, email and calls.",
    ),
    "social-scraper": (
        "Contact and profile collector",
        "Gathers work and social profiles, emails and phone numbers, and sells them to sales "
        "teams.",
    ),
    "location-tracking": (
        "Location-data company",
        "Collects where phones go, from apps, and sells that movement data.",
    ),
    "data-aggregator": (
        "Advertising-data company",
        "Builds profiles of interests and behaviour and sells them to advertisers.",
    ),
    "other": ("Data company", "Collects and trades personal data."),
}


FILTERS = {
    "progress": (
        "In progress",
        "Letters and formal complaints waiting to go out, or waiting for an answer.",
    ),
    "needs": (
        "Companies waiting on you",
        "Every company with something for you to do or look at: letters to approve, replies to "
        "read, refusals, missed deadlines and letters that didn't arrive.",
    ),
    "deleted": ("Deleted", "The company says it deleted your data."),
    "held": ("Held nothing", "The company says it held no data about you."),
    "unfound": (
        "Can't find you",
        "The company only knows people by a device ID, so it can't look you up.",
    ),
    "escalated": ("Escalated", "A complaint has been sent or the case is ready to report."),
    "failed": ("Failed", "The letter bounced or the company refused your request."),
}


def request_filter(row: Row) -> str:
    status = row.case.status
    if status == Status.REMOVED:
        return "deleted"
    if status == Status.NO_DATA:
        return "held"
    if status == Status.CANT_FIND:
        return "unfound"
    if status in (Status.COMPLAINT_SENT, Status.ICO_READY, Status.ESCALATED):
        return "escalated"
    if status in (Status.BOUNCED, Status.REFUSED):
        return "failed"
    if row.info.group in ("approve", "you"):
        return "needs"
    return "" if status == Status.SKIPPED else "progress"


def in_progress(row: Row) -> bool:
    """The one meaning of "In progress", wherever it's counted or listed: with Stealth or the
    company, not the person. A formal complaint that has gone, or is about to, is in progress
    and under Escalated or Failed as well: both are true of it.
    """
    return row.info.group == "progress"


def needs_you(row: Row) -> bool:
    """Waiting on the person. This counts companies; the sidebar's "Needs you" counts things to
    do (`tasks.count`), so the two have different names and can differ.

    A refusal or a bounced letter is under Failed as well: both are true of it.
    """
    return row.info.group in ("approve", "you", "problem")


# The filters whose companies can be under another one too.
SHARED: dict[str, Callable[[Row], bool]] = {"progress": in_progress, "needs": needs_you}


@dataclass(frozen=True)
class RequestRow:
    row: Row
    filter: str
    updated: datetime | None
    updated_day: str
    last: str


def _matches(case: Case, query: str) -> bool:
    return query in case.broker_name.casefold() or query in case.broker_domain.casefold()


def requests(
    profile: Profile, *, show: str = "", group: str = "", q: str = "", sort: str = "updated"
) -> list[RequestRow]:
    from stealth_app import newest

    query = q.strip().casefold()
    snap = snapshot.of(profile)
    chosen = []
    for row in rows(snap):
        key = request_filter(row)
        if show in SHARED:
            if not SHARED[show](row):
                continue
        elif show in FILTERS:
            if key != show:
                continue
        elif group in GROUPS and row.info.group != group:
            continue
        if query and not _matches(row.case, query) and query not in row.case.ref.casefold():
            continue
        chosen.append((row, key))

    result = []
    last = newest.last_steps(snap, [row.case for row, _key in chosen])
    for row, key in chosen:
        if step := last.get(row.case.id):
            result.append(RequestRow(row, key, step.at, step.day, step.text))
        else:
            result.append(RequestRow(row, key, None, "", ""))

    if sort == "company":
        result.sort(key=lambda r: r.row.case.broker_name.casefold())
    elif sort == "status":
        result.sort(key=lambda r: (r.row.info.label.casefold(), r.row.case.broker_name.casefold()))
    elif sort == "due":
        result.sort(key=lambda r: (r.row.case.reply_by is None, r.row.case.reply_by or date.max))
    else:
        result.sort(key=lambda r: (r.updated is not None, r.updated), reverse=True)
    return result


def request_counts(profile: Profile) -> dict[str, int]:
    counts = dict.fromkeys(FILTERS, 0)
    counts[""] = 0
    for row in rows(profile):
        counts[""] += 1
        if (key := request_filter(row)) and key not in SHARED:
            counts[key] += 1
        for key, belongs in SHARED.items():
            counts[key] += belongs(row)
    return counts


@dataclass(frozen=True)
class BrokerRow:
    row: Row
    kind: str
    risk: insights.Risk
    record: insights.Record


def brokers(profile: Profile, *, risk: str = "", q: str = "") -> list[BrokerRow]:
    from stealth_app import insights

    query = q.strip().casefold()
    snap = snapshot.of(profile)
    result = []
    for row in rows(snap):
        case = row.case
        rating = insights.risk(case.category)
        if risk and rating.level.lower() != risk:
            continue
        if query and not _matches(case, query):
            continue
        kind = KINDS.get(case.category, KINDS["other"])[0]
        result.append(BrokerRow(row, kind, rating, insights.record(snap, case)))
    return sorted(result, key=lambda b: b.row.case.broker_name.casefold())
