"""A reply that only talks about refusing is never a sure refusal, so no complaint goes for it
(the desktop review's finding A8); a plain refusal still is."""

import random

import pytest

from stealth.cases.state import Status
from stealth.devmail.servers import LocalImap, LocalSmtp, reply_to
from stealth.inbox import classifier
from tests.helpers import checked_by_gmail, read_with_gmail
from tests.test_lifecycle import START, at, go_to
from tests.test_reply_types import COMPANY, LATER, make_world

NOT_UNFOUNDED = "We do not consider your request manifestly unfounded."
VARIANTS = [
    NOT_UNFOUNDED,
    "We do not consider your request to be manifestly unfounded or excessive.",
    "We do not consider your request manifestly excessive.",
    "We don't think your request is manifestly unfounded.",
    "Your request is neither manifestly unfounded nor excessive.",
    "Your request is neither manifestly unfounded nor manifestly excessive.",
    "Your request is not manifestly unfounded.",
    "Your request isn't manifestly unfounded, so we will deal with it.",
    "We have no reason to believe your request is manifestly unfounded.",
    "We only charge a fee where a request is manifestly unfounded or excessive.",
    "There is no fee unless a request is manifestly unfounded or manifestly excessive.",
    "We may refuse a request that is manifestly unfounded.",
    "We are not refusing your request.",
    "We have not refused your request.",
    "We have no reason to refuse your request.",
    "We have no intention to reject your request.",
    "We see no grounds to refuse your request.",
    "We would only refuse your request if it were excessive.",
    "We will never refuse your request without giving a reason.",
    "It is not our policy to decline your request.",
    "Your request has not been declined.",
    "Your request has not been refused.",
    "We are not relying on any exemption to keep your data.",
    "No exemption applies that would let us retain your data.",
    "We do not rely on legitimate interests to keep your data.",
    "We have no legal obligation to retain your data.",
    "We cannot rely on legitimate interests to continue processing your data.",
    "We rarely decline a request, and will not decline your request.",
    "We would not refuse this request.",
    "We cannot refuse your request.",
    "We do not wish to refuse your request.",
]


@pytest.fixture
def world(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = make_world(profile, smtp, imap)
        read_with_gmail(profile)
        yield w


def answered(world, text):
    go_to(LATER)
    raw = reply_to(world.sent_to(COMPANY).data, COMPANY, text, day=at(LATER))
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    return world.cycle()


LONGER = (
    "Thank you for your email. We do not consider your request manifestly unfounded. "
    "A member of our privacy team is looking at it and will write to you again."
)


FEE_NOTE = (
    "We have received your request and will respond within one month. There is no fee unless a "
    "request is manifestly unfounded or excessive."
)


LEFT = [
    "We have received your request and will respond within one month. We reserve the right to "
    "refuse requests that are manifestly unfounded or excessive.",
    "We have received your request and will reply within one month. We may charge or refuse to "
    "act where a request is:\n- manifestly unfounded; or\n- manifestly excessive.",
    "Thank you, we have received your request. If you do not reply within 14 days, we will "
    "decline your request.",
    "Although we are not subject to the UK GDPR, we have deleted your data.",
]


@pytest.mark.parametrize("text", [NOT_UNFOUNDED, LONGER, FEE_NOTE, *LEFT])
def test_no_complaint_for_a_reply_that_refused_nothing(world, text):
    report = answered(world, text)
    assert report.complaints == []
    assert world.case().status is not Status.COMPLAINT_SENT
    assert len(world.bodies_to(COMPANY)) == 1


@pytest.mark.parametrize("text", VARIANTS)
def test_a_negated_refusal_is_not_a_sure_refusal(text):
    reading = classifier.classify("Re: Erasure request", text)
    assert not (reading.kind == classifier.REFUSED and reading.confident)


CONTROLS = [
    "We are unable to delete your data.",
    "We refuse your request.",
    "We have decided to decline your request.",
    "Your request is manifestly unfounded and we will not be acting on it.",
]


@pytest.mark.parametrize("text", CONTROLS)
def test_plain_refusal_still_sends_a_complaint(world, text):
    assert answered(world, text).complaints
    assert world.case().status is Status.COMPLAINT_SENT


def test_refusal_check_can_only_lower_confidence(monkeypatch):
    rng = random.Random(53)
    pool = [
        *VARIANTS,
        *LEFT,
        *CONTROLS,
        LONGER,
        FEE_NOTE,
        "Thank you.",
        "We have deleted your data.",
        "Kind regards.",
        "We are relying on our legitimate interests to retain your data.",
    ]
    replies = [" ".join(rng.choices(pool, k=rng.randint(1, 5))) for _ in range(400)]
    readings = [classifier.classify("Re: Erasure request", text) for text in replies]
    monkeypatch.setattr(classifier, "_plain_refusal", lambda sentences, known: True)
    for text, reading in zip(replies, readings, strict=True):
        before = classifier.classify("Re: Erasure request", text)
        assert reading.kind == before.kind, text
        assert not reading.confident or before.confident, text
