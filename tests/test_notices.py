"""A notice from a mail system, in words nobody listed, never settles a request by itself.

An email from `postmaster@` or `mailer-daemon@` can be the company's own answer, so it is read.
But "This email account has been deleted" is about a mailbox, not about the person's data.
"""

import re

import pytest

from stealth import followups
from stealth.cases.state import Status
from stealth.devmail.servers import bounce_of, reply_to
from stealth.inbox import reread
from stealth_app import tasks
from tests.helpers import checked_by_gmail
from tests.test_daily_check import ACME
from tests.test_lifecycle import START, at
from tests.test_lifecycle import world as unchecked  # noqa: F401
from tests.test_verify_relay import read, world  # noqa: F401

UNSETTLED = (Status.SENT, Status.REPLIED, Status.BOUNCED)
NOTICES = [
    "This email account has been deleted.",
    "The recipient's account has been removed from our system.",
    "We could not find an account with that email address.",
    "The email you sent has been deleted by our spam filter.",
    "This mailbox is no longer monitored. Your message has been deleted.",
]
NO_ACCOUNT = """Hi. This is the mail server at acme.example.
Your message did not reach the person you sent it to.

<privacy@acme.example>:
This email account has been deleted.
"""


@pytest.mark.parametrize("sender", ["mailer-daemon@acme.example", "postmaster@acme.example"])
@pytest.mark.parametrize("text", NOTICES)
def test_a_notice_never_settles_a_request(world, sender, text):  # noqa: F811
    """On Gmail, signed by the company's own domain, as a real one of theirs is. Nor when the
    emails on file are read again, nor with one click under Needs you."""
    raw = reply_to(world.sent_to(ACME).data, sender, text, day=at(START))
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    read(world)
    assert world.case().status in UNSETTLED
    reread.reread(world.profile, live=True)
    assert world.case().status in UNSETTLED
    for task in tasks.for_profile(world.profile, brokers=world.brokers):
        assert not (task.post or {}).get("outcome")


def written_as(sender: str, letter: bytes) -> bytes:
    raw = reply_to(letter, "postmaster@acme.example", NOTICES[0], day=at(START))
    return re.sub(rb"(?im)^From:[^\r\n]*", b"From: " + sender.encode(), raw, count=1)


SENDERS = [
    "MAILER-DAEMON@acme.example",
    "Postmaster@acme.example",
    "Mail Delivery Subsystem <mailer-daemon@acme.example>",
    "postmaster+bounces@acme.example",
    "mailerdaemon@acme.example",
]


@pytest.mark.parametrize("sender", SENDERS)
def test_however_the_mail_system_writes_its_name(world, sender):  # noqa: F811
    world.imap.add(checked_by_gmail(written_as(sender, world.sent_to(ACME).data), "acme.example"))
    read(world)
    assert world.case().status in UNSETTLED


ODD = [
    "MAILER-DAEMON",
    "MAILER-DAEMON (Mail Delivery System)",
    "postmaster@acme.example <postmaster@acme.example>",
    "Mail @ Acme <postmaster@acme.example>",
    "postmaster@acme.example, privacy@acme.example",
    '"postmaster"@acme.example',
    "<>",
]


@pytest.mark.parametrize("sender", ODD)
def test_or_with_no_domain_at_all_or_a_from_nobody_can_make_out(unchecked, sender):  # noqa: F811
    unchecked.cycle()
    unchecked.imap.add(written_as(sender, unchecked.sent_to(ACME).data))
    unchecked.cycle()
    assert unchecked.case().status in UNSETTLED


@pytest.mark.parametrize("text", NOTICES)
def test_nor_on_a_mailbox_that_checks_nothing(unchecked, text):  # noqa: F811
    """From anybody's mail system: this provider's checks can't be relied on."""
    unchecked.cycle()
    raw = reply_to(unchecked.sent_to(ACME).data, "mailer-daemon@mx.test", text, day=at(START))
    unchecked.imap.add(raw)
    unchecked.cycle()
    assert unchecked.case().status in UNSETTLED


@pytest.mark.parametrize("threaded", [False, True])
@pytest.mark.parametrize("bounced", [False, True])
def test_a_whole_notice_settles_nothing_even_after_a_real_bounce(unchecked, threaded, bounced):  # noqa: F811
    """As mail filters write them. Not threaded: our subject, with its reference, is all there
    is. `bounced`: after a real delivery report for the same letter, which it must not undo
    into "deleted"."""
    unchecked.cycle()
    letter = unchecked.sent_to(ACME)
    if bounced:
        unchecked.imap.add(bounce_of(letter.data, ACME, day=at(START)))
    raw = reply_to(letter.data, "postmaster@acme.example", NO_ACCOUNT, day=at(START))
    if not threaded:
        raw = re.sub(rb"(?im)^(In-Reply-To|References):.*?\r?\n(?![ \t])", b"", raw)
    unchecked.imap.add(raw)
    unchecked.cycle()
    assert unchecked.case().status in UNSETTLED


@pytest.mark.parametrize(
    "text",
    [
        "Please submit your request using our web form.",
        "You have been unsubscribed from our mailing list.",
        "Please send a copy of your passport so that we can verify your identity.",
        "Please provide more details so that we can find your records.",
    ],
)
def test_autopilot_answers_nothing_from_a_mail_systems_address(world, text):  # noqa: F811
    world.profile.save_settings(autopilot=True)
    raw = reply_to(world.sent_to(ACME).data, "postmaster@acme.example", text, day=at(START))
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    read(world)
    assert followups.due(world.profile) == []
