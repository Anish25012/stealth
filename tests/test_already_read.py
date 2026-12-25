"""Emails that were read before, by this version or an older one, and ones sent before the letter
that the company is to answer now. Neither may change anything again. Made-up companies, no
network."""

import email
import email.policy
import re
from dataclasses import replace
from datetime import timedelta
from email.utils import format_datetime

import pytest

from stealth.cases import engine
from stealth.cases.state import Status, transition
from stealth.core import clock
from stealth.devmail.servers import _Mail, bounce_of, reply_to
from stealth.inbox import classifier, parsing, processor, reread, responses, sender
from stealth_app import tasks
from tests.helpers import checked_by_gmail
from tests.test_email_notes import pages, text_of  # noqa: F401
from tests.test_inbox_safety import DELETED, answers
from tests.test_lifecycle import START, at, go_to
from tests.test_reply_types import COMPANY
from tests.test_verify_relay import ACME, CLICK, read, world  # noqa: F401

CALL = "Can you call us?"
GOT_IT = "Thank you. We have received your request and will respond within one month."

# Shapes that 0.5.0 kept as Python tidied them, which isn't how they came.
IDS = {
    "two @": b"<17364.8855@web01@mail.acme.example>",
    "comma": b"<2026.01.16,8855@acme.example>",
    "no end": b"<17364.8855@acme.example",
    "space after": b"<17364.8855@acme.example> ",
}


def arrives(world, text, message_id, day=START):  # noqa: F811
    letter = world.sent_to(COMPANY).data
    raw = checked_by_gmail(reply_to(letter, COMPANY, text, day=at(day)), "acme.example")
    raw = re.sub(rb"(?im)^Message-ID:[^\r\n]*", b"Message-ID: " + message_id, raw)
    world.imap.state.mail.append(_Mail(raw, at(day)))
    return raw


def as_an_older_version_left_it(world, raw, *, whole=True):  # noqa: F811
    """`whole`: with the very bytes on file. A copy from another mailbox differs a little."""
    kept = str(email.message_from_bytes(raw, policy=email.policy.default).get("Message-ID"))
    conn = world.profile.conn
    conn.execute("UPDATE message SET rfc_message_id = ? WHERE direction = 'in'", (kept,))
    conn.execute("DELETE FROM unreadable_mail")  # which it didn't have
    if not whole:
        world.imap.state.mail[-1].raw = b"Received: from elsewhere.example\r\n" + raw


def filed(world):  # noqa: F811
    return world.profile.conn.execute(
        "SELECT count(*) FROM message WHERE direction = 'in'"
    ).fetchone()[0]


@pytest.mark.parametrize("name", IDS)
@pytest.mark.parametrize("whole", [True, False])
def test_an_email_an_older_version_read_is_not_read_again(world, name, whole):  # noqa: F811
    raw = arrives(world, CALL, IDS[name])
    read(world)
    engine.confirm(world.profile, "acme", "removed")
    as_an_older_version_left_it(world, raw, whole=whole)
    assert read(world).replies == [] and filed(world) == 1
    assert world.case().status is Status.REMOVED
    assert "acme Ltd" not in {t.company for t in tasks.for_profile(world.profile)}


def test_one_with_an_id_nobody_could_use_is_not_read_again_either(world):  # noqa: F811
    """Its ID isn't kept at all, so another mailbox's copy is known by what it says."""
    raw = arrives(world, CALL, b"<a b@acme.example>")
    read(world)
    assert world.profile.conn.execute(
        "SELECT 1 FROM message WHERE direction = 'in' AND rfc_message_id IS NULL"
    ).fetchone()
    world.imap.state.mail.append(_Mail(b"Received: from elsewhere.example\r\n" + raw, at(START)))
    assert read(world).replies == [] and filed(world) == 1


def test_one_is_known_by_its_fingerprint_though_its_file_has_gone(world):  # noqa: F811
    raw = arrives(world, CALL, IDS["two @"])
    read(world)
    as_an_older_version_left_it(world, raw)
    (row,) = world.profile.conn.execute("SELECT path FROM message WHERE direction = 'in'")
    (world.profile.folder / row["path"]).unlink()
    assert read(world).replies == [] and filed(world) == 1


def asked_again(world):  # noqa: F811
    """The second round's letter has gone, 60 days after the first round's "deleted"."""
    for day in (91, 92):
        go_to(START + timedelta(days=day))
        world.cycle()
    assert (world.case().status, world.case().round) == (Status.SENT, 2)


