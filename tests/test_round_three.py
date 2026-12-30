"""What an old page, a filed email and a second press may change. Made-up companies, mail servers
on this computer."""

from datetime import timedelta

import pytest

pytest.importorskip("fastapi")

from stealth.cases import engine, waiting
from stealth.cases.state import Status
from stealth.db import events
from stealth.devmail.servers import bounce_of
from stealth.inbox import responses, sender
from stealth.inbox.processor import process_inbox
from stealth.inbox.sender import Origin
from tests.helpers import form_on
from tests.test_bounces import forge
from tests.test_dashboard import app, client, demo, real  # noqa: F401
from tests.test_email_notes import pages  # noqa: F401
from tests.test_lifecycle import START, at, go_to
from tests.test_more_time import DAY, FORTNIGHT, _start, waiting_until_late
from tests.test_old_pages import send
from tests.test_sender_evidence import gmail, second_round  # noqa: F401
from tests.test_sender_evidence import says as gmail_says
from tests.test_verify_relay import ACME, CLICK, world  # noqa: F401
from tests.test_waiting import confirmed_myself, link_left
from tests.test_waiting import says as they_say

VAGUE = "Can you call us?"

# Which emails show that a letter arrived --------------------------------------------------------


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("addressed", [True, False])
@pytest.mark.parametrize("known", ["confirmed", "unchecked", "unconfirmed", "failed", ""])
def test_what_shows_that_a_letter_arrived(known, addressed, named):
    origin = Origin(
        proven=True, tied=True, sender=known, addressed=addressed, latest=True, named=named
    )
    counts = addressed and known in ("confirmed", "unchecked")
    assert origin.counts is counts
    assert origin.shows_it_arrived is ((named or counts) and known != sender.FAILED)
    assert Origin.of(origin.stored()).shows_it_arrived is origin.shows_it_arrived


def test_a_late_bounce_of_last_rounds_letter_is_only_a_question(gmail):  # noqa: F811
    """It carries nothing of ours but the reference, which is in this round's letter too."""
    second_round(gmail)
    ref = gmail.case().ref
    gmail.imap.add(
        f"From: mailer-daemon@mx.example.test\r\nTo: test.person@example.org\r\n"
        f"Date: {at(START + timedelta(days=121)):%a, %d %b %Y %H:%M:%S +0000}\r\n"
        f"Message-ID: <late@mx.example.test>\r\nSubject: Undelivered [Ref {ref}]\r\n\r\n"
        f"<privacy@acme.example>: 550 5.1.1 User unknown\r\n".encode()
    )
    report = process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    assert (report.bounces, report.doubtful) == ([], ["acme Ltd"])
    assert gmail.case().status is Status.SENT
    assert waiting.unsure_bounce(gmail.profile.conn, gmail.case()) is not None


def test_a_real_bounce_of_this_rounds_letter_counts(gmail):  # noqa: F811
    second_round(gmail)
    letter = gmail.sent_to("privacy@acme.example").data
    gmail.imap.add(bounce_of(letter, "privacy@acme.example", day=at(START + timedelta(days=121))))
    assert process_inbox(gmail.profile, gmail.mailbox, gmail.brokers).bounces == ["acme Ltd"]


def test_an_extension_inside_the_14_days_counts(world):  # noqa: F811
    """After the deadline, and in the time the person's confirming gave them."""
    due = waiting_until_late(world)
    confirmed_myself(world)
    text = "Due to the complexity of your request we need a further two months."
    they_say(world, text, (due + 5 * DAY - _start(world)).days)
    assert world.case().status is Status.EXTENDED and world.case().deadline_on > due + FORTNIGHT


# What a page asks --------------------------------------------------------------------------------


