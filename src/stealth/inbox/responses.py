"""Answering a company that asked for ID or more details, so the person doesn't have to write it.

When a company asks for proof of identity, the drafted reply explains Article 12(6): they may ask
only for what's necessary, and a passport copy is rarely that for an erasure. When they ask for
more details, it gives the details from the profile, the same ones the first letter used. Nothing is
sent until the person has read the draft and pressed Send; sending restarts the company's clock.
"""

from __future__ import annotations

import email
import email.policy
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from email.message import EmailMessage
from typing import Any

from stealth.cases import deadlines, waiting
from stealth.cases.engine import (
    MayGo,
    _account,
    _clock_restarted,
    apply_outcome,
    details_for,
    jurisdiction_of,
    send_once,
)
from stealth.cases.state import TRANSITIONS, Case, Status, find_case, transition
from stealth.core import clock
from stealth.core.errors import ProfileError
from stealth.db import events
from stealth.inbox import classifier
from stealth.inbox.sender import Origin
from stealth.mail.base import Transport, compose, thread_under
from stealth.profiles.store import Profile
from stealth.templates.render import (
    format_date,
    has_letter,
    identity_context,
    international,
    render,
)

ASKS = {classifier.ID_REQUESTED: "id", classifier.INFO_REQUESTED: "info"}


@dataclass(frozen=True)
class Reading:
    """Stealth's reading of a stored reply."""

    kind: str
    confident: bool
    quote: str
    urls: tuple[str, ...]
    message_id: int
    rfc_message_id: str | None
    scores: dict[str, float] = field(default_factory=dict)
    documents: bool = True  # unknown (stored before this was kept) counts as "asks for documents"
    origin: Origin = field(default_factory=Origin)  # who sent it, and how sure that is
    phone_format: bool = False  # they asked for the phone number with its country code
    addresses: tuple[str, ...] = ()  # email addresses in their own words
    # Those given where the reply says who controls the data. Empty for a reply read before
    # this was kept: `stealth reread` fills it in.
    controllers: tuple[str, ...] = ()

    expects_link: bool = False
    marketing_only: bool = False  # a reply read before this was kept goes to the person
    unreadable: bool = False
    cut: bool = False
    notice: bool = False  # from an address mail systems write from

    @property
    def only_marketing(self) -> bool:
        """ "Removed", but what decided it only stops marketing emails: never called a deletion.
        Goes by the sentence itself too, for a reply read before `marketing_only` was kept."""
        return (
            self.kind == classifier.REMOVED
            and not self.confident
            and (
                self.marketing_only
                or self.scores.get(self.kind, classifier.STRONG) < classifier.STRONG
                or classifier.list_only(self.quote.lower())
            )
        )

    @property
    def label(self) -> str:
        if self.only_marketing:
            return classifier.MARKETING_STOPPED
        return classifier.LABELS.get(self.kind, classifier.LABELS[classifier.UNKNOWN])


def latest_reading(profile: Profile, case: Case) -> Reading | None:
    row = profile.conn.execute(
        "SELECT id, rfc_message_id, classification FROM message "
        "WHERE case_id = ? AND direction = 'in' AND kind = 'reply' "
        "ORDER BY occurred_at DESC, id DESC LIMIT 1",
        (case.id,),
    ).fetchone()
    return reading_of(row) if row is not None and row["classification"] else None


class LatestReplies:
    """What `latest_reading` says for every case, with one query for all of them."""

    def __init__(self, profile: Profile) -> None:
        rows = profile.conn.execute(
            "SELECT case_id, id, rfc_message_id, classification FROM ("
            "SELECT case_id, id, rfc_message_id, classification, ROW_NUMBER() OVER "
            "(PARTITION BY case_id ORDER BY occurred_at DESC, id DESC) AS place FROM message "
            "WHERE case_id IS NOT NULL AND direction = 'in' AND kind = 'reply') WHERE place = 1"
        )
        self._rows = {row["case_id"]: row for row in rows}
        self._read: dict[int, Reading | None] = {}

    def reading(self, case: Case) -> Reading | None:
        if case.id not in self._read:
            row = self._rows.get(case.id)
            self._read[case.id] = (
                reading_of(row) if row is not None and row["classification"] else None
            )
        return self._read[case.id]


