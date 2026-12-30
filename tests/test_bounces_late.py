"""Emails about a letter that didn't arrive, and what the company says before or after them. One
address can stand for several people, and mail systems can take days to give up. Made-up companies,
no network."""

import contextlib
import email
import re
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from stealth import addresses, cycle, emails, followups, unsure
from stealth.cases import engine, waiting
from stealth.cases.state import Status
from stealth.core.errors import InvalidTransitionError, MayHaveGoneError, ProfileError
from stealth.custom.blocklist import FixedBlocklist
from stealth.db import events
from stealth.devmail.servers import reply_to
from stealth.inbox import responses
from stealth.inbox.processor import InboxReport, answer_bounce, process_inbox
from stealth.mail import gmail_api
from stealth_app import dashboard, monthly, tasks, views
from stealth_app.scheduler import summary_line
from stealth_cli import main
from tests.helpers import checked_by_gmail
from tests.test_bounces import (  # noqa: F401
    COMPANY,
    DAY,
    NEW,
    SAYS,
    add,
    answer,
    answer_on_the_page,
    asked_about_it,
    classic,
    flagged,
    forge,
    gmail,
    letter_to,
    moved,
    of_kind,
    world,
)
from tests.test_daily_check import Gmail, junk
from tests.test_dashboard import app, client, demo, real  # noqa: F401
from tests.test_email_notes import pages, text_of  # noqa: F401
from tests.test_lifecycle import START, at, go_to
from tests.test_reply_types import Site

GOT_IT = "Thank you. We have received your request and will respond within one month."
CALL = "Can you call us?"
DELETED = "We have deleted all of your personal data."
BOB = "bob@acme.example"


def to_do(world):  # noqa: F811
    return [t for t in tasks.for_profile(world.profile) if t.company == "acme Ltd"]


def log(world):  # noqa: F811
    return events.for_case(world.profile.conn, world.case().id)


def reasons(world):  # noqa: F811
    return [e["payload"]["reason"] for e in log(world) if e["type"] == waiting.BOUNCE_FILED]


# A bounce that is about our letter, and changes nothing -------------------------------------------


@pytest.mark.parametrize("complained", [False, True])
def test_one_for_somebody_behind_the_address_changes_nothing(world, pages, complained):  # noqa: F811
    """privacy@ passes its email on to several people, and one of them has left."""
    answer(world, GOT_IT)
    world.cycle()
    if complained:
        world.profile.save_settings(auto_complaints=True)
        go_to(START + timedelta(days=45))
        world.cycle()
    before = world.case()
    assert before.status is (Status.COMPLAINT_SENT if complained else Status.SENT)
    add(world, classic(BOB, letter_to(world)))
    report = world.cycle()
    assert world.case() == before and not flagged(world) and world.site.asked == []
    assert report.inbox.bounces == report.inbox.doubtful == [] and to_do(world) == []
    assert len(of_kind(world, "bounce")) == 1
    assert reasons(world) == ["it was for another address, not the one Stealth wrote to"]
    page = text_of(pages.get("/cases/acme"))
    assert "but nothing changed" in page and "It was for another address" in page


@pytest.mark.parametrize("text", [GOT_IT, "Sorry, what is this about?"])
def test_one_that_comes_after_they_answered_changes_nothing(world, text):  # noqa: F811
    answer(world, text)
    process_inbox(world.profile, world.mailbox, world.brokers)
    before = world.case()
    add(world, gmail(COMPANY, letter_to(world)))
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case() == before
    if before.status is Status.SENT:
        assert reasons(world) == ["they had already answered your letter, so it arrived"]


def test_one_about_a_letter_that_went_after_their_answer_still_counts(world):  # noqa: F811
    """They had our first letter, but not the one that answers what they asked."""
    answer(world, GOT_IT)
    process_inbox(world.profile, world.mailbox, world.brokers)
    go_to(START + timedelta(days=5))
    raw = letter_to(world).replace("Message-ID: <", "Message-ID: <second-").encode()
    engine.save_message(
        world.profile,
        world.case(),
        direction="out",
        kind="response",
        raw=raw,
        rfc_message_id=str(email.message_from_bytes(raw)["Message-ID"]),
        sender="me@example.org",
        subject="My details",
    )
    add(world, gmail(COMPANY, raw.decode()))
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case().status is Status.BOUNCED


