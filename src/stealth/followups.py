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

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from functools import partial

from stealth import autopilot
from stealth.cases import deliveries, waiting
from stealth.cases.engine import details_for, jurisdiction_of, sent_today
from stealth.cases.fence import keep_to
from stealth.cases.state import Case, Status, all_cases, get_case
from stealth.core import clock
from stealth.core.errors import MayHaveGoneError, StealthError
from stealth.core.watch import SEND_SECONDS, Stopped, Watch
from stealth.db import events
from stealth.inbox import classifier, parsing, responses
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
        # "We have deleted your data", put in doubt by something else in the reply, is not
        # this: it is for the person to read, never for a chase. The reader says which it is,
        # from the whole reply; a reply read before it said so is the person's too.
        and reading.marketing_only
    )


def _already(profile: Profile, case: Case, kind: str) -> bool:
    """Autopilot has followed up once this round: a second time is the person's call.

    Giving the phone number counts on its own: it answers a different question. One that may have
    gone counts too, even if nobody ever said whether it did.
    """
    for event in events.for_case(profile.conn, case.id):
        payload = event["payload"]
        if payload.get("round") != case.round:
            continue
        if event["type"] == deliveries.UNSETTLED and payload.get("by") == autopilot.ACTOR:
            asked = payload.get("what")
            if asked in (deliveries.REQUEST, deliveries.COMPLAINT):
                continue
        elif event["type"] == autopilot.EVENT and payload.get("what") in ("response", "chase"):
            asked = payload.get("asked")
        else:
            continue
        if (asked != "phone") == (kind != "phone"):
            return True
        if kind == "phone" and asked == "info" and _details_give_phone(profile, case):
            return True  # the details already sent this round gave the number
    return False


def file_repeat(profile: Profile, case: Case, reading: classifier.Classification) -> bool:
    """Keep waiting only for the first identical question after our answer."""
    asked = {
        classifier.RELATIONSHIP: "relationship",
        classifier.INFO_REQUESTED: "info",
        classifier.FORM_REQUIRED: "form",
    }.get(reading.kind)
    if (
        not asked
        or not reading.confident
        or not reading.quote
        or reading.documents
        or case.status not in (Status.SENT, Status.EXTENDED)
        or not autopilot.is_on(profile.settings())
        or not _already(profile, case, asked)
    ):
        return False

    def normalise(text: str) -> str:
        return " ".join(text.casefold().replace("\u2019", "'").split())

    replies = 0
    for event in reversed(events.for_case(profile.conn, case.id)):
        if event["type"] == "reply_received":
            replies += 1  # includes the reply just filed
        payload = event["payload"]
        if (
            event["type"] == autopilot.EVENT
            and payload.get("what") == "response"
            and payload.get("round") == case.round
            and payload.get("asked") == asked
        ):
            if replies != 1:
                return False
            # The previous inbound reply was the one we answered, even for older events
            # that only recorded the type of letter sent.
            rows = profile.conn.execute(
                "SELECT path, classification FROM message WHERE case_id = ? "
                "AND direction = 'in' AND kind = 'reply' ORDER BY id DESC LIMIT 2",
                (case.id,),
            ).fetchall()
            row = rows[1] if len(rows) == 2 else None
            if not row or not row["classification"]:
                return False
            # The same question with something new beside it ("...we have closed your
            # request") is a new reply: only one that says the same throughout is filed.
            if not _say_the_same(profile, rows[0]["path"], row["path"]):
                return False
            previous = json.loads(row["classification"])
            if previous.get("kind") != reading.kind or normalise(
                previous.get("quote", "")
            ) != normalise(reading.quote):
                return False
            events.append(
                profile.conn,
                autopilot.EVENT,
                case_id=case.id,
                actor=autopilot.ACTOR,
                what="Filed a repeated question",
                round=case.round,
                reason="asked the same thing again; Stealth has already answered",
            )
            return True
    return False


def _say_the_same(profile: Profile, one: str | None, other: str | None) -> bool:
    """Whether two stored replies say the same in their own words. Any doubt is a no."""
    from stealth.inbox.processor import _body_text  # it imports this module

    said = []
    for path in (one, other):
        if not path:
            return False
        try:
            raw = (profile.folder / path).read_bytes()
        except OSError:
            return False
        try:
            message = parsing.parse(raw)
            words = classifier.own_words(_body_text(message)[: classifier.MAX_HTML], strict=True)
        except Exception:  # an email nobody can read says nothing for certain
            return False
        said.append(" ".join(words.casefold().split()))
    return bool(said[0]) and said[0] == said[1]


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
    if vague(reading) or (reading.confident and reading.kind == classifier.OPT_OUT_ONLY):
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
    going = {d.case_id for d in deliveries.under_way(profile.conn)}  # or may have gone
    for case in all_cases(profile.conn):
        if not case.contact or not case.last_request_on or case.id in going:
            continue
        try:
            found += _due_for(profile, case, today)
        except Exception as exc:  # the reply stays with the person
            keep_to(exc, "what to answer a company couldn't be worked out")
    return found