# `mail`: what has been read for many cases at once, by a caller that asks about them all.


def message_to_read(profile: Profile, case: Case, mail: waiting.Mail | None = None) -> int | None:
    """The reply to put in front of the person: the newest that nobody has dealt with, or, when
    none is waiting, the newest. None if the case is theirs because nobody answered in time."""
    unread = waiting.replies(profile.conn, case, mail)
    if unread:
        return unread[-1].message_id
    if waiting.silent(profile.conn, case, mail):
        return None
    if mail is not None and case in mail:
        key = lambda row: (row["occurred_at"], row["id"])  # noqa: E731
        rows = sorted(mail.replies[case.id], key=key, reverse=True)
    else:
        rows = profile.conn.execute(
            "SELECT id, rfc_message_id, classification FROM message "
            "WHERE case_id = ? AND direction = 'in' AND kind = 'reply' "
            "ORDER BY occurred_at DESC, id DESC",
            (case.id,),
        ).fetchall()
    if case.status is Status.ID_REQUESTED:  # what they asked for, not a link that came later
        for row in rows:
            if row["classification"] and reading_of(row).kind in ASKS:
                return int(row["id"])
    return int(rows[0]["id"]) if rows else None


def question(profile: Profile, case: Case, mail: waiting.Mail | None = None) -> str:
    """Which reply a page asks the person about, and where the request stood: its buttons carry
    this, so an answer from an old page can't be taken for one about something newer."""
    asked = message_to_read(profile, case, mail) or 0
    if asked and not waiting.replies(profile.conn, case, mail):
        # Nothing waits, so nothing is asked about an email that was only filed: one that comes
        # while the page is open doesn't change what the page asks.
        asked = _newest_not_filed(profile, case, mail)
    return f"{profile.id}.{case.round}.{case.status.value}.{asked}"


def _newest_not_filed(profile: Profile, case: Case, mail: waiting.Mail | None) -> int:
    emails = waiting.emails(profile.conn, case, mail)
    return max((email.message_id for email in emails if not email.files_itself), default=0)


def reading_to_show(
    profile: Profile, case: Case, mail: waiting.Mail | None = None
) -> Reading | None:
    """The reading of `message_to_read`."""
    return _reading(profile, case, message_to_read(profile, case, mail), mail)


def link_to_confirm(
    profile: Profile, case: Case, mail: waiting.Mail | None = None
) -> Reading | None:
    """The newest "click to confirm" email that nobody has dealt with."""
    links = [email for email in waiting.replies(profile.conn, case, mail) if email.link]
    return _reading(profile, case, links[-1].message_id, mail) if links else None


def reading_of_message(profile: Profile, message_id: int) -> Reading | None:
    return readings_of_messages(profile, [message_id]).get(message_id)


def readings_of_messages(profile: Profile, message_ids: list[int]) -> dict[int, Reading | None]:
    """The reading kept with each of these messages, with one query for all of them."""
    rows = profile.conn.execute(
        "SELECT id, rfc_message_id, classification FROM message "
        "WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(message_ids),),
    )
    return {row["id"]: reading_of(row) if row["classification"] else None for row in rows}


def _reading(
    profile: Profile, case: Case, message_id: int | None, mail: waiting.Mail | None
) -> Reading | None:
    if message_id is None:
        return None
    if mail is not None and case in mail:
        row = next(row for row in mail.replies[case.id] if row["id"] == message_id)
        return reading_of(row) if row["classification"] else None
    return reading_of_message(profile, message_id)