@pytest.mark.parametrize("kind", ["out of office", "failed checks"])
def test_not_every_email_shows_that_the_letter_arrived(world, kind):  # noqa: F811
    text = "I am out of the office until Monday. This is an automatic reply."
    raw = reply_to(world.sent_to(COMPANY).data, COMPANY, text, day=at(START))
    if kind == "out of office":
        raw = b"Auto-Submitted: auto-replied\r\n" + raw
    else:
        raw = raw.replace(text.encode(), GOT_IT.encode())
    world.imap.add(
        checked_by_gmail(raw, "acme.example", "fail" if kind == "failed checks" else "pass")
    )
    process_inbox(world.profile, world.mailbox, world.brokers)
    if kind == "failed checks":  # it was put to the person, who dealt with it
        assert world.case().status is Status.REPLIED
        engine.confirm(world.profile, "acme", "id_requested")
        engine.confirm(world.profile, "acme", "info_supplied")
    add(world, gmail(COMPANY, letter_to(world)))
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case().status is Status.BOUNCED and reasons(world) == []


def test_one_about_the_letter_before_changes_nothing(world):  # noqa: F811
    """Mail systems try for days: by then the complaint may have gone, and arrived."""
    first = letter_to(world)
    world.profile.save_settings(auto_complaints=True)
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == ["acme Ltd"]
    add(world, gmail(COMPANY, first))
    world.cycle()
    assert world.case().status is Status.COMPLAINT_SENT
    assert reasons(world) == ["it was about an earlier letter"]
    add(world, gmail(COMPANY, letter_to(world)).replace("bounce-1@", "bounce-2@"))
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case().status is Status.BOUNCED


@pytest.mark.parametrize(
    ("report", "counts"),
    [
        ("Final-Recipient: rfc822; {us}\nAction: failed\n", True),
        ("Final-Recipient: RFC822;{US}\nAction: failed\n", True),
        (
            "Original-Recipient: rfc822; {us}\nFinal-Recipient: rfc822; {bob}\nAction: failed\n",
            False,
        ),
        (
            "Final-Recipient: rfc822; {bob}\nOriginal-Recipient: rfc822; {us}\nAction: failed\n",
            False,
        ),
        ("Original-Recipient: rfc822; {us}\nAction: failed\n", True),
        ("Original-Recipient: rfc822; {bob}\nAction: failed\n", False),
        (
            "Final-Recipient: rfc822; {bob}\nAction: failed\n\n"
            "Final-Recipient: rfc822; {us}\nAction: failed\n",
            True,
        ),
        (
            "Final-Recipient: rfc822; {bob}\nAction: failed\n\n"
            "Final-Recipient: rfc822; {us}\nAction: relayed\n",
            False,
        ),
        ("Final-Recipient: x400; /S=privacy/O=acme/\nAction: failed\n", True),
        ("Final-Recipient:\n rfc822; {bob}\nAction: failed\n", False),
    ],
)
def test_who_a_bounce_says_the_letter_was_for(world, report, counts):  # noqa: F811
    raw = classic(COMPANY, letter_to(world))
    old = f"Final-Recipient: rfc822; {COMPANY}\nAction: failed\n"
    assert old in raw
    raw = raw.replace(old, report.format(us=COMPANY, US=COMPANY.upper(), bob=BOB))
    add(world, raw)
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case().status is (Status.BOUNCED if counts else Status.SENT)


def test_one_still_counts_when_a_letter_is_missing_from_disk(world):  # noqa: F811
    raw = gmail(COMPANY, letter_to(world))
    for row in world.profile.conn.execute("SELECT path FROM message WHERE direction = 'out'"):
        (world.profile.folder / row["path"]).unlink()
    add(world, raw)
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case().status is Status.BOUNCED


