"""Confirming a send keeps newer replies visible and checks which letter bounced or was answered."""

import email
import email.policy
from datetime import timedelta

import pytest

pytest.importorskip("fastapi")

from stealth import cycle, senders, unsure
from stealth.cases import engine, waiting
from stealth.cases.state import Status, find_case
from stealth.core import clock
from stealth.core.errors import MayHaveGoneError
from stealth.devmail.servers import bounce_of, reply_to
from stealth.inbox.processor import process_inbox
from stealth.mail.base import IncomingMail
from stealth_app import tasks
from tests.helpers import email_broker, registry
from tests.test_bounces import (
    COMPANY,
    NEW,
    world,  # noqa: F401 - a fixture
)
from tests.test_busy import Letters
from tests.test_busy_more import (
    LATER,
    NOTHING,
    Drops,
    Quiet,
    from_another_address,  # noqa: F401 - a fixture
)
from tests.test_busy_told import (
    TakesAndDrops,
    auto,  # noqa: F401 - a fixture
)
from tests.test_lifecycle import go_to
from tests.test_reply_types import Site, privacy_page
from tests.test_senders import inbox

CALL = "Please call us on 020 7946 0123 so that we can discuss your request."


def letter(profile, kind):
    path = profile.conn.execute(
        "SELECT path FROM message WHERE direction = 'out' AND kind = ?", (kind,)
    ).fetchone()[0]
    return (profile.folder / path).read_bytes()


def to_do(profile):
    return [t.text for t in tasks.for_profile(profile, brokers=registry(email_broker()))]


@pytest.mark.parametrize("answers", ["the first letter", "the one in doubt"])
@pytest.mark.parametrize("doubt", [True, False])
def test_the_newer_reply_stays_with_the_person(from_another_address, answers, doubt):  # noqa: F811
    """`doubt` False: the same emails, and the request went without trouble."""
    profile, case = from_another_address
    mail = Drops() if doubt else Letters()
    senders.send_queued(profile, lambda _a: mail, NOTHING)
    clock.set_time(clock.now() + timedelta(days=1))
    if answers == "the first letter":
        original = letter(profile, "request")
    elif doubt:
        [asked] = unsure.find(profile)
        original = asked.raw
    else:
        original = letter(profile, "sender_request")
    raw = reply_to(original, case.contact, CALL, day=clock.now())
    assert email.message_from_bytes(raw, policy=email.policy.default)["In-Reply-To"]
    process_inbox(profile, inbox(IncomingMail(raw)), registry(email_broker()))
    now = find_case(profile.conn, "acme")
    assert now.status is Status.REPLIED
    clock.set_time(clock.now() + LATER)
    if doubt:
        [asked] = unsure.find(profile)
        assert asked.kind == unsure.OTHER_ADDRESS
        unsure.it_went(profile, asked)
    now = find_case(profile.conn, "acme")
    left = waiting.replies(profile.conn, now)
    assert now.status is Status.REPLIED and len(left) == 1 and to_do(profile)


@pytest.mark.parametrize("doubt", [True, False])
def test_what_the_silence_leads_to(from_another_address, doubt):  # noqa: F811
    """Afterwards, with automatic complaints on: a complaint that they never answered?"""
    profile, case = from_another_address
    profile.save_settings(auto_complaints=True)
    first = Drops() if doubt else Letters()
    senders.send_queued(profile, lambda _a: first, NOTHING)
    clock.set_time(clock.now() + timedelta(days=1))
    original = unsure.find(profile)[0].raw if doubt else letter(profile, "sender_request")
    raw = reply_to(original, case.contact, CALL, day=clock.now())
    process_inbox(profile, inbox(IncomingMail(raw)), registry(email_broker()))
    for asked in unsure.find(profile):
        unsure.it_went(profile, asked)
    clock.set_time(clock.now() + timedelta(days=60))
    mail = Letters()
    report = cycle.run_cycle(
        profile, registry(email_broker()), mail, Quiet(), sleep=NOTHING,
        mail_for=lambda _p, _a: (mail, Quiet()),
    )  # fmt: skip
    assert (report.complaints, mail.to) == ([], [])


DELETED = "We have deleted all of your personal data from our systems."


def drops_during(w):
    real, w.transport = w.transport, TakesAndDrops(w.transport)
    with pytest.raises(MayHaveGoneError):
        w.cycle()
    w.transport = real
    clock.set_time(clock.now() + LATER)
    [asked] = unsure.find(w.profile)
    assert asked.kind == unsure.REQUEST
    return asked


def read(w):
    return process_inbox(w.profile, w.mailbox, w.brokers)


def filed(w, kind):
    return w.profile.conn.execute(
        "SELECT COUNT(*) FROM message WHERE kind = ?", (kind,)
    ).fetchone()[0]


