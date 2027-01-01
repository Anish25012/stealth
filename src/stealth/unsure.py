"""Emails that may or may not have gone, and what happened to them.

Every email is noted before it goes: letters, answers, chases and complaints in
`cases.deliveries`, and those about another of the person's addresses, or from one, by a
"sending" state of their own. If Stealth is closed in the middle, the line drops, or the mail
server never answers, nobody can tell whether it arrived. Nothing sends it again by itself: it is
shown under Needs you, and the person either says that it went or has it sent again. A reply or a
bounce that carries the email's own Message-ID settles it too: it went.

Whatever came from the company meanwhile was read as an answer to nothing. Once the email is known
to have gone, it is read again.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from email.message import Message
from typing import TYPE_CHECKING, Any

from stealth import autopilot, emails, followups, senders
from stealth.cases import deliveries, engine, waiting
from stealth.cases.state import Case, Status, get_case, get_cases, transition
from stealth.core import clock
from stealth.db import events
from stealth.db.connection import one_step
from stealth.inbox import parsing, responses, sender
from stealth.inbox.sender import CONFIRMED, UNCHECKED, check, checks_failed, sent_to
from stealth.profiles.store import Profile

if TYPE_CHECKING:
    from stealth.inbox.processor import Matcher

log = logging.getLogger(__name__)

REQUEST, OTHER_ADDRESS, EXTRA_ADDRESS = "request", "sender_request", "extra_email"
ANSWERS = ("id", "info")  # the ones the person can send from the company's page

WHAT = {
    REQUEST: "your letter",
    deliveries.COMPLAINT: "your formal complaint",
    "id": "your answer",
    "info": "your answer",
    "chase": "an email asking them to confirm they deleted your data",
    "form": "an email saying that an email request is valid",
    "relationship": "an answer to how they know you",
    "phone": "your phone number with its country code",
    OTHER_ADDRESS: "a request from your other address",
    EXTRA_ADDRESS: "an email about your other address",
}


@dataclass(frozen=True)
class Unsure:
    case: Case
    kind: str  # a key of WHAT
    at: datetime | None  # when it was being sent
    mark: str  # which email this is, so that an answer from an old page can't be about another
    addresses: tuple[str, ...] = ()  # for a request from another address: which
    raw: bytes | None = None  # the email itself, of those two kinds

    @property
    def what(self) -> str:
        return WHAT[self.kind]


def every(profile: Profile) -> list[Unsure]:
    """Every email that may have gone."""
    found = [
        Unsure(case, d.what, d.started_at, d.message_id)
        for d, case in deliveries.under_way_with_cases(profile.conn)
        if d.unsure
    ]

    def one(kind: str, case: Case, at: datetime | None, to: tuple[str, ...], raw: Any) -> None:
        mark = " ".join([kind, at.isoformat() if at else "", *to])
        found.append(Unsure(case, kind, at, mark, to, raw))

    for each in senders.unsure(profile):
        one(OTHER_ADDRESS, each.case, each.at, (each.address,), each.raw)
    for item in emails.unsure(profile):
        one(EXTRA_ADDRESS, item.case, item.at, tuple(item.addresses), item.raw)
    return found


def find(profile: Profile) -> list[Unsure]:
    """The emails to ask about now: one for each company, then the next."""
    first: dict[int, Unsure] = {}
    for each in every(profile):
        first.setdefault(each.case.id, each)
    return list(first.values())


def for_case(profile: Profile, case: Case) -> Unsure | None:
    return next((u for u in find(profile) if u.case.id == case.id), None)


def asked_about(profile: Profile, case: Case, mark: str) -> Unsure | None:
    """The email an answer is about: `mark` is what the page that asked said. None if that one
    has been settled since, or if the page didn't say."""
    found = (u for u in every(profile) if u.case.id == case.id)
    return next((u for u in found if mark and u.mark == mark), None)


def on_its_way(profile: Profile) -> list[Case]:
    """The companies an email is going to at this moment, however long it has been going."""
    going = list(get_cases(profile.conn, deliveries.handing_over(profile.id)).values())
    going += [c for d, c in deliveries.under_way_with_cases(profile.conn) if not d.unsure]
    going += [item.case for item in senders.unsure(profile, on_the_way=True)]
    going += [item.case for item in emails.unsure(profile, on_the_way=True)]
    return list({case.id: case for case in going}.values())


def everywhere(profile: Profile) -> list[Case]:
    """Every company with an email that is on its way, or may have gone."""
    return [*on_its_way(profile), *(email.case for email in find(profile))]