@pytest.mark.parametrize("who", ["postmaster", "mailer-daemon"])
def test_a_reply_from_the_address_that_sends_bounces_is_a_reply(world, who):  # noqa: F811
    """Some small companies' only address. Nothing in it is about an email that didn't arrive."""
    letter = world.sent_to(COMPANY).data
    raw = reply_to(letter, f"{who}@acme.example", "We will continue to try to help.", day=at(START))
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    assert process_inbox(world.profile, world.mailbox, world.brokers).replies == ["acme Ltd"]


@pytest.mark.parametrize(
    "words",
    [
        "Your message could not be delivered: this mailbox no longer exists.",
        "Your message hasn\u2019t been delivered yet. We will keep trying.",
        "Delivery to privacy@acme.example has failed.",
        "Your email to privacy@acme.example was undeliverable.",
        "Your message is delayed.",
        "451 4.4.1 The server did not answer. It will be retried.",
    ],
)
@pytest.mark.parametrize("who", ["no-reply@gateway.example", "mailer-daemon@gateway.example"])
def test_a_plain_notice_undoes_no_bounce_and_answers_nothing(world, words, who):  # noqa: F811
    """The bounce, then a notice about the same letter from the same system, in plain words."""
    letter = letter_to(world)
    add(world, classic(COMPANY, letter))
    notice = reply_to(letter.replace("\n", "\r\n").encode(), who, words, day=at(START))
    world.imap.add(checked_by_gmail(notice, "gateway.example"))
    report = world.cycle()
    assert report.inbox.replies == ([] if "daemon" in who else ["acme Ltd"])
    assert report.addresses.readdressed == ["acme Ltd"] and world.case().contact == NEW


# One that nothing ties to our letter -------------------------------------------------------------


def test_nothing_is_asked_once_they_have_answered(world, pages):  # noqa: F811
    answer(world, GOT_IT)
    world.cycle()
    forge(world)
    report = world.cycle()
    assert report.inbox.doubtful == [] and not asked_about_it(world)
    page = text_of(pages.get("/cases/acme"))
    assert SAYS in page and "They have answered your letter, so it did." in page
    world.profile.save_settings(auto_complaints=True)
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == ["acme Ltd"]
    # That is another letter, which may not arrive either.
    forge(world, number=2)
    assert world.cycle().inbox.doubtful == ["acme Ltd"] and asked_about_it(world)


def test_the_question_is_over_once_they_say_what_a_later_email_means(world):  # noqa: F811
    """The company wrote from its helpdesk, which nothing ties to our letter either."""
    forge(world)
    world.cycle()
    raw = (
        f"From: {COMPANY}\r\nTo: me@example.org\r\nSubject: Your request\r\nDate: {DAY}\r\n"
        "Message-ID: <7@acme.example>\r\n\r\nPlease send a copy of your passport to go on.\r\n"
    )
    world.imap.add(checked_by_gmail(raw.encode(), "acme.example"))
    world.cycle()
    assert world.case().status is Status.REPLIED
    engine.confirm(world.profile, "acme", "id_requested")
    engine.confirm(world.profile, "acme", "info_supplied")
    assert world.case().status is Status.SENT and not asked_about_it(world)


def test_the_check_says_to_answer_only_when_there_is_a_question(world):  # noqa: F811
    """Past the letters, a bounce changes nothing and nothing under Needs you asks about it."""
    world.profile.save_settings(auto_complaints=True)
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == ["acme Ltd"]
    go_to(START + timedelta(days=90))
    world.cycle()
    assert world.case().status is Status.ICO_READY
    forge(world)
    report = world.cycle()
    assert len(of_kind(world, "unmatched_bounce")) == 1 and not asked_about_it(world)
    assert report.inbox.doubtful == [] and "arrive" not in summary_line(report, 1)


def test_a_question_about_another_address_isnt_asked(moved):  # noqa: F811
    """It names the one that they aren't written to any more."""
    forge(moved, COMPANY)
    assert moved.cycle().inbox.doubtful == [] and not asked_about_it(moved)
    assert waiting.BOUNCE_UNSURE not in [e["type"] for e in log(moved)]


