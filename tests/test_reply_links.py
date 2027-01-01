"""When an address in a reply becomes a link on the company's page: only if the email is vouched
for, addressed to the person and answers our letter, and the address is on the company's own
website. Each is taken away in turn. Made-up companies, no network."""

from email.message import EmailMessage
from html import unescape

import pytest

from stealth.devmail.servers import LocalImap, LocalSmtp, reply_to
from stealth.inbox.processor import process_inbox
from tests.helpers import checked_by_gmail, read_with_gmail
from tests.test_email_notes import pages  # noqa: F401
from tests.test_lifecycle import START, at, go_to
from tests.test_reply_types import COMPANY, make_world
from tests.test_sender_evidence import as_kept_by_0_5_0, stored

ME = "sam@example.org"
FORM = "https://privacy.acme.example/erase"
SAYS = "Please use our online form at {} to submit your request."


@pytest.fixture
def world(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        yield make_world(profile, smtp, imap)


def comes(world, *, link=FORM, to=None, checks="pass", signed="acme.example", threaded=True):
    if threaded:
        raw = reply_to(world.sent_to(COMPANY).data, COMPANY, SAYS.format(link), day=at(START))
    else:  # what the contact form on their website emails to whoever a stranger names
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = COMPANY, ME, "Your request"
        message["Message-ID"], message["Date"] = "<form@acme.example>", at(START)
        message.set_content(SAYS.format(link))
        raw = message.as_bytes()
    if to:
        lines = raw.replace(b"\r\n", b"\n").split(b"\n")
        at_to = next(n for n, line in enumerate(lines) if line.lower().startswith(b"to:"))
        lines[at_to] = b"To: " + to.encode()
        raw = b"\r\n".join(lines)
    world.imap.add(checked_by_gmail(raw, signed, checks) if checks else raw)
    process_inbox(world.profile, world.mailbox, world.brokers)
    return stored(world)[-1][1]


def shown(pages, link=FORM):  # noqa: F811
    page = unescape(pages.get("/cases/acme").text)
    assert "wants you to use" in page or "Stealth's reading" in page  # it is on the page
    return f'href="{link}"' in page


def test_a_proper_reply_gets_its_link(world, pages):  # noqa: F811
    read_with_gmail(world.profile)
    data = comes(world)
    assert data["kind"] == "form_required" and shown(pages)


@pytest.mark.parametrize(
    "missing",
    [
        {"checks": "fail"},
        {"checks": None},  # Gmail said nothing about it
        {"signed": "mailer.example"},  # vouched for, but as somebody else
        {"to": "somebody@else.example"},
        {"threaded": False},
        {"link": "https://acme-example.phish.test/erase"},
        {"link": "http://privacy.acme.example/erase"},
    ],
    ids=["failed", "silent", "other", "not-to-them", "no-letter", "elsewhere", "plain-http"],
)
def test_without_any_one_of_the_conditions_there_is_no_link(world, pages, missing):  # noqa: F811
    read_with_gmail(world.profile)
    data = comes(world, **missing)
    assert data["kind"] == "form_required"
    assert not shown(pages, missing.get("link", FORM))


@pytest.mark.parametrize("checks", ["pass", "fail", None])
def test_a_mailbox_that_vouches_for_nobody_never_gets_one(world, pages, checks):  # noqa: F811
    """There, any "Authentication-Results" header could be the sender's own."""
    data = comes(world, checks=checks)
    assert data["kind"] == "form_required" and data["proven"] and data["addressed"]
    assert not shown(pages)


def test_nor_does_a_reply_kept_before_stealth_kept_who_sent_it(world, pages):  # noqa: F811
    read_with_gmail(world.profile)
    comes(world)
    as_kept_by_0_5_0(world)
    assert not shown(pages)