def goes_again(profile: Profile, unsure: Unsure) -> bool:
    """Whether Stealth sends it again if the person says that it didn't go. Autopilot's own
    answers go only on Autopilot, and a complaint by itself only if the person chose that."""
    settings = profile.settings()
    if unsure.kind == deliveries.COMPLAINT:
        return autopilot.complaints_automatic(settings)
    return unsure.kind in (REQUEST, OTHER_ADDRESS, EXTRA_ADDRESS, *ANSWERS) or autopilot.is_on(
        settings
    )


def it_went(profile: Profile, unsure: Unsure) -> None:
    """The person says it arrived: record it as sent on the day it was being sent."""
    with one_step(profile.conn):
        case = get_case(profile.conn, unsure.case.id)
        if asked_about(profile, case, unsure.mark) is None:
            return  # its answer came in the meantime
        if unsure.raw is not None and unsure.at is not None:
            engine.file_copy(profile, case, unsure.kind, unsure.raw, unsure.at)
        if unsure.kind == OTHER_ADDRESS:
            for address in unsure.addresses:
                senders.went(profile, case, address, actor="you")
            if unsure.at is not None and get_case(profile.conn, case.id).status is not case.status:
                _read_again(profile, case, unsure.at)
        elif unsure.kind == EXTRA_ADDRESS:
            emails.went(profile, case, list(unsure.addresses), actor="you")
        else:
            delivery = deliveries.find(profile.conn, case.id)
            assert delivery is not None  # looked at above, in this same step
            _went(profile, case, delivery, actor="you")
        _note(profile, case, "delivery_went", f"you said that {unsure.what} went")


def shown_to_have_gone(
    profile: Profile,
    matcher: Matcher,
    raw: bytes,
    sender: str,
    message: Message | None = None,
    authserv: Iterable[str] = (),
) -> None:
    """An email has arrived. If it carries the Message-ID of one that may have gone, that one
    went: only somebody it reached could know it. So it did if it quotes the reference of a
    company that has been sent nothing but that one letter, is to the person, and nothing speaks
    against its sender. (After that a reference shows only
    that something reached them.) Settled before the new email is dealt with, so a reply finds
    the case waiting for one. (Not our own copy: that is only on its way.) An email that failed
    its sender checks (`message`, by what the provider `authserv` says) shows nothing."""
    account = profile.mail_account()
    if account is not None and sender == account.address.lower():
        return
    own = {*profile.person().emails, account.address if account else ""}
    for delivery in deliveries.under_way(profile.conn):
        case = get_case(profile.conn, delivery.case_id)
        carries_it = _carries(raw, delivery.message_id)
        if not carries_it and not (
            delivery.what == REQUEST
            and case.last_request_on is None
            and sender not in {address.lower() for address in profile.person().emails}
            and _quotes(raw, case.ref)
        ):
            continue
        if message is None:
            message = parsing.parse(raw)
        domains = matcher.domains.get(case.id, ())
        if checks_failed(message, domains, authserv):
            continue
        # The reference alone is on whatever was sent on to somebody else, too.
        if not carries_it and (
            check(message, domains, authserv) not in (CONFIRMED, UNCHECKED)
            or not sent_to(message, own)
        ):
            continue
        with one_step(profile.conn):
            case = get_case(profile.conn, delivery.case_id)
            _went(profile, case, delivery, actor="stealth")
            _note(
                profile,
                case,
                "delivery_shown",
                f"an email that came back shows that {WHAT[delivery.what]} went",
                actor="stealth",
            )
        matcher.sent_ids[delivery.message_id] = delivery.case_id


def _carries(raw: bytes, message_id: str) -> bool:
    """Whether an email holds this Message-ID anywhere, in a copy of our letter too: all of it,
    never as part of a longer one."""
    more = rb"[\w.+=@/~$!#%&'*?^`{|}-]"
    whole = re.escape(message_id.strip("<> ").encode())
    return re.search(rb"(?<!" + more + rb")" + whole + rb"(?!" + more + rb")", raw) is not None


def _quotes(raw: bytes, ref: str) -> bool:
    """Whether an email carries this reference: in its subject, or as plain text in the rest."""
    return ref.encode() in raw or ref in sender.subject(parsing.parse(raw))


def _went(profile: Profile, case: Case, delivery: deliveries.Delivery, *, actor: str) -> None:
    deliveries.forget(profile.conn, delivery)
    engine.file_delivery(profile, case, delivery)
    _move_on(profile, case, delivery, actor)
    if get_case(profile.conn, case.id).status is not case.status:
        _read_again(profile, case, delivery.started_at)


