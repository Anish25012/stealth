"""Autopilot's follow-up letters: answering what a company asked, or chasing a vague answer.

Only on Autopilot, only for a reply that provably answers our letter (threaded, or quoting the
case reference), and at most once per request round: if the company comes back again, the person
decides. The kinds:

- **ID pushback** (`id`): they asked you to prove who you are, without naming documents. The reply
  is the Article 12(6) letter: an erasure from your own address rarely needs ID, and you don't
  consent to sending documents. If they name documents (passport, driving licence, a bill, a
  photo of ID), it goes to the person instead: only they decide whether to send any.
- **More details** (`info`): they asked which details to search for. The reply gives the same
  minimum details the first letter used for that kind of company, and nothing more.
- **Chase** (`chase`): they only confirmed an opt-out or unsubscribe, not an erasure. The reply
  asks them to confirm the full erasure. Their original deadline doesn't move.
- **Form** (`form`): they pointed to a web form or privacy portal. The reply says an email request
  is valid and asks them to act on it; the deadline doesn't move. Not for people-search sites,
  whose removal forms the person fills in, as with 192.com.
- **Relationship** (`relationship`): they asked how the person knows them. The reply says there's
  no relationship the person knows of, and asks them to search everything, data from partners
  included, using the first letter's details. The deadline doesn't move.
- **Phone** (`phone`): they asked for the phone number with its country code. The reply gives it
  in international form, and only where the first letter already carried the phone number.

The form, relationship and phone answers are UK letters for now; elsewhere these replies go to
the person.

Nothing here ever sends an ID document, or any detail the person hasn't given Stealth.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from stealth import autopilot
from stealth.cases.engine import details_for, jurisdiction_of, sent_today
from stealth.cases.state import Case, Status, all_cases, get_case
from stealth.core import clock
from stealth.core.errors import MailSendError, StealthError
from stealth.db import events
from stealth.inbox import classifier, responses
from stealth.inbox.responses import Reading
from stealth.mail.base import Transport
from stealth.profiles.store import Profile

REASONS = {
    "id": "they asked you to prove who you are; Stealth explained why that isn't needed",
    "info": "they asked for more details; Stealth sent the ones your first letter used",
    "chase": "they only confirmed an opt-out; Stealth asked them to confirm the erasure",
    "form": "they pointed to a web form; Stealth told them an email request is valid",
    "relationship": "they asked how you know them; Stealth said you don't, and to search it all",
    "phone": "they asked for your number with its country code; Stealth sent it",
}
NEW_KINDS = ("form", "relationship", "phone")
PEOPLE_SEARCH = "people-search"
VAGUE_ONLY = {classifier.REMOVED, classifier.ACKNOWLEDGED, classifier.AUTO_REPLY}


@dataclass(frozen=True)
class FollowUp:
    case: Case
    kind: str  # id, info, chase, form, relationship or phone
    reading: Reading


def vague(reading: Reading) -> bool:
    """An answer that only stops marketing: "removed", but weakly, and nothing else in it."""
    return (
        reading.kind == classifier.REMOVED
        and not reading.confident
        and bool(reading.scores)
        and set(reading.scores) <= VAGUE_ONLY
    )


def _already(profile: Profile, case: Case, kind: str) -> bool:
    """Autopilot has followed up once this round: a second time is the person's call.

    Giving the phone number counts on its own: it answers a different question.
    """
    for event in events.for_case(profile.conn, case.id):
        payload = event["payload"]
        if (
            event["type"] != autopilot.EVENT
            or payload.get("what") not in ("response", "chase")
            or payload.get("round") != case.round
        ):
            continue
        if (payload.get("asked") != "phone") == (kind != "phone"):
            return True
        if (
            kind == "phone"
            and payload.get("asked") == "info"
            and _details_give_phone(profile, case)
        ):
            return True  # the details already sent this round gave the number
    return False


def _details_give_phone(profile: Profile, case: Case) -> bool:
    """Whether the "here are my details" answer to this company includes the phone number."""
    return "phone" in details_for(profile, case) and bool(profile.person().phones)


def _kind(case: Case, reading: Reading, today_overdue: bool) -> str | None:
    if case.status is Status.ID_REQUESTED and reading.kind == classifier.ID_REQUESTED:
        return None if reading.documents else "id"
    if case.status is not Status.REPLIED:
        return None
    if reading.kind == classifier.INFO_REQUESTED and reading.confident:
        return "info"
    if today_overdue:
        return None  # once the deadline has passed, a person reads it before any complaint
    if vague(reading):
        return "chase"
    if reading.kind == classifier.FORM_REQUIRED and case.category != PEOPLE_SEARCH:
        return "form"
    if reading.kind == classifier.RELATIONSHIP and reading.confident:
        return "relationship"
    return None


def _phone(profile: Profile, case: Case, reading: Reading) -> bool:
    """They asked for the number with its country code, and named no document to go with it."""
    return (
        reading.phone_format
        and not reading.documents
        and case.status in (Status.REPLIED, Status.NO_DATA, Status.REMOVED, Status.SENT)
        and responses.after_latest_request(profile, case, reading)  # not last round's question
        and responses.phone_allowed(profile, case)
    )


def due(profile: Profile) -> list[FollowUp]:
    """The follow-ups Autopilot would send now. Empty when Autopilot is off."""
    if not autopilot.is_on(profile.settings()):
        return []
    today = clock.local_date(jurisdiction_of(profile).tz)
    found = []
    for case in all_cases(profile.conn):
        if not case.contact or not case.last_request_on:
            continue
        reading = responses.latest_reading(profile, case)
        if reading is None or not reading.proven:
            continue
        overdue = case.deadline_on is not None and today > case.deadline_on
        kind = _kind(case, reading, overdue)
        if kind in NEW_KINDS and not responses.can_follow_up(profile, kind):
            kind = None
        if kind and not _already(profile, case, kind):
            found.append(FollowUp(case, kind, reading))
        if (
            _phone(profile, case, reading)
            and not (kind == "info" and _details_give_phone(profile, case))  # one answer, not two
            and responses.can_follow_up(profile, "phone")
            and not _already(profile, case, "phone")
        ):
            found.append(FollowUp(case, "phone", reading))
    return found


# This many refusals one after another and a check stops answering: it is probably the mail
# provider saying "too much today" (which reads the same as a bad address), not the companies.
REFUSALS_IN_A_ROW = 3


def send_due(
    profile: Profile, transport: Transport, sleep: Callable[[float], None]
) -> tuple[list[str], list[str]]:
    """Send what's due. Returns (companies followed up, companies where sending failed)."""
    sent: list[str] = []
    failed: list[str] = []
    settings = profile.settings()
    delay = settings.send_delay_seconds
    today = clock.local_date(jurisdiction_of(profile).tz)

    def last_chance(item: FollowUp) -> date:
        """The day after which this answer is no longer sent, for putting the nearest first."""
        deadline = item.case.deadline_on
        if deadline is None or (item.kind == "phone" and deadline < today):
            return date.max  # still sent after the deadline: it can wait a day
        return deadline

    # "Emails a day, at most" covers these too. What doesn't fit stays due and goes on a later
    # day, unless its company's deadline passes first: after that a person reads the reply
    # instead (`_kind`). So the nearest deadline goes first, and the one held back is the one
    # with time to spare. Sorting keeps a company's two answers in their order.
    room = max(0, settings.daily_send_limit - sent_today(profile, jurisdiction_of(profile)))
    used = refused = 0
    for number, item in enumerate(sorted(due(profile), key=last_chance)):
        if used >= room or refused >= REFUSALS_IN_A_ROW:
            break
        if number:
            sleep(delay)
        round_ = item.case.round
        try:
            if item.kind == "chase":
                case = responses.send_chase(profile, item.case, transport, actor=autopilot.ACTOR)
            elif item.kind in NEW_KINDS:
                current = get_case(profile.conn, item.case.id)  # a phone answer may follow another
                case = responses.send_follow_up(
                    profile, current, item.kind, transport, actor=autopilot.ACTOR
                )
            else:
                case = responses.send_response(profile, item.case, transport, actor=autopilot.ACTOR)
        except MailSendError:
            # Refused outright, so nothing left the mailbox and none of the day's room is used:
            # a company whose address fails every day doesn't keep the others waiting.
            refused += 1
            failed.append(item.case.broker_name)
            continue
        except StealthError:
            # The server couldn't be reached, the sign-in failed, or the line dropped part-way.
            # The email may have gone, and the next would fail the same way: this one counts.
            used += 1
            failed.append(item.case.broker_name)
            continue
        used, refused = used + 1, 0
        what = "chase" if item.kind == "chase" else "response"
        autopilot.record(profile, case, what, REASONS[item.kind], round=round_, asked=item.kind)
        sent.append(case.broker_name)
    return sent, failed