@pytest.mark.parametrize(
    ("text", "status"),
    [(DELETED, Status.REPLIED), (CLICK.format(ACME), Status.REPLIED), (GOT_IT, Status.SENT)],
)
def test_an_answer_to_the_last_letter_never_settles_this_one(world, pages, text, status):  # noqa: F811
    """Whatever its ID, and though it quotes our reference, which stays the same."""
    answers(world, DELETED)
    read(world)
    late = checked_by_gmail(
        reply_to(world.sent_to(COMPANY).data, COMPANY, text, day=at(START)), "acme.example"
    )
    asked_again(world)
    world.imap.add(late)
    read(world)
    assert world.case().status is status and world.asked == []
    if status is Status.REPLIED:
        assert "before your latest letter" in text_of(pages.get("/cases/acme"))
        reading = responses.latest_reading(world.profile, world.case())
        assert reading.origin.earlier
        assert not (reading.origin.counts or reading.origin.trusted)
        reread.reread(world.profile, live=True)
        assert world.case().status is Status.REPLIED


def test_a_web_form_this_time_is_not_dated_by_last_times_letter(world):  # noqa: F811
    answers(world, DELETED)
    read(world)
    go_to(START + timedelta(days=91))
    case = transition(world.profile.conn, world.case(), Status.AWAITING_FORM)
    assert processor._letter_went(world.profile, case) == clock.now().isoformat()


def test_an_answer_to_this_letter_still_settles_it(world):  # noqa: F811
    answers(world, DELETED)
    read(world)
    asked_again(world)
    answers(world, DELETED, START + timedelta(days=92))
    read(world)
    assert world.case().status is Status.REMOVED


def test_a_clock_a_little_behind_ours_makes_no_difference(world):  # noqa: F811
    raw = reply_to(world.sent_to(COMPANY).data, COMPANY, DELETED, day=clock.now())
    raw = re.sub(
        rb"(?m)^Date:[^\r\n]*",
        b"Date: " + format_datetime(clock.now() - timedelta(minutes=3)).encode(),
        raw,
    )
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    read(world)
    assert world.case().status is Status.REMOVED


@pytest.mark.parametrize("dated", [b"", b"Date: Someday\r\n", b"Date: \xff\r\n"])
def test_an_email_with_no_date_counts_as_now(world, dated):  # noqa: F811
    raw = checked_by_gmail(
        reply_to(world.sent_to(COMPANY).data, COMPANY, DELETED, day=at(START)), "acme.example"
    )
    raw = re.sub(rb"(?m)^Date:[^\r\n]*\r\n", lambda _m: dated, raw)
    world.imap.state.mail.append(_Mail(raw, at(START)))
    read(world)
    assert world.case().status is Status.REMOVED


def test_an_old_answer_doesnt_show_that_a_letter_arrived_after_all(world):  # noqa: F811
    answers(world, DELETED)
    read(world)
    old = checked_by_gmail(
        reply_to(world.sent_to(COMPANY).data, COMPANY, CALL, day=at(START)), "acme.example"
    )
    asked_again(world)
    now = at(START + timedelta(days=92))
    world.imap.add(bounce_of(world.sent_to(COMPANY).data, COMPANY, day=now))
    read(world)
    assert world.case().status is Status.BOUNCED
    world.imap.add(old)
    read(world)
    assert world.case().status is Status.BOUNCED


# A file that has gone from this computer ---------------------------------------------------------


@pytest.mark.parametrize("which", ["in", "out"])
@pytest.mark.parametrize("text", [CALL, CLICK.format("https://acme.example/nowhere")])
def test_a_missing_file_is_said_and_nothing_stops(world, pages, which, text):  # noqa: F811
    answers(world, text)
    read(world)
    rows = world.profile.conn.execute(
        "SELECT id, path FROM message WHERE direction = ?", (which,)
    ).fetchall()
    for row in rows:
        (world.profile.folder / row["path"]).unlink()
    for url in ("/", "/needs", "/cases", "/cases/acme", "/activity", "/cases/acme/evidence.zip"):
        assert pages.get(url).status_code == 200, url
    for row in rows:
        page = pages.get(f"/cases/acme/messages/{row['id']}")
        assert page.status_code == 200
        assert "This email's file is missing from this computer." in text_of(page)
        assert "no longer matches" not in text_of(page)
    go_to(START + timedelta(days=40))
    world.cycle()


# An email outside Gmail that somebody passed on --------------------------------------------------

