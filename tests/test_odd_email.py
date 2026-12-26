"""Emails built to stop Stealth reading, or to keep it busy. Anyone can send one, so each must cost
a moment, stop nothing else, and never be tried again. Made-up companies, no network."""

import logging
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlcipher3
from fastapi.testclient import TestClient

from stealth import cycle, rebuild
from stealth.cases.state import Status, find_case
from stealth.core import clock
from stealth.core.watch import Stopped
from stealth.devmail.servers import _Mail, reply_to
from stealth.inbox import parsing, processor, responses, sender
from stealth.inbox.processor import InboxReport, Matcher, handle
from stealth.mail.base import IncomingMail
from stealth_app import tasks
from stealth_app.scheduler import COULDNT_FINISH, STARTUP_GRACE, Scheduler, summary_line
from stealth_app.server import create_app
from stealth_app.workspace import RealWorkspace
from tests.helpers import checked_by_gmail, email_broker, registry
from tests.test_inbox_safety import DELETED, ME, answers, parser_gives_up  # noqa: F401
from tests.test_lifecycle import START, at
from tests.test_rebuild import BROKERS, FakeGmail, letter, reply
from tests.test_scheduler import MONDAY_10AM, Workspace, make_profile, servers  # noqa: F401
from tests.test_verify_relay import read, world  # noqa: F401

STRANGER, COMPANY = b"From: x@evil.example\r\n", b"From: privacy@acme.example\r\n"
REST = f"Date: {at(START):%a, %d %b %Y %H:%M:%S} +0000\r\nTo: {ME}\r\n".encode()


def nested(depth):
    raw = b""
    for i in range(depth):
        raw += b"Content-Type: multipart/mixed; boundary=b%d\r\n\r\n--b%d\r\n" % (i, i)
    return raw + b"Content-Type: text/plain\r\n\r\nhi"


ODD = {
    "one star": b"Content-Type: text/plain; a*\r\n\r\nhi",
    "brackets": b"Content-Type: text/plain; " + b"(" * 1_900 + b"\r\n\r\nhi",
    "more brackets": b"Content-Type: text/plain; " + b"(" * 20_000 + b"\r\n\r\nhi",
    "parts in parts": nested(1_000),
    "emails in emails": b"Content-Type: message/rfc822\r\n\r\n" * 1_000 + b"\r\nhi",
    "semicolons": b"Content-Type: text/plain" + b";" * 10_000 + b"\r\n\r\nhi",
    "folded semicolons": b"Content-Type: text/plain" + b";\r\n " * 5_000 + b"\r\n\r\nhi",
    "many parts": b"Content-Type: multipart/mixed; boundary=b\r\n\r\n"
    + (b"--b\r\nContent-Type: text/plain" + b"; a=b" * 30 + b"\r\n\r\nhi\r\n") * 1_000,
    "lone returns": b"Content-Type: multipart/mixed; boundary=b\r\r"
    + (b"--b\rContent-Type: text/plain" + b"; a=b" * 30 + b"\r\rhi\r") * 1_000,
}


def arrives(world, raw):  # noqa: F811
    """Straight into the mailbox: the fake server's own `add` reads the email too."""
    world.imap.state.mail.append(_Mail(raw, at(START)))


def remembered(world):  # noqa: F811
    return world.profile.conn.execute("SELECT count(*) FROM unreadable_mail").fetchone()[0]


def matcher(world):  # noqa: F811
    return Matcher(world.profile, world.brokers)


# One email at a time ------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ODD)
def test_an_odd_email_from_a_stranger_is_counted_once_and_never_tried_again(
    world,  # noqa: F811
    name,
    monkeypatch,
):
    arrives(world, STRANGER + REST + ODD[name])
    answers(world, DELETED)
    began = time.process_time()
    report = read(world)
    assert time.process_time() - began < 5
    assert world.case().status is Status.REMOVED  # the real reply after it was read
    assert report.unreadable == 1 and report.unfinished == 0
    assert "1 email couldn't be read" in summary_line(cycle.CycleReport(inbox=report), 0)
    assert remembered(world) == 2  # both, so that neither is downloaded again

    monkeypatch.setattr(parsing, "parse", None)  # neither of them is opened a second time
    again = read(world)
    assert (again.unreadable, again.unfinished, again.unmatched) == (0, 0, 0)