def test_the_question_is_said_wherever_a_check_is_reported(world):  # noqa: F811
    forge(world)
    report = world.cycle()
    (line,) = [x for x in dashboard._cycle_summary(report) if "didn't arrive" in x]
    assert "acme Ltd" in line and "Needs you" in line
    assert "1 email may not have arrived" in summary_line(report, 1)


def test_check_now_says_everything_the_tray_does():
    inbox = InboxReport(unreadable=1, unfinished=2, repeated=["acme Ltd"])
    report = cycle.CycleReport(inbox=inbox)
    said = " ".join(dashboard._cycle_summary(report))
    assert "1 email couldn't be read" in said and "2 emails will be tried again" in said
    assert "already been used came again from: acme Ltd" in said


def test_clicking_yes_twice_is_calm(world, pages):  # noqa: F811
    forge(world)
    world.cycle()
    pressed = answer_on_the_page(world, pages, "yes")
    answer_on_the_page(world, pages, "yes", pressed)
    assert world.case().status is Status.BOUNCED
    assert [e["type"] for e in log(world)].count(waiting.BOUNCE_ANSWERED) == 1
    with pytest.raises(ProfileError):
        answer_bounce(world.profile, "acme", bounced=False)


@pytest.mark.parametrize("bounced", [True, False])
def test_the_question_can_be_answered_from_the_command_line(world, monkeypatch, bounced):  # noqa: F811
    monkeypatch.setattr(main, "_profile", lambda *_a, **_k: nullcontext(world.profile))
    monkeypatch.setattr(main, "open_mail", lambda _p: (world.transport, world.mailbox))
    monkeypatch.setattr(main, "_brokers", lambda: world.brokers)
    forge(world)
    said = CliRunner().invoke(main.app, ["inbox"]).output
    assert "stealth bounce acme" in " ".join(said.split()) and "Nothing has changed" not in said
    done = CliRunner().invoke(main.app, ["bounce", "acme", "--yes" if bounced else "--no"])
    assert done.exit_code == 0, done.output
    assert world.case().status is (Status.BOUNCED if bounced else Status.SENT)
    assert not asked_about_it(world)


def test_the_monthly_report_lists_the_question(world):  # noqa: F811
    forge(world)
    world.cycle()
    go_to(START + timedelta(days=1))
    month = monthly.Month(2026, 1)
    listed = [line.name for line in monthly.build(world.profile, month).needs]
    assert listed == ["acme Ltd"]
    # A finished month says how it ended, whatever has been said since.
    go_to(START + timedelta(days=25))
    answer_bounce(world.profile, "acme", bounced=False)
    assert [line.name for line in monthly.build(world.profile, month).needs] == ["acme Ltd"]
    assert monthly.build(world.profile, monthly.Month(2026, 2)).needs == []


# Nothing goes to them while it waits -------------------------------------------------------------


def test_no_follow_up_goes_while_the_question_waits(world, monkeypatch):  # noqa: F811
    forge(world)
    world.cycle()
    reading = Mock(origin=Mock(counts=True), notice=False)
    monkeypatch.setattr(responses, "latest_reading", lambda *_a: reading)
    monkeypatch.setattr(followups, "_kind", lambda *_a: "info")
    monkeypatch.setattr(followups, "_phone", lambda *_a: False)
    assert followups.due(world.profile) == []
    answer_bounce(world.profile, "acme", bounced=False)
    assert [f.kind for f in followups.due(world.profile)] == ["info"]


def test_no_note_about_another_address_goes_while_the_question_waits(world):  # noqa: F811
    person = world.profile.person()
    forge(world)
    world.cycle()
    world.profile.save_person(replace(person, emails=[*person.emails, "third@example.org"]))
    assert emails.queue(world.profile, [world.case().id], actor="you")
    before = len(world.bodies_to(COMPANY))
    world.cycle()
    assert len(world.bodies_to(COMPANY)) == before
    answer_bounce(world.profile, "acme", bounced=False)
    world.cycle()
    assert len(world.bodies_to(COMPANY)) == before + 1  # it was only put off


# Another address ---------------------------------------------------------------------------------