def reading_of(row: Any) -> Reading:
    """The reading kept with a stored reply."""
    data = json.loads(row["classification"])
    quote = str(data.get("quote", ""))
    kind, confident = classifier.kind_kept(
        str(data.get("kind", classifier.UNKNOWN)), bool(data.get("confident")), quote
    )
    return Reading(
        kind=kind,
        confident=confident,
        quote=quote,
        urls=tuple(data.get("urls", ())),
        message_id=row["id"],
        rfc_message_id=row["rfc_message_id"],
        scores={str(k): float(v) for k, v in data.get("scores", {}).items()},
        documents=bool(data.get("documents", True)),
        origin=Origin.of(data),
        expects_link=bool(data.get("expects_link", False)),
        marketing_only=bool(data.get("marketing_only", False)),
        unreadable=bool(data.get("unreadable", False)),
        cut=bool(data.get("cut", False)),
        notice=bool(data.get("notice", False)),
        phone_format=bool(data.get("phone_format", False)),
        addresses=tuple(str(a) for a in data.get("addresses", ())),
        controllers=tuple(str(a) for a in data.get("controllers", ())),
    )


def what_they_asked(profile: Profile, case: Case) -> str | None:
    """ "id" or "info" when a drafted answer fits this case right now, otherwise None."""
    if not case.contact or not case.last_request_on:
        return None
    reading = reading_to_show(profile, case)
    if reading and reading.kind in ASKS and case.status in (Status.REPLIED, Status.ID_REQUESTED):
        return ASKS[reading.kind]
    if case.status is Status.ID_REQUESTED:
        return "id"
    return None


def response_message(profile: Profile, case: Case, asked: str) -> EmailMessage:
    """The answer to "prove who you are" (`id`) or "send more details" (`info`), or a chase
    (`chase`) when their reply didn't confirm the erasure. A chase keeps the original deadline."""
    person, account, jurisdiction = profile.person(), _account(profile), jurisdiction_of(profile)
    assert case.contact and case.last_request_on
    today = clock.local_date(jurisdiction.tz)
    if asked == "chase":
        assert case.reply_by
        deadline = case.reply_by
    else:
        deadline = deadlines.response_deadline(today, jurisdiction)
    letter = render(
        jurisdiction,
        "chase" if asked == "chase" else "response",
        ref=case.ref,
        asked=asked,
        request_date=format_date(case.last_request_on),
        deadline=format_date(deadline),
        more_time=case.has_more_time,
        **identity_context(
            person, account, extended=case.tier == "extended", details=details_for(profile, case)
        ),
    )
    message = compose(letter, account.address, case.contact)
    reading = reading_to_show(profile, case)
    thread_under(message, reading.rfc_message_id if reading else None)
    return message


Also = Callable[[Case], None]  # something more to note in the step that records it went


def _then(moved: Case, also: Also | None) -> Case:
    if also is not None:
        also(moved)
    return moved


def send_response(
    profile: Profile,
    case: Case,
    transport: Transport,
    *,
    actor: str = "you",
    also: Also | None = None,
    may_go: MayGo | None = None,
    room: Callable[[], bool] | None = None,
) -> Case:
    case = find_case(profile.conn, case.broker_id)  # as it stands now: never answer twice
    asked = what_they_asked(profile, case)
    if asked is None:
        raise ProfileError(f"{case.broker_name} hasn't asked for anything Stealth can answer.")
    message = response_message(profile, case, asked)
    return send_once(
        profile,
        case,
        message,
        transport,
        kind="response",
        what=asked,
        actor=actor,
        went=lambda now: _then(answered(profile, now, asked, actor=actor), also),
        may_go=may_go,
        room=room,
    )