DOMAINS = frozenset({"acme.example"})
SPF = "spf=softfail smtp.mailfrom=bounce@acme.example"


def checked(results):
    message = email.message_from_string(
        f"Authentication-Results: mx.icloud.example; {results}\nFrom: {COMPANY}\n\nhi",
        policy=email.policy.default,
    )
    return sender.check(message, DOMAINS, frozenset())


@pytest.mark.parametrize(
    ("results", "known"),
    [
        (f"dkim=pass header.i=@acme.example; {SPF}; dmarc=pass", sender.UNCHECKED),
        (f"dmarc=pass header.from=acme.example; {SPF}", sender.UNCHECKED),
        (f"dkim=pass header.d=acme.example; {SPF}", sender.UNCHECKED),
        (f"dkim=pass header.d=evil.example; {SPF}", sender.FAILED),
        (SPF, sender.FAILED),
        (f"dkim=pass header.d=acme.example; {SPF}; dmarc=fail", sender.FAILED),
        (f"dkim=fail header.d=acme.example; {SPF}; dmarc=pass", sender.FAILED),
        (f"spf=fail (it says dmarc=pass) smtp.mailfrom=x@acme.example; {SPF}", sender.FAILED),
    ],
)
def test_a_passed_on_email_isnt_called_a_fake(results, known):
    """It takes a warning away and nothing more: no answer here is ever "confirmed"."""
    assert checked(results) == known


def test_a_passed_on_email_still_opens_no_link(world):  # noqa: F811
    """With no provider whose word counts, a sender could have written all of this."""
    account = world.profile.mail_account()
    world.profile.save_mail_account(replace(account, provider="smtp"), password="pw")
    raw = reply_to(world.sent_to(COMPANY).data, COMPANY, CLICK.format(ACME), day=at(START))
    marks = f"Authentication-Results: mx.icloud.example; dmarc=pass; {SPF}\r\n".encode()
    world.imap.add(marks + raw)
    read(world)
    assert world.asked == [] and world.case().status is Status.REPLIED
    reading = responses.latest_reading(world.profile, world.case())
    assert reading.origin.sender == sender.UNCHECKED and not reading.origin.trusted


# What can only be read in part -------------------------------------------------------------------


def two_ways(plain, html):
    return (
        "Content-Type: multipart/alternative; boundary=b\r\n\r\n--b\r\nContent-Type: text/plain"
        f"\r\n\r\n{plain}\r\n--b\r\nContent-Type: text/html\r\n\r\n{html}\r\n--b--\r\n"
    ).encode()


def test_lines_of_a_style_sheet_are_not_taken_for_headers(world):  # noqa: F811
    css = "\r\ncontent-visibility:auto;" + "margin:0;" * 60 + "\r\n"
    letter = world.sent_to(COMPANY).message
    raw = (
        f"From: {COMPANY}\r\nTo: {letter['From']}\r\nSubject: Re: {letter['Subject']}\r\n"
        f"Date: {at(START):%a, %d %b %Y %H:%M:%S} +0000\r\nMessage-ID: <1@acme.example>\r\n"
        f"In-Reply-To: {letter['Message-ID']}\r\n"
    ).encode() + two_ways(DELETED, f"<style>{css}</style><p>{DELETED}</p>")
    world.imap.state.mail.append(_Mail(checked_by_gmail(raw, "acme.example"), at(START)))
    read(world)
    assert world.case().status is Status.REMOVED


def test_the_plain_words_are_shown_when_the_rest_is_too_much(world, pages):  # noqa: F811
    letter = world.sent_to(COMPANY).message
    raw = (
        f"From: {COMPANY}\r\nTo: {letter['From']}\r\nSubject: Re: {letter['Subject']}\r\n"
        f"Date: {at(START):%a, %d %b %Y %H:%M:%S} +0000\r\nMessage-ID: <1@acme.example>\r\n"
        f"In-Reply-To: {letter['Message-ID']}\r\n"
    ).encode() + two_ways(DELETED, "<b>" * (parsing.MAX_MARKS + 1))
    world.imap.state.mail.append(_Mail(checked_by_gmail(raw, "acme.example"), at(START)))
    read(world)
    assert world.case().status is Status.REPLIED  # what wasn't read might say the opposite
    reading = responses.latest_reading(world.profile, world.case())
    assert (reading.kind, reading.confident) == (classifier.REMOVED, False)
    assert DELETED in text_of(pages.get("/cases/acme"))