def test_what_is_said_of_an_address_that_stopped_working(world):  # noqa: F811
    world.site = Site({})
    world.profile.save_settings(autopilot=False)
    add(world, gmail(COMPANY, letter_to(world)))
    process_inbox(world.profile, world.mailbox, world.brokers)

    def text():
        (task,) = to_do(world)
        assert task.group == tasks.OPTIONAL
        return task.text

    assert "turn on Autopilot" in text() and "no other" not in text()
    world.profile.save_settings(autopilot=True)
    assert "Stealth looks on its website" in text()
    world.cycle()
    assert world.site.asked and "found no other" in text()


# Letters and answers that cross ------------------------------------------------------------------


def lined_up_for_a_new_address(world):  # noqa: F811
    add(world, classic(COMPANY, letter_to(world)))
    process_inbox(world.profile, world.mailbox, world.brokers)
    lookups = addresses.Lookups(world.site, FixedBlocklist())
    assert addresses.run(world.profile, world.brokers, lookups).readdressed == ["acme Ltd"]


def test_an_answer_doesnt_call_off_a_new_letter_that_may_have_gone(world, monkeypatch):  # noqa: F811
    """The connection broke while it was being handed over: only the person can say."""
    lined_up_for_a_new_address(world)
    go_to(START + timedelta(days=1))
    monkeypatch.setattr(world.transport, "send", Mock(side_effect=OSError("cut off")))
    with contextlib.suppress(MayHaveGoneError):
        world.cycle()
    monkeypatch.undo()
    before = world.case()
    assert before.status is Status.QUEUED and before.contact == NEW
    answer(world, CALL)
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case() == before
    (doubt,) = unsure.find(world.profile)
    unsure.it_went(world.profile, doubt)
    assert world.case().status is Status.REPLIED  # and their answer is there to read


def asked_again(world):  # noqa: F811
    """The first round ended in "deleted", and this round's letter has gone. Returns an answer
    to the first letter that only arrives now: it carries our reference, which hasn't changed."""
    late = reply_to(world.sent_to(COMPANY).data, COMPANY, CALL, day=at(START))
    answer(world, DELETED)
    for day in (3, 100, 101):
        go_to(START + timedelta(days=day))
        world.cycle()
    assert (world.case().status, world.case().round) == (Status.SENT, 2)
    return checked_by_gmail(late, "acme.example")


def test_an_answer_from_before_the_letter_doesnt_show_that_it_arrived(world):  # noqa: F811
    world.site = Site({})
    late = asked_again(world)
    add(world, classic(COMPANY, letter_to(world)))
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case().status is Status.BOUNCED
    world.imap.add(late)
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert world.case().status is Status.BOUNCED and flagged(world) == [COMPANY]


def test_an_answer_from_before_the_letter_doesnt_settle_the_question(world):  # noqa: F811
    late = asked_again(world)
    world.imap.add(late)  # filed first, so that the case is only waiting for its answer
    process_inbox(world.profile, world.mailbox, world.brokers)
    case = world.case()
    assert waiting.bounces(world.profile.conn, case) == waiting.Bounces()
    forge(world)
    process_inbox(world.profile, world.mailbox, world.brokers)
    assert waiting.bounces(world.profile.conn, world.case()).asked


def test_a_new_letter_starts_the_question_afresh(world):  # noqa: F811
    """They said no about the first letter, which says nothing about the one to a new address."""
    forge(world)
    world.cycle()
    answer_bounce(world.profile, "acme", bounced=False)
    lined_up_for_a_new_address(world)
    world.cycle()
    assert (world.case().status, world.case().contact) == (Status.SENT, NEW)
    assert not asked_about_it(world)
    forge(world, NEW, number=2)
    assert world.cycle().inbox.doubtful == ["acme Ltd"] and asked_about_it(world)