def answered(
    profile: Profile, case: Case, asked: str, *, actor: str, on: date | None = None
) -> Case:
    """The answer to what they asked has gone, today or `on` an earlier day: their clock
    starts again from then."""
    if case.status is not Status.ID_REQUESTED and Status.ID_REQUESTED in TRANSITIONS[case.status]:
        case = apply_outcome(
            profile, case, "id_requested", actor=actor, reason="they asked for details"
        )
    what = "proof of identity" if asked == "id" else "more details"
    who = "you" if actor == "you" else "Autopilot"
    return _clock_restarted(
        profile,
        case,
        jurisdiction_of(profile),
        reason=f"{who} answered their request for {what}",
        actor=actor,
        on=on,
    )


def send_chase(
    profile: Profile,
    case: Case,
    transport: Transport,
    *,
    actor: str,
    also: Also | None = None,
    may_go: MayGo | None = None,
    room: Callable[[], bool] | None = None,
) -> Case:
    """Ask a company whose reply was vague to confirm the erasure. Their deadline doesn't move."""
    case = find_case(profile.conn, case.broker_id)  # as it stands now: never chase twice
    if case.status is not Status.REPLIED or not case.deadline_on:
        raise ProfileError(f"{case.broker_name} has no reply to chase.")
    message = response_message(profile, case, "chase")
    return send_once(
        profile,
        case,
        message,
        transport,
        kind="chase",
        what="chase",
        actor=actor,
        went=lambda now: _then(followed_up(profile, now, "chase", actor=actor), also),
        may_go=may_go,
        room=room,
    )


# What the history says once each kind has gone. "phone" leaves the case where it is.
FOLLOWED_UP = {
    "chase": "asked them to confirm the erasure",
    "form": "told them an email request is valid",
    "relationship": "told them you know of no relationship, and asked them to search everything",
}


PHONE_GIVEN = "phone_given"


def _phone_given(profile: Profile, case: Case) -> bool:
    """Whether they've been given the phone number since the latest request."""
    return any(
        e["type"] == PHONE_GIVEN and e["payload"].get("round") == case.round
        for e in events.for_case(profile.conn, case.id)
    )


def followed_up(profile: Profile, case: Case, kind: str, *, actor: str) -> Case:
    """An answer that doesn't restart their clock has gone: back to waiting for a reply."""
    if kind == "phone":
        events.append(profile.conn, PHONE_GIVEN, case_id=case.id, actor=actor, round=case.round)
        return case
    if Status.SENT not in TRANSITIONS[case.status]:
        return case
    due = f", reply still due {case.reply_by.isoformat()}" if case.reply_by else ""
    return transition(
        profile.conn, case, Status.SENT, actor=actor, reason=f"{FOLLOWED_UP[kind]}{due}"
    )


# Autopilot's other answers ------------------------------------------------------------------

# The letter each kind of answer uses. None of them restarts the company's clock.
FOLLOW_UP_LETTERS = {
    "form": "form_reply",  # "use our form": an email request is valid, deadline unchanged
    "relationship": "relationship",  # "how do you know us?": I don't; search everything
    "phone": "phone_number",  # "send your number with its country code": here it is
}


def can_follow_up(profile: Profile, kind: str) -> bool:
    """Whether this person's letters include this answer. Some are UK-only for now."""
    return has_letter(jurisdiction_of(profile), FOLLOW_UP_LETTERS[kind])


def phones_given(profile: Profile, case: Case) -> list[str]:
    """The phone numbers the latest request letter to this company gave, as written there."""
    row = profile.conn.execute(
        "SELECT path FROM message WHERE case_id = ? AND direction = 'out' AND kind = 'request' "
        "ORDER BY occurred_at DESC, id DESC LIMIT 1",
        (case.id,),
    ).fetchone()
    if row is None:
        return []
    path = profile.folder / row["path"]
    if not path.exists():
        return []
    letter = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    body = letter.get_body(preferencelist=("plain",))
    if body is None:
        return []
    lines = str(body.get_content()).splitlines()
    return [line[len("Phone: ") :].strip() for line in lines if line.startswith("Phone: ")]