def _move_on(profile: Profile, case: Case, delivery: deliveries.Delivery, actor: str) -> None:
    law, by_autopilot = engine.jurisdiction_of(profile), autopilot.queued_it(profile, case)
    today = clock.local_date(law.tz)
    # Not a day still to come: the computer's clock was wrong then, and has been put right.
    day = min(clock.to_local_date(delivery.started_at, law.tz), today)
    if delivery.what == REQUEST:
        on = None if day == today else day
        case = engine.mark_sent(profile, case, law, actor=actor, on=on)
        if by_autopilot:
            what = "repeat" if case.round > 1 else "request"
            autopilot.record(profile, case, what, f"sent to {case.contact}")
        return
    its_own = delivery.actor == autopilot.ACTOR
    if delivery.what == deliveries.COMPLAINT:
        was = delivery.case_status
        case = engine.complained(profile, case, was=was, actor=actor, on=day)
        if its_own:
            why = "they refused" if was is Status.REFUSED else "no reply by the deadline"
            autopilot.record(profile, case, "complaint", why)
        return
    if delivery.what in ANSWERS:
        responses.answered(profile, case, delivery.what, actor=actor, on=day)
    else:
        responses.followed_up(profile, case, delivery.what, actor=actor)
    if its_own:  # which is also what stops a second one
        followups.note(profile, case, delivery.what, None, round_=delivery.case_round)


def _read_again(profile: Profile, case: Case, since: datetime) -> None:
    """What the company sent from then on, dealt with in order as a daily check would now."""
    from stealth.inbox import processor, reread  # they import this module
    from stealth.inbox.sender import Origin

    rows = profile.conn.execute(
        "SELECT id, kind, path, rfc_message_id, classification FROM message WHERE case_id = ? "
        "AND direction = 'in' AND kind IN ('reply', 'bounce') AND occurred_at >= ? "
        "ORDER BY occurred_at, id",
        (case.id, since.isoformat()),
    ).fetchall()
    if not rows:
        return
    matcher = processor.Matcher(profile, {})
    for row in rows:
        now = get_case(profile.conn, case.id)
        try:
            raw = (profile.folder / row["path"]).read_bytes()
        except OSError as exc:  # its file is gone: the person has it on the page, unread
            log.warning("A stored email couldn't be read: %s", type(exc).__name__)
            continue
        if row["kind"] == "bounce":
            if now.status in waiting.CAN_BOUNCE:
                # Unproven reports are filed separately as unmatched_bounce.
                bounce = parsing.parse(raw)
                why, matched = processor.bounce_decision(
                    profile, matcher, now, bounce, processor._body_text(bounce), proven=True
                )
                if matched and not why:
                    transition(profile.conn, now, Status.BOUNCED, reason="email bounced")
            continue
        message, reading = reread._read(raw, now, profile)
        origin = Origin.of(json.loads(row["classification"] or "{}"))
        earlier = processor._sent_before(matcher.request_began(profile, now), now, message)
        latest, named = processor.answers_the_latest(profile, matcher, now, message)
        origin = replace(origin, earlier=earlier, latest=latest, named=named)
        profile.conn.execute(
            "UPDATE message SET classification = ? WHERE id = ?",
            (json.dumps(processor._stored(reading, origin)), row["id"]),
        )
        processor._act_on(
            profile,
            now,
            reading,
            origin,
            processor.InboxReport(),
            row["rfc_message_id"],
            row["path"],
            message,
        )


def send_again(profile: Profile, unsure: Unsure) -> bool:
    """The person's decision to send it again (or, when it can't go again by itself, that it
    didn't go). A letter joins the queue as theirs. False if its answer came meanwhile."""
    with one_step(profile.conn):
        case, again = get_case(profile.conn, unsure.case.id), goes_again(profile, unsure)
        if asked_about(profile, case, unsure.mark) is None:
            return False
        if unsure.kind == OTHER_ADDRESS:
            for address in unsure.addresses:
                senders.retry(profile, case, address)
        elif unsure.kind == EXTRA_ADDRESS:
            emails.put_back(profile, case, list(unsure.addresses))
        else:
            delivery = deliveries.find(profile.conn, case.id)
            assert delivery is not None  # looked at above, in this same step
            deliveries.forget(profile.conn, delivery)
            if delivery.what == REQUEST and autopilot.queued_it(profile, case):
                # Theirs now, so it goes even if Autopilot has been switched off since.
                case = transition(profile.conn, case, Status.DRAFT, reason="it may not have gone")
                engine.approve(profile, [case.broker_id])
        if again:  # the first try may well have gone, so it keeps its place in that day's limit
            at = unsure.at.isoformat() if unsure.at else None
            reason = f"you had {unsure.what} sent again"
            _note(profile, case, "delivery_again", reason, tried_at=at)
        else:
            _note(profile, case, "delivery_failed", f"you said that {unsure.what} didn't go")
        return True


def _note(
    profile: Profile, case: Case, type_: str, reason: str, actor: str = "you", **extra: Any
) -> None:
    events.append(profile.conn, type_, case_id=case.id, actor=actor, reason=reason, **extra)