def test_a_pages_question_is_one_persons(gmail, store):  # noqa: F811
    """Two people may have the same company, with the same numbers. An answer given on a page of
    one of them isn't an answer about the other."""
    case, mine = gmail.case(), gmail.profile
    asked = responses.question(mine, case)
    assert asked.startswith(f"{mine.id}.")
    assert waiting.bounce_question("aa", 3) != waiting.bounce_question("bb", 3)
    forge(gmail)
    gmail.cycle()
    from stealth_app import tasks

    (task,) = [t for t in tasks.for_profile(mine) if t.key.startswith("arrived-")]
    assert task.post["about"].startswith(f"{mine.id}.")


def test_a_reply_nobody_has_read_gets_no_complaint(gmail):  # noqa: F811
    gmail_says(gmail, VAGUE, result="pass")
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    assert gmail.case().status is Status.REPLIED
    before = len(gmail.smtp.delivered)
    with pytest.raises(engine.ComplaintNotDueError, match="has replied"):
        engine.send_complaint(gmail.profile, gmail.case(), gmail.transport)
    assert len(gmail.smtp.delivered) == before


def test_a_complaint_from_a_page_of_no_date_goes_nowhere(
    world,  # noqa: F811
    pages,  # noqa: F811
):
    world.profile.save_settings(autopilot=False, auto_complaints=False)
    go_to(world.case().deadline_on + DAY)
    world.cycle()
    action = "/cases/acme/complain"
    form = form_on(pages.get("/cases/acme").text, action)
    before = len(world.smtp.delivered)
    assert "changed=1" in send(pages, action, {**form, "about": ""}).headers["location"]
    assert len(world.smtp.delivered) == before
    assert "/jobs/" in send(pages, action, form).headers["location"]


# "I've confirmed it myself" -----------------------------------------------------------------------


def given(world):  # noqa: F811
    log = events.for_case(world.profile.conn, world.case().id)
    return ["until" in e["payload"] for e in log if e["type"] == waiting.LINK_CONFIRMED]


def link_on(world, day, link):  # noqa: F811
    link_left(world, (day - _start(world)).days, link)


def test_time_is_given_once_in_a_round(world):  # noqa: F811
    due = waiting_until_late(world)
    until = confirmed_myself(world).reply_by
    link_on(world, due + 10 * DAY, ACME + "&step=two")
    assert confirmed_myself(world).reply_by == until
    for number in range(3):
        link_on(world, due + (12 + number) * DAY, f"{ACME}&step=three{number}")
        assert confirmed_myself(world).reply_by == until
    assert given(world) == [True, False, False, False, False]


@pytest.mark.parametrize("extra", ["&utm_source=mail7", "&mc_eid=77", "&utm_id=1&ts=99"])
def test_the_same_link_tracked_differently_gives_none(world, extra):  # noqa: F811
    due = waiting_until_late(world)
    until = confirmed_myself(world).reply_by
    link_on(world, due + 10 * DAY, ACME + extra)
    assert confirmed_myself(world).reply_by == until and given(world) == [True, False]


def test_a_link_through_a_mail_service_gives_none_again(world):  # noqa: F811
    due = waiting_until_late(world)
    until = confirmed_myself(world).reply_by
    link_on(world, due + 10 * DAY, "https://u7.ct.sendgrid.net/ls/click?upn=another")
    assert confirmed_myself(world).reply_by == until and given(world) == [True, False]


def test_confirming_one_link_leaves_another_waiting(world):  # noqa: F811
    """Two emails wait, each with a link of its own. The page shows the newest."""
    link_left(world, 1, ACME + "&step=one")
    link_left(world, 2, ACME + "&step=two")
    conn = world.profile.conn
    first, second = (e.message_id for e in waiting.replies(conn, world.case()))
    assert confirmed_myself(world).status is Status.REPLIED
    assert [e.message_id for e in waiting.replies(conn, world.case())] == [first]
    assert first != second
    assert confirmed_myself(world).status is Status.SENT
    assert waiting.replies(conn, world.case()) == []


def test_a_copy_of_the_same_link_is_dealt_with_too(world):  # noqa: F811
    link_left(world, 1)
    link_left(world, 2)
    assert len(waiting.replies(world.profile.conn, world.case())) == 2
    assert confirmed_myself(world).status is Status.SENT