@pytest.mark.parametrize("doubt", [True, False])
def test_second_bounce_from_the_old_address(world, doubt):  # noqa: F811
    """acme's address bounces, Autopilot finds a new one and writes to it, and the line drops. A
    second bounce about the OLD address comes (the address passed its mail to two people). Then
    the person says the new letter went. `doubt` False: the same without the dropped line."""
    first = world.sent_to(COMPANY).data
    world.imap.add(bounce_of(first, COMPANY, day=clock.now()))
    if doubt:
        asked = drops_during(world)
    else:
        world.cycle()
        clock.set_time(clock.now() + LATER)
    assert world.case().contact == NEW
    world.imap.add(bounce_of(first, COMPANY, day=clock.now()))
    read(world)
    assert filed(world, "bounce") == 2
    if doubt:
        assert world.case().status is Status.QUEUED  # the inbox code changed nothing
        unsure.it_went(world.profile, asked)
    assert world.case().status is Status.SENT


def repeat_due(w):
    """The first letter was answered ("deleted"), and its repeat is due today."""
    first = w.sent_to(COMPANY).data
    go_to(clock.now().date() + timedelta(days=2))
    w.imap.add(reply_to(first, COMPANY, DELETED, day=clock.now()))
    w.cycle()
    assert w.case().status is Status.REMOVED
    go_to(w.case().next_action_on)
    return first


def test_late_bounce_of_an_answered_letter(auto):  # noqa: F811
    first = repeat_due(auto)
    asked = drops_during(auto)
    auto.imap.add(bounce_of(first, COMPANY, day=clock.now()))
    read(auto)
    assert auto.case().status is Status.QUEUED and filed(auto, "bounce") == 1
    unsure.it_went(auto.profile, asked)
    assert auto.case().status is Status.SENT


@pytest.mark.parametrize("doubt", [True, False])
def test_reply_dated_before_the_repeat(auto, doubt):  # noqa: F811
    """A second "deleted" for the first letter, sent an hour before the repeat went and read
    after it. It must not settle the repeat: it goes to the person."""
    first = repeat_due(auto)
    before = clock.now() - timedelta(hours=1)
    if doubt:
        asked = drops_during(auto)
    else:
        auto.cycle()
        clock.set_time(clock.now() + LATER)
        assert auto.case().status is Status.SENT
    auto.imap.add(reply_to(first, COMPANY, DELETED, day=before))
    read(auto)
    if doubt:
        assert auto.case().status is Status.QUEUED
        unsure.it_went(auto.profile, asked)
    assert auto.case().round == 2
    assert auto.case().status is Status.REPLIED


def test_a_wrong_bounce_writes_to_another_address_by_itself(auto):  # noqa: F811
    """What the late bounce of an answered letter leads to when the company's own site names
    another privacy address: another letter, though the repeat went and nothing bounced."""
    first = repeat_due(auto)
    asked = drops_during(auto)
    auto.imap.add(bounce_of(first, COMPANY, day=clock.now()))
    read(auto)
    unsure.it_went(auto.profile, asked)
    auto.site = Site(privacy_page(NEW))
    before = len(auto.smtp.delivered)
    clock.set_time(clock.now() + timedelta(days=1))
    auto.cycle()
    sent = [d.recipients[0] for d in auto.smtp.delivered[before:]]
    assert sent == []


def test_reply_after_confirmation(from_another_address):  # noqa: F811
    profile, case = from_another_address
    clock.advance(LATER)
    senders.send_queued(profile, lambda _a: Drops(), NOTHING)
    clock.set_time(clock.now() + LATER)
    [asked] = unsure.find(profile)
    unsure.it_went(profile, asked)
    assert find_case(profile.conn, "acme").status is Status.SENT
    clock.set_time(clock.now() + LATER)
    raw = reply_to(asked.raw, case.contact, CALL, day=clock.now())
    process_inbox(profile, inbox(IncomingMail(raw)), registry(email_broker()))
    now = find_case(profile.conn, "acme")
    assert now.status is Status.REPLIED and len(waiting.replies(profile.conn, now)) == 1
    assert to_do(profile)


def test_bounce_of_present_letter(from_another_address):  # noqa: F811
    profile, case = from_another_address
    clock.advance(LATER)
    senders.send_queued(profile, lambda _a: Drops(), NOTHING)
    clock.set_time(clock.now() + LATER)
    [asked] = unsure.find(profile)
    # The copy is on file, but the send is still in doubt.
    engine.file_copy(profile, case, asked.kind, asked.raw, asked.at)
    raw = bounce_of(asked.raw, case.contact, day=clock.now())
    process_inbox(profile, inbox(IncomingMail(raw)), registry(email_broker()))
    assert find_case(profile.conn, "acme").status is Status.REPLIED
    unsure.it_went(profile, asked)
    assert find_case(profile.conn, "acme").status is Status.BOUNCED