def _same_number(phone: str) -> str:
    """A number without its spacing, for comparing. Anything else in it (an extension) stays,
    so "...0958 ext 12" is never taken for "...095812"."""
    return re.sub(r"[\s().-]", "", phone).lower()


def phones_to_give(profile: Profile, case: Case) -> list[str]:
    """The person's numbers, in international form, that the letter already gave this company.
    A number added to the profile since then was never theirs to have, so it isn't here."""
    person = profile.person()
    if case.tier == "extended":
        return []
    given = {_same_number(phone) for phone in phones_given(profile, case)}
    numbers = [international(phone, person.country) for phone in person.phones]
    return [number for number in numbers if _same_number(number) in given]


def phone_allowed(profile: Profile, case: Case) -> bool:
    """The letter Stealth sent them already gave the phone number: only then does it answer
    "send your number with the country code"."""
    return bool(phones_to_give(profile, case))


def after_latest_request(profile: Profile, case: Case, reading: Reading) -> bool:
    """Whether this reply came after the latest request letter. A reply from an earlier round
    isn't a question about this one."""
    row = profile.conn.execute(
        "SELECT MAX(id) AS id FROM message "
        "WHERE case_id = ? AND direction = 'out' AND kind = 'request'",
        (case.id,),
    ).fetchone()
    return row is None or row["id"] is None or reading.message_id > row["id"]


def follow_up_message(profile: Profile, case: Case, kind: str) -> EmailMessage:
    person, account, jurisdiction = profile.person(), _account(profile), jurisdiction_of(profile)
    assert case.contact and case.last_request_on
    details = details_for(profile, case)
    if kind == "phone":
        details = details | {"phone"}  # only reached when their first letter already had it
    context = identity_context(person, account, extended=case.tier == "extended", details=details)
    if kind == "phone":
        # Only the numbers that letter gave: never one added to the profile since.
        context["phones"] = phones_to_give(profile, case)
        if not context["phones"]:
            raise ProfileError(
                f"Stealth's letter to {case.broker_name} gave no phone number, so none is sent."
            )
    letter = render(
        jurisdiction,
        FOLLOW_UP_LETTERS[kind],
        ref=case.ref,
        request_date=format_date(case.last_request_on),
        deadline=format_date(case.reply_by) if case.reply_by else "",
        more_time=case.has_more_time,
        **context,
    )
    message = compose(letter, account.address, case.contact)
    reading = latest_reading(profile, case)
    thread_under(message, reading.rfc_message_id if reading else None)
    return message


def send_follow_up(
    profile: Profile,
    case: Case,
    kind: str,
    transport: Transport,
    *,
    actor: str,
    also: Also | None = None,
    may_go: MayGo | None = None,
    room: Callable[[], bool] | None = None,
) -> Case:
    """Send one of Autopilot's other answers. "form" and "relationship" put the case back to
    waiting for a reply, with the deadline unchanged; "phone" leaves the case where it is."""
    case = find_case(profile.conn, case.broker_id)  # as it stands now
    if kind in ("form", "relationship") and (
        case.status is not Status.REPLIED or not case.deadline_on
    ):
        raise ProfileError(f"{case.broker_name} has no reply to answer.")
    if kind == "phone" and not phone_allowed(profile, case):
        raise ProfileError(f"Stealth doesn't send your phone number to {case.broker_name}.")
    message = follow_up_message(profile, case, kind)
    return send_once(
        profile,
        case,
        message,
        transport,
        kind=kind if kind != "phone" else "response",
        what=kind,
        actor=actor,
        went=lambda now: _then(followed_up(profile, now, kind, actor=actor), also),
        may_go=may_go,
        room=room,
        # This one leaves the case as it was, so the case can't tell a second sender that it went.
        still_due=lambda: kind != "phone" or not _phone_given(profile, case),
    )