def _due_for(profile: Profile, case: Case, today: date) -> list[FollowUp]:
    if waiting.unsure_bounce(profile.conn, case) is not None:
        return []  # the letter may never have arrived
    reading = responses.latest_reading(profile, case)
    if reading is None or not reading.origin.counts:
        return []
    if reading.notice:
        return []  # it may be a mail system's notice: the person reads it, Stealth answers nothing
    found = []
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


def _last_chance(item: FollowUp) -> date:
    """The last day this answer can still go, for putting the nearest first.

    Most answers go only while the company's reply is waiting to be dealt with ("replied"): at
    the first check after the deadline, it goes to a person instead. Two kinds can wait. An
    answer to an ID request: that case has no deadline while it waits. And a phone number for
    a case in any other status: the number is still sent after the deadline."""
    deadline = item.case.deadline_on
    waits = item.kind == "phone" and item.case.status is not Status.REPLIED
    if deadline is None or waits:
        return date.max
    return deadline


def send_due(
    profile: Profile,
    transport: Transport,
    sleep: Callable[[float], None],
    watch: Watch | None = None,
    leave: Callable[[Case], bool] = lambda _case: False,
) -> tuple[list[str], list[str]]:
    """Send what's due, but not to companies to `leave`. Returns (companies followed up,
    companies where sending failed)."""
    watch = watch or Watch(sleep)
    sent: list[str] = []
    failed: list[str] = []
    settings = profile.settings()
    delay = settings.send_delay_seconds
    # "Emails a day, at most" covers these too. What doesn't fit stays due and goes on a later
    # day, unless its last chance passes first: so the nearest goes first, and the one held
    # back is the one with time to spare. Sorting keeps a company's two answers in their order.
    #
    # Every try uses one of the day's places, whether or not it goes. A refusal can leave a
    # copy in the person's own mailbox, a dropped line can mean the email went, and a server
    # that is down fails them all alike: so a check never tries more than the day has room for.
    room = max(0, settings.daily_send_limit - sent_today(profile, jurisdiction_of(profile)))
    planned = [item for item in sorted(due(profile), key=_last_chance) if not leave(item.case)]
    planned = planned[:room]

    def has_room() -> bool:
        used = sent_today(profile, jurisdiction_of(profile)) + len(failed)
        return used < profile.settings().daily_send_limit

    for number, listed in enumerate(planned):
        watch.progress(number, len(planned), delay + SEND_SECONDS)
        if not watch.next_email(delay):
            break
        # The person may have dealt with it meanwhile: only what is due now, as it stands now.
        item = next(
            (f for f in due(profile) if (f.case.id, f.kind) == (listed.case.id, listed.kind)), None
        )
        if item is None:
            continue
        if not has_room():
            break
        watch.sent()

        def also(case: Case, item: FollowUp = item) -> None:
            note(profile, case, item.kind, item.reading, round_=item.case.round)

        send: Callable[..., Case]
        if item.kind == "chase":
            send = responses.send_chase
        elif item.kind in NEW_KINDS:
            send = partial(responses.send_follow_up, kind=item.kind)
        else:
            send = responses.send_response
        current = get_case(profile.conn, item.case.id)  # a phone answer may follow another
        try:
            send(
                profile,
                current,
                transport=transport,
                actor=autopilot.ACTOR,
                also=also,
                may_go=lambda: (
                    watch.carry_on()
                    and not watch.autopilot_off()
                    and autopilot.is_on(profile.settings())
                ),
                room=has_room,
            )
        except Stopped:
            raise
        except (deliveries.AlreadyGoingError, deliveries.CalledOffError):
            continue  # somebody else got to it first, or Autopilot is off since the last look
        except deliveries.DayFullError:
            break
        except MayHaveGoneError:
            # Counted by its note, and the person is asked. Whatever is wrong with the line would
            # only make the same question of the next company: it goes at the next check.
            watch.in_doubt = True
            break
        except StealthError:
            failed.append(item.case.broker_name)
            continue
        except Exception as exc:
            keep_to(exc, "an answer to a company couldn't be written")
            failed.append(item.case.broker_name)
            continue
        sent.append(item.case.broker_name)
    return sent, failed


def note(profile: Profile, case: Case, kind: str, reading: Reading | None, *, round_: int) -> None:
    """Autopilot's record of a follow-up that has gone, which is also what stops a second one."""
    reason = REASONS[kind]
    if kind == "chase" and reading is not None and reading.kind == classifier.OPT_OUT_ONLY:
        reason = "they only listed opt-out choices so Stealth asked them to confirm erasure"
    what = "chase" if kind == "chase" else "response"
    autopilot.record(profile, case, what, reason, round=round_, asked=kind)