@pytest.mark.parametrize("name", ODD)
def test_an_odd_email_from_a_company_goes_to_the_person_once(world, name):  # noqa: F811
    arrives(world, COMPANY + REST + ODD[name])
    assert read(world).replies == ["acme Ltd"]
    assert world.case().status is Status.REPLIED
    reading = responses.latest_reading(world.profile, world.case())
    assert reading.unreadable and not reading.origin.counts
    found = tasks.for_profile(world.profile, brokers=world.brokers)
    (task,) = [t for t in found if t.company == "acme Ltd"]
    assert "Stealth couldn't read the email" in task.text
    assert read(world).replies == []


@pytest.mark.parametrize("checks", ["pass", "fail"])
def test_an_odd_email_with_only_our_id_in_its_headers_is_matched(world, parser_gives_up, checks):  # noqa: F811
    """Nothing in what it says can be read, so its headers are all there is to go by."""
    ours = str(world.sent_to("privacy@acme.example").message["Message-ID"]).encode()
    raw = (
        STRANGER
        + REST
        + b"In-Reply-To: "
        + ours
        + b"\r\nContent-Type: text/html\r\n\r\n<p>Hello <![1"
    )
    arrives(world, checked_by_gmail(raw, "evil.example", checks))
    assert read(world).replies == ["acme Ltd"]
    reading = responses.latest_reading(world.profile, world.case())
    origin = reading.origin
    assert reading.unreadable and origin.proven and not origin.counts
    assert (origin.sender == sender.FAILED) is (checks == "fail")


def test_brackets_in_from_are_only_that_email(world):  # noqa: F811
    arrives(world, b"From: x@evil.example " + b"(" * 500 + b")" * 500 + b"\r\n" + REST + b"\r\nhi")
    answers(world, DELETED)
    assert read(world).unreadable == 1
    assert world.case().status is Status.REMOVED


def test_an_odd_email_with_a_reference_goes_to_the_person(world):  # noqa: F811
    raw = b"Subject: Re: [Ref " + world.case().ref.encode() + b"]\r\n"
    arrives(world, STRANGER + raw + REST + ODD["one star"])
    assert read(world).replies == ["acme Ltd"]


def test_a_reply_dated_the_year_9999_counts_as_sent_today(world):  # noqa: F811
    letter_sent = world.sent_to("privacy@acme.example").data
    raw = checked_by_gmail(
        reply_to(letter_sent, "privacy@acme.example", DELETED, day=at(START)), "acme.example"
    )
    raw = b"\r\n".join(
        b"Date: Fri, 31 Dec 9999 23:59:59 -2300" if line.startswith(b"Date:") else line
        for line in raw.split(b"\r\n")
    )
    arrives(world, raw)
    assert read(world).unreadable == 0
    assert world.case().status is Status.REMOVED


def test_many_parts_share_one_limit_on_their_words(world):  # noqa: F811
    """The limit used to be on each part: four of these took 27 seconds."""
    part = b"--b\r\nContent-Type: text/html\r\n\r\n<p>click the link to confirm your removal "
    part += b"request</p>" + b"<" * 400_000 + b"\r\n"
    raw = COMPANY + REST + b"Content-Type: multipart/mixed; boundary=b\r\n\r\n" + part * 4
    began = time.process_time()
    handle(world.profile, matcher(world), raw, InboxReport())
    assert time.process_time() - began < 3
    message = parsing.parse(raw.replace(b"<" * 400_000, b"a" * 400_000))
    words = parsing.texts(message)
    assert sum(len(text) for _kind, text in words) == parsing.MAX_HTML + 1


BOUNCED = b"Content-Type: multipart/report; report-type=delivery-status; boundary=B\r\n\r\n--B\r\n"
BOUNCED += b"Content-Type: message/delivery-status\r\n\r\nStatus: 5.1.1\r\n--B--\r\n"


