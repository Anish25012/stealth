"""A notice from a mail system, in words nobody listed, never settles a request by itself.

An email from `postmaster@` or `mailer-daemon@` can be the company's own answer, so it is read.
But "This email account has been deleted" is about a mailbox, not about the person's data.
"""

import re

import pytest

from stealth.cases.state import Status
from stealth.devmail.servers import bounce_of, reply_to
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
    """On Gmail, signed by the company's own domain, as a real one of theirs is."""
    raw = reply_to(world.sent_to(ACME).data, sender, text, day=at(START))
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    read(world)
    assert world.case().status in UNSETTLED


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