def test_no_new_address_is_looked_for_while_mail_is_left(world, monkeypatch):  # noqa: F811
    """What they wrote may be in the mail that hasn't been read."""
    bounce = checked_by_gmail(
        classic(COMPANY, letter_to(world)).replace("\n", "\r\n").encode(), "mx.example.test"
    )
    world.mailbox = gmail_api.GmailApiMailbox(Gmail([bounce, junk(0), junk(1)]))
    monkeypatch.setattr(gmail_api, "MAX_MESSAGES", 2)
    report = world.cycle()
    assert report.inbox.bounces == ["acme Ltd"] and report.inbox.left == 1
    assert report.addresses.readdressed == [] and world.site.asked == []
    assert world.cycle().addresses.readdressed == ["acme Ltd"]


# A reply to a letter that bounced ----------------------------------------------------------------


def helpdesk(world, text=CALL, number=9):  # noqa: F811
    """From the company's own domain, with nothing that ties it to our letter."""
    raw = (
        f"From: help@acme.example\r\nTo: me@example.org\r\nSubject: Your request\r\nDate: {DAY}\r\n"
        f"Message-ID: <{number}@acme.example>\r\n\r\n{text}\r\n"
    )
    world.imap.add(checked_by_gmail(raw.encode(), "acme.example"))
    return process_inbox(world.profile, world.mailbox, world.brokers)


def test_an_untied_reply_after_a_bounce_is_the_persons(world, pages):  # noqa: F811
    world.site = Site({})
    due = world.case().deadline_on
    add(world, gmail(COMPANY, letter_to(world)))
    world.cycle()
    assert views.outcomes_for(world.case()) == []
    helpdesk(world)
    assert world.case().status is Status.BOUNCED  # nothing ties it to our letter
    (task,) = to_do(world)
    assert task.group == tasks.DECISION and "nothing you need to do" not in task.text
    assert 'value="removed"' in pages.get("/cases/acme").text
    assert engine.confirm(world.profile, "acme", "id_requested").status is Status.ID_REQUESTED
    after = engine.confirm(world.profile, "acme", "info_supplied")
    assert (after.status, after.deadline_on >= due) == (Status.SENT, True)
    assert not flagged(world) and to_do(world) == []


def test_a_bounced_case_with_no_reply_still_cant_be_answered(world):  # noqa: F811
    add(world, gmail(COMPANY, letter_to(world)))
    process_inbox(world.profile, world.mailbox, world.brokers)
    with pytest.raises(InvalidTransitionError):
        engine.confirm(world.profile, "acme", "removed")
    assert world.case().status is Status.BOUNCED and flagged(world)


# An email after a company was settled ------------------------------------------------------------


def test_a_reply_after_it_was_settled_is_shown_until_they_open_it(world, pages):  # noqa: F811
    answer(world, DELETED)
    world.cycle()
    assert world.case().status is Status.REMOVED and to_do(world) == []
    helpdesk(world, "Sorry, we can't find your account after all. Can you call us?")
    (task,) = to_do(world)
    assert task.group == tasks.OPTIONAL and "wrote again after this was settled" in task.text
    assert world.case().status is Status.REMOVED
    page = pages.get("/needs")
    assert "wrote again after this was settled" in text_of(page)
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
    sent = pages.post(
        task.href, data={"csrf": csrf, **task.post}, headers={"origin": str(pages.base_url)}
    )
    assert sent.status_code == 303 and "/messages/" in sent.headers["location"]
    assert CALL in text_of(pages.get(sent.headers["location"]))
    assert "You read an email they sent later" in text_of(pages.get("/cases/acme"))
    assert to_do(world) == []
    helpdesk(world, GOT_IT, number=11)  # which needs nothing, and brings nothing back
    assert to_do(world) == []
    helpdesk(world, number=10)  # another one is another thing to read
    assert len(to_do(world)) == 1
    go_to(world.case().next_action_on + timedelta(days=31))
    world.cycle()  # and asking them again is the end of it
    assert world.case().round == 2 and to_do(world) == []


def test_an_acknowledgement_after_it_was_settled_is_only_filed(world):  # noqa: F811
    answer(world, DELETED)
    world.cycle()
    answer(world, GOT_IT, day=3)
    report = world.cycle()
    assert report.inbox.replies == [] and to_do(world) == []
    assert len(of_kind(world, "reply")) == 2