@pytest.mark.parametrize(
    "raw",
    [
        STRANGER + REST + b"\r\nhello",
        STRANGER + REST + BOUNCED,
        COMPANY + REST + BOUNCED,
        b"From: " + ME.encode() + b"\r\n" + REST + b"\r\nhello",
    ],
    ids=["stranger", "bounce", "their bounce", "from me"],
)
def test_an_email_that_comes_to_nothing_is_read_only_once(world, monkeypatch, raw):  # noqa: F811
    """Some take seconds to read, and anybody can send thousands of them."""
    handle(world.profile, matcher(world), raw, InboxReport())
    monkeypatch.setattr(parsing, "parse", None)
    report = InboxReport()
    handle(world.profile, matcher(world), raw, report)
    assert remembered(world) == 1 and report == InboxReport()


# The limits, each by itself -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        (b"\r\n" + b"a" * parsing.MAX_BYTES, "too big"),
        (b"\r\n" + b"\r\n" * (parsing.MAX_LINES + 1), "too many lines"),
        (b"\r\n" + b"--\r\n" * (parsing.MAX_BOUNDARIES + 1), "too many parts"),
        (b"X: a\r\n" * (parsing.MAX_HEADERS + 1) + b"\r\n", "headers too long"),
        (b"X: a" + b"\r\n a" * 30_000 + b"\r\n\r\n", "headers too long"),
        (b"Content-Type: a/b; c=" + b"d" * 2_000 + b"\r\n\r\n", "description"),
        (b"Content-Type: a/b" + b";" * 41 + b"\r\n\r\n", "description"),
        (b"Content-Type: a/b; c=" + b'"' * 81 + b"\r\n\r\n", "description"),
        ((b"Content-Type: a/b; c=" + b"d" * 1_900 + b"\r\n") * 3, "description"),
        (
            b"Content-Type: message/rfc822\r\n\r\n"
            b"Content-Type: a/b; c=" + b"d" * 2_000 + b"\r\n\r\nhi",
            "description",
        ),
        (nested(13), "too deep"),
        (
            b"Content-Type: multipart/mixed; boundary=b\r\n\r\n" + b"--b\r\n\r\nhi\r\n" * 201,
            "too many parts",
        ),
    ],
    ids=[
        "size", "lines", "boundaries", "headers", "one header", "one description", "semicolons",
        "quotes", "descriptions", "an email inside", "depth", "parts",
    ],
)  # fmt: skip
def test_an_email_like_no_real_one_is_refused(raw, why):
    with pytest.raises(parsing.RefusedError, match=why):
        parsing.parse(raw)


def test_an_ordinary_big_email_is_read():
    """A chain of forwards, a photo or two, long file names and a crowd in To."""
    names = b", ".join(b"Person %d <person%d@example.org>" % (i, i) for i in range(500))
    name = b"%E6%96%87" * 60 + b".pdf"
    raw = (
        COMPANY + b"To: " + names + b"\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
        b"--b\r\nContent-Type: text/plain\r\n\r\nYour data is attached.\r\n"
        b"--b\r\nContent-Type: application/pdf; name*=utf-8''" + name + b"\r\n"
        b"Content-Disposition: attachment; filename*=utf-8''" + name + b"\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + (b"A" * 76 + b"\r\n") * 150_000
        + b"--b--\r\n"
    )
    message = parsing.parse(raw)
    assert parsing.texts(message) == [("text/plain", "Your data is attached.")]
    assert parsing.parse(nested(8)).is_multipart()


def test_what_a_part_says_it_is_is_worked_out_once(monkeypatch):
    message = parsing.parse(b"Content-Type: text/html; charset=utf-8\r\n\r\nhi")
    first = message.get("content-type")
    assert message["Content-Type"] is first and message.get_content_type() == "text/html"


@pytest.mark.parametrize(
    ("line", "address"),
    [
        (b"From: A <privacy@acme.example>", "privacy@acme.example"),
        (b'from: "x@y.example" <Privacy@Acme.Example>', "privacy@acme.example"),
        (b"From: privacy@acme.example (((", "privacy@acme.example"),
        (b"From:\r\n privacy@acme.example", "privacy@acme.example"),
        (b"Subject: From: x@y.example", ""),
        (b"\xff\xfe\x00", ""),
        (b"", ""),
    ],
)
def test_the_sender_of_an_email_nobody_reads(line, address):
    assert parsing.top_sender(line + b"\r\n\r\nFrom: body@acme.example") == address


