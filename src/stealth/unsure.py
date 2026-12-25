"""Emails that may or may not have gone, and what the person says happened.

An email is noted before it goes (`cases.deliveries`, and the "sending" state of a request from
another of the person's addresses). If Stealth is closed in the middle, or the mail server never
answers, nobody can tell whether it arrived. Nothing sends it again by itself: it is shown under
Needs you, and the person either says that it went or has it sent again.

Formal complaints aren't here: one that may have gone counts as sent. Nor are the short
follow-ups about an extra address, which "Your details" asks about.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from stealth import autopilot, followups, senders
from stealth.cases import deliveries, engine
from stealth.cases.state import Case, Status, get_case, transition
from stealth.core import clock
from stealth.db import events
from stealth.db.connection import one_step
from stealth.inbox import responses
from stealth.profiles.store import Profile

REQUEST, OTHER_ADDRESS = "request", "sender_request"
ANSWERS = ("id", "info")  # the ones the person can send from the company's page

WHAT = {
    REQUEST: "your letter",
    "id": "your answer",
    "info": "your answer",
    "chase": "an email asking them to confirm they deleted your data",
    "form": "an email saying that an email request is valid",
    "relationship": "an answer to how they know you",
    "phone": "your phone number with its country code",
    OTHER_ADDRESS: "a request from your other address",
}


@dataclass(frozen=True)
class Unsure:
    case: Case
    kind: str  # a key of WHAT
    at: datetime | None  # when it was being sent
    addresses: tuple[str, ...] = ()  # for a request from another address: which

    @property
    def what(self) -> str:
        return WHAT[self.kind]


def find(profile: Profile) -> list[Unsure]:
    """Every email that may have gone, one for each company."""
    found = [
        Unsure(get_case(profile.conn, d.case_id), d.what, d.started_at)
        for d in deliveries.under_way(profile.conn)
        if d.unsure
    ]
    others: dict[int, list[str]] = {}
    cases: dict[int, Case] = {}
    for case, address in senders.unsure(profile):
        cases[case.id] = case
        others.setdefault(case.id, []).append(address)
    known = {u.case.id for u in found}
    return found + [
        Unsure(cases[id_], OTHER_ADDRESS, None, tuple(addresses))
        for id_, addresses in others.items()
        if id_ not in known
    ]


def for_case(profile: Profile, case: Case) -> Unsure | None:
    return next((u for u in find(profile) if u.case.id == case.id), None)


def goes_again(profile: Profile, unsure: Unsure) -> bool:
    """Whether Stealth can send it again. Autopilot's own answers go only on Autopilot."""
    return unsure.kind in (REQUEST, OTHER_ADDRESS, *ANSWERS) or autopilot.is_on(profile.settings())


def it_went(profile: Profile, unsure: Unsure) -> None:
    """The person says it arrived: record it as sent on the day it was being sent."""
    with one_step(profile.conn):
        case = get_case(profile.conn, unsure.case.id)
        if unsure.kind == OTHER_ADDRESS:
            for address in unsure.addresses:
                senders.went(profile, case, address, actor="you")
        else:
            delivery = deliveries.find(profile.conn, case.id)
            if delivery is None:
                return  # its answer came in the meantime
            deliveries.forget(profile.conn, delivery)
            engine.file_delivery(profile, case, delivery)
            _move_on(profile, case, delivery)
        _note(profile, case, "delivery_went", f"you said that {unsure.what} went")


def _move_on(profile: Profile, case: Case, delivery: deliveries.Delivery) -> None:
    law, by_autopilot = engine.jurisdiction_of(profile), autopilot.queued_it(profile, case)
    day = clock.to_local_date(delivery.started_at, law.tz)
    if delivery.what == REQUEST:
        on = None if day == clock.local_date(law.tz) else day
        case = engine.mark_sent(profile, case, law, actor="you", on=on)
        if by_autopilot:
            what = "repeat" if case.round > 1 else "request"
            autopilot.record(profile, case, what, f"sent to {case.contact}")
        return
    if delivery.what in ANSWERS:
        responses.answered(profile, case, delivery.what, actor="you", on=day)
    else:
        responses.followed_up(profile, case, delivery.what, actor="you")
    if delivery.actor == autopilot.ACTOR:  # which is also what stops a second one
        followups.note(profile, case, delivery.what, None, round_=delivery.case_round)


def send_again(profile: Profile, unsure: Unsure) -> bool:
    """The person's decision to send it again (or, when it can't go again by itself, that it
    didn't go). A letter joins the queue as theirs. False if its answer came meanwhile."""
    with one_step(profile.conn):
        case = get_case(profile.conn, unsure.case.id)
        if unsure.kind == OTHER_ADDRESS:
            again = [a for a in unsure.addresses if senders.retry(profile, case, a)]
            if not again:
                return False
        else:
            delivery = deliveries.find(profile.conn, case.id)
            if delivery is None:
                return False
            deliveries.forget(profile.conn, delivery)
            if delivery.what == REQUEST and autopilot.queued_it(profile, case):
                # Theirs now, so it goes even if Autopilot has been switched off since.
                case = transition(profile.conn, case, Status.DRAFT, reason="it may not have gone")
                engine.approve(profile, [case.broker_id])
        _note(profile, case, "delivery_again", f"you had {unsure.what} sent again")
        return True


def _note(profile: Profile, case: Case, type_: str, reason: str) -> None:
    events.append(profile.conn, type_, case_id=case.id, actor="you", reason=reason)