# What is remembered -------------------------------------------------------------------------------


def test_only_the_newest_fingerprints_are_kept(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(processor, "KEPT_FINGERPRINTS", 3)
    emails = [STRANGER + REST + b"X: %d\r\n" % n + ODD["one star"] for n in range(5)]
    report = InboxReport()
    for raw in emails:
        handle(world.profile, matcher(world), raw, report)
    assert remembered(world) == 3 and report.unreadable == 5
    handle(world.profile, matcher(world), emails[0], report)  # forgotten: refused once more
    handle(world.profile, matcher(world), emails[0], report)
    assert remembered(world) == 3 and report.unreadable == 6


def test_nothing_of_a_strangers_email_is_kept_but_its_fingerprint(world, caplog):  # noqa: F811
    with caplog.at_level(logging.DEBUG):
        handle(
            world.profile,
            matcher(world),
            STRANGER + REST + ODD["one star"],
            InboxReport(),
            mailbox_id="18f0",
        )
    row = dict(world.profile.conn.execute("SELECT * FROM unreadable_mail").fetchone())
    assert len(row["sha256"]) == 64 and row["mailbox_id"] == "18f0"
    assert set(row) == {"id", "sha256", "mailbox_id", "seen_at", "matched_against"}
    assert row["matched_against"] is None
    assert "evil" not in caplog.text and ME not in caplog.text


@pytest.mark.parametrize(
    "trouble",
    [Stopped("let go of"), sqlcipher3.OperationalError("database is locked"), OSError("disk")],
    ids=["stopped", "busy", "disk"],
)
def test_trouble_that_is_not_the_emails_is_not_held_against_it(
    world,  # noqa: F811
    monkeypatch,
    trouble,
):
    answers(world, DELETED)

    def fails(*args, **kwargs):
        raise trouble

    with monkeypatch.context() as patch:
        patch.setattr(processor, "_record", fails)
        if isinstance(trouble, OSError):
            assert read(world).unfinished == 1
        else:
            with pytest.raises(type(trouble)):
                read(world)
    assert remembered(world) == 0
    read(world)
    assert world.case().status is Status.REMOVED


def test_a_failure_while_filing_is_that_emails_alone(world, monkeypatch):  # noqa: F811
    def fails(*args, **kwargs):
        raise RecursionError

    arrives(world, STRANGER + REST + ODD["one star"])
    answers(world, DELETED)
    monkeypatch.setattr(processor, "_cant_read", fails)
    report = read(world)
    assert report.unfinished == 1 and world.case().status is Status.REMOVED
    assert "1 email will be tried again" in summary_line(cycle.CycleReport(inbox=report), 0)


# One person at a time -----------------------------------------------------------------------------


def test_one_persons_trouble_never_stops_anothers_check(store, servers, monkeypatch):  # noqa: F811
    smtp, imap = servers
    ids = [make_profile(store, smtp.port, imap.port, name=name) for name in ("First", "Second")]
    bad = store.list_ids()[0]
    clock.set_time(MONDAY_10AM)
    real = cycle.run_cycle

    def run(profile, *args, **kwargs):
        if profile.id == bad:
            raise RecursionError
        return real(profile, *args, **kwargs)

    monkeypatch.setattr(cycle, "run_cycle", run)
    said, now = [], [MONDAY_10AM]
    scheduler = Scheduler(
        Workspace(store, registry(email_broker("acme"))),
        notify=lambda title, text: said.append(text),
        now=lambda: now[0],
    )
    scheduler.started -= STARTUP_GRACE
    outcomes = {o.profile_id: o for o in scheduler.tick()}
    assert set(outcomes) == set(ids)
    assert [o.ran for i, o in outcomes.items() if i != bad] == [True]
    assert not outcomes[bad].ran and outcomes[bad].result == COULDNT_FINISH
    with store.open(bad) as profile:
        assert profile.settings().last_auto_result == COULDNT_FINISH
        assert profile.settings().last_auto_run is None  # today's check isn't used up
    assert said.count(COULDNT_FINISH) == 1
    now[0] = MONDAY_10AM.replace(minute=45)
    assert bad in {o.profile_id for o in scheduler.tick()}  # tried again
    assert said.count(COULDNT_FINISH) == 1  # and said only once
    monkeypatch.setattr(cycle, "run_cycle", real)
    now[0] = MONDAY_10AM.replace(hour=12)
    scheduler.tick()
    with store.open(bad) as profile:
        assert profile.settings().last_auto_result != COULDNT_FINISH


# Rebuilding ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ODD)
def test_a_rebuild_goes_on_past_odd_emails(profile, name):
    october = datetime(2026, 10, 1, 10, tzinfo=UTC)
    clock.set_time(datetime(2026, 12, 6, tzinfo=UTC))
    odd = IncomingMail(
        STRANGER + b"Date: Fri, 02 Oct 2026 10:00:00 +0000\r\n" + ODD[name], sent=True
    )
    never = IncomingMail(
        COMPANY + b"Date: Fri, 31 Dec 9999 23:59:59 -2300\r\nSubject: Hi\r\n\r\nWe deleted it.",
        sent=True,
    )
    gmail = FakeGmail(
        [odd, never, letter("privacy@acme.example", "STL-0000AAAA", october)],
        [
            odd,
            never,
            reply("dpo@acme.example", "STL-0000AAAA", october.replace(day=5), DELETED),
        ],
    )
    rebuild.rebuild(profile, gmail, BROKERS)
    case = find_case(profile.conn, "acme")
    assert case.status is Status.REMOVED and case.last_request_on == october.date()


# The pages ----------------------------------------------------------------------------------------


@pytest.fixture
def client(store):
    token, port = "t" * 43, 50124
    app = create_app(token, port, workspace=RealWorkspace(store))
    found = TestClient(app, base_url=f"http://127.0.0.1:{port}", follow_redirects=False)
    assert found.get("/auth", params={"t": token}).status_code == 303
    return found


@pytest.mark.parametrize(
    ("header", "shown"),
    [
        (b"To: " + ME.encode() + b" " + b"(" * 500 + b")" * 500, ME),
        (b"Subject: " + b"(" * 3_000, "((("),
        (b"Subject: =?utf-8?b?" + b"=?" * 500, "acme"),
        (b"Date: Fri, 31 Dec 9999 23:59:59 -2300", "9999"),
        (b"Date: Fri, 31 Dec 99999999999999999999 23:59:59 +0000", "acme"),
        (b"Date: Fri, 31 Dec 2026 23:59:59 +9999999999999999999999", "acme"),
        (b"Content-Type: text/plain; charset=undefined", "About your data"),
        (b"Content-Type: text/plain; a*", "Stealth couldn&#39;t read this email"),
        (b"Content-Type: text/plain" + b";" * 9_000, "Stealth couldn&#39;t read this email"),
    ],
    ids=["to", "subject", "encoded", "9999", "far off", "zone", "charset", "star", "semicolons"],
)
def test_every_page_opens_with_an_odd_email_on_file(world, client, header, shown):  # noqa: F811
    lead = COMPANY + b"Message-ID: <odd@evil.example>\r\n"
    arrives(world, lead + header + b"\r\n\r\nAbout your data.\r\n")
    read(world)
    assert world.case().status is Status.REPLIED
    number = responses.latest_reading(world.profile, world.case()).message_id
    for url in ("/", "/needs", "/cases/acme"):
        assert client.get(url).status_code == 200, url
    page = client.get(f"/cases/acme/messages/{number}")
    assert page.status_code == 200 and shown in page.text


def test_every_email_from_outside_is_read_in_one_place():
    """Python's own parser is used directly only on letters Stealth wrote."""
    ours = {"engine.py", "emails.py", "responses.py", "demo.py", "servers.py", "processor.py"}
    source = Path(parsing.__file__).parents[2]
    found = {
        path.name
        for path in source.rglob("*.py")
        if "message_from_bytes(" in path.read_text(encoding="utf-8")
    }
    assert found == ours  # in processor.py: `_letters`, the person's own
