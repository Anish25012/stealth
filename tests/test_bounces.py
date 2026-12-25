"""Emails that say a letter didn't arrive. One counts only if it carries something of ours that a
stranger can't know: our letter's Message-ID, or its reference. Made-up companies, no network."""

import email
import email.policy
import re
import time
from datetime import UTC, datetime, timedelta

import pytest

from stealth import rebuild
from stealth.cases import engine
from stealth.cases.state import Status, find_case
from stealth.devmail.servers import LocalImap, LocalSmtp, bounce_of, reply_to
from stealth.inbox.processor import Matcher, process_inbox
from stealth.mail.base import IncomingMail
from stealth_app import tasks, views
from tests.helpers import checked_by_gmail, read_with_gmail
from tests.test_dashboard import app, client, demo, real  # noqa: F401
from tests.test_email_notes import FAILED, email_page, pages, text_of  # noqa: F401
from tests.test_lifecycle import START, at, go_to
from tests.test_rebuild import BROKERS, FakeGmail, letter
from tests.test_reply_types import COMPANY, Site, make_world, privacy_page

DAY = "Thu, 15 Jan 2026 10:00:00 +0000"
NEW = "dpo@acme.example"
SAYS = "An email says your letter to acme Ltd didn't arrive, but Stealth couldn't match it"


@pytest.fixture
def world(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = make_world(profile, smtp, imap, site=Site(privacy_page(NEW)))
        read_with_gmail(profile)
        yield w


# The shapes mail systems really send ---------------------------------------------------------

STATUS = """Reporting-MTA: dns; mx.example.test

Final-Recipient: rfc822; {to}
Action: failed
Status: 5.1.1
Diagnostic-Code: smtp; 550 5.1.1 The email account that you tried to reach does not exist.
"""


def _report(sender, extra, parts):
    lines = [
        f"From: {sender}",
        "To: me@example.org",
        *extra,
        f"Date: {DAY}",
        "Message-ID: <bounce-1@mx.example.test>",
        "MIME-Version: 1.0",
        'Content-Type: multipart/report; report-type=delivery-status; boundary="b1"',
        "",
    ]
    for kind, body in parts:
        lines += ["--b1", f"Content-Type: {kind}", "", body]
    return "\n".join([*lines, "--b1--", ""])


def _headers(original):
    return original.partition("\n\n")[0] + "\n"


def _id(original):
    return str(email.message_from_string(original)["Message-ID"])


def gmail(to, original):
    threaded = [f"In-Reply-To: {_id(original)}", f"References: {_id(original)}"]
    return _report(
        "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
        [
            "Auto-Submitted: auto-replied",
            "Subject: Delivery Status Notification (Failure)",
            *threaded,
        ],
        [
            ("text/plain; charset=UTF-8", f"** Address not found **\n\nNot delivered to {to}."),
            ("message/delivery-status", STATUS.format(to=to)),
        ],
    )


def classic(to, original):
    return _report(
        "MAILER-DAEMON@mx.example.test (Mail Delivery System)",
        ["Subject: Undelivered Mail Returned to Sender"],
        [
            ("text/plain; charset=us-ascii", f"<{to}>: host mx said: 550 5.1.1 User unknown"),
            ("message/delivery-status", STATUS.format(to=to)),
            ("message/rfc822", original),
        ],
    )


def headers_only(to, original):
    return classic(to, _headers(original)).replace("message/rfc822", "text/rfc822-headers")


def exchange(to, original):
    html = (
        "multipart/alternative; boundary=b2",
        "--b2\nContent-Type: text/plain\n\nYour message couldn't be delivered.\n"
        f"--b2\nContent-Type: text/html\n\n<p>Your message to <b>{to}</b> couldn't be "
        "delivered.</p>\n--b2--",
    )
    return _report(
        "Microsoft Outlook <MicrosoftExchange329e71ec88ae4615bbc36ab6ce41109e@example.test>",
        ["Subject: Undeliverable: your message"],
        [
            html,
            ("message/delivery-status", STATUS.format(to=to)),
            ("text/rfc822-headers", _headers(original)),
        ],
    )


def plain(to, original):
    return (
        "From: MAILER-DAEMON@mx.example.test\nTo: me@example.org\n"
        f"Subject: Undelivered Mail Returned to Sender\nDate: {DAY}\n"
        "Message-ID: <bounce-1@mx.example.test>\n\n"
        f"I'm sorry to have to inform you that your message could not be delivered.\n\n<{to}>:\n"
        "Remote host said: 550 5.1.1 User unknown\n\n--- Below this line is a copy of the "
        f"message.\n\n{_headers(original)}"
    )


SHAPES = [gmail, classic, headers_only, exchange, plain]


def without(original, *, message_id=False, ref=False):
    """The letter with a Message-ID, or a reference, that isn't ours."""
    if message_id:
        original = original.replace(_id(original), "<made-up@example.org>")
    return re.sub("STL-[0-9A-F]{8}", "STL-00000000", original) if ref else original


def letter_to(world, address=COMPANY):
    return world.sent_to(address).data.decode().replace("\r\n", "\n")


def add(world, raw):
    raw = raw.replace("\n", "\r\n").encode()
    world.imap.add(checked_by_gmail(raw, "mx.example.test"))


# Those that count ----------------------------------------------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("carries", ["id", "reference"])
def test_a_bounce_that_carries_ours_counts(world, shape, carries):
    if (shape, carries) == (gmail, "reference"):
        pytest.skip("this short one carries only the Message-ID")
    original = without(letter_to(world), message_id=carries == "reference", ref=carries == "id")
    add(world, shape(COMPANY, original))
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.bounces == ["acme Ltd"] and report.doubtful == []
    assert world.case().status is Status.BOUNCED
    assert world.cycle().addresses.readdressed == ["acme Ltd"]
    assert world.case().contact == NEW


def test_a_folded_message_id_in_the_returned_letter_counts(world):
    original = without(letter_to(world), ref=True)
    original = original.replace("Message-ID: <", "Message-ID:\n <")
    assert "Message-ID:\n <" in original
    add(world, classic(COMPANY, original))
    assert process_inbox(world.profile, world.mailbox, world.brokers).bounces == ["acme Ltd"]


@pytest.mark.parametrize("shape", SHAPES)
def test_a_delay_is_no_bounce_whoever_it_is_from(world, shape):
    raw = shape(COMPANY, letter_to(world)).replace("5.1.1", "4.4.1").replace("550", "451")
    add(world, raw)
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.bounces == [] and report.doubtful == []
    assert world.case().status is Status.SENT


# Those that don't ----------------------------------------------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
def test_a_bounce_with_nothing_of_ours_is_only_filed_and_shown(world, pages, shape):  # noqa: F811
    before = world.case()
    add(world, shape(COMPANY, without(letter_to(world), message_id=True, ref=True)))
    report = world.cycle()
    assert report.inbox.bounces == [] and report.inbox.doubtful == ["acme Ltd"]
    assert world.case() == before and world.site.asked == []
    assert not world.profile.conn.execute("SELECT 1 FROM broker_contact_flag").fetchone()
    assert SAYS in text_of(pages.get("/cases/acme"))
    page = text_of(email_page(world, pages))
    assert "Stealth couldn't confirm who sent this." in page


def test_the_company_page_warns_about_a_forged_one_until_they_answer(world, pages):  # noqa: F811
    forge(world)
    world.cycle()
    page = pages.get("/cases/acme")
    notice = text_of(page).split(SAYS)[1][:300]
    assert FAILED in notice and "Read the email" in notice
    assert FAILED in text_of(email_page(world, pages))
    answer(world, "Thank you for your email. Can you call us?")
    world.cycle()
    assert SAYS not in text_of(pages.get("/cases/acme"))


def test_a_bounce_about_an_address_never_written_to_is_dropped(world):
    forge(world, "someone@else.example")
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.bounces == report.doubtful == []


def test_an_address_inside_another_is_not_that_companys(world):
    for number, address in enumerate((f"not-{COMPANY}", f"{COMPANY}.evil.example")):
        forge(world, address, number)
    report = process_inbox(world.profile, world.mailbox, world.brokers)
    assert report.bounces == report.doubtful == []


def test_a_long_bounce_is_read_quickly_with_many_companies(world):
    matcher = Matcher(world.profile, world.brokers)
    matcher.cases = matcher.cases * 300
    message = email.message_from_string("From: mailer-daemon@evil.example\n\n")
    for piece in (
        "<",
        "<a",
        "STL-",
        "&lt;",
        "550 5.",
        "privacy@acme.exampl ",
        "Final-Recipient:\n",
    ):
        began = time.process_time()
        assert matcher.match_bounce(message, piece * (400_000 // len(piece))) == (None, False)
        assert time.process_time() - began < 1.5, piece


# A forged one: the sender knows two public things, the person's address and a company's -------


def forge(world, address=COMPANY, number=1):
    raw = (
        "From: Mail Delivery Subsystem <mailer-daemon@evil.example>\r\nTo: me@example.org\r\n"
        f"Subject: Delivery Status Notification (Failure)\r\nDate: {DAY}\r\n"
        f"Message-ID: <{number}@evil.example>\r\n\r\n"
        f"Final-Recipient: rfc822; {address}\r\nAction: failed\r\nStatus: 5.1.1\r\n"
    )
    world.imap.add(checked_by_gmail(raw.encode(), "evil.example", "fail"))


def answer(world, text, day=2):
    day = START + timedelta(days=day)
    go_to(day)
    raw = reply_to(world.sent_to(COMPANY).data, COMPANY, text, day=at(day))
    world.imap.add(checked_by_gmail(raw, "acme.example"))


def test_a_forged_bounce_sends_no_letter(world):
    forge(world)
    world.cycle()
    assert world.bodies_to(NEW) == [] and world.site.asked == []


def test_a_forged_bounce_does_not_stop_a_case(world):
    world.site = Site({})  # their site gives no other address
    forge(world)
    world.cycle()
    assert world.case().status is Status.SENT


def test_after_a_forged_bounce_a_real_answer_is_still_recorded(world):
    forge(world)
    world.cycle()
    answer(world, "We have deleted all of your personal data.")
    world.cycle()
    assert world.case().status is Status.REMOVED
    assert [t for t in tasks.for_profile(world.profile) if t.company == "acme Ltd"] == []


def test_after_a_forged_bounce_a_missed_deadline_still_gets_its_complaint(world):
    forge(world)
    world.cycle()
    world.profile.save_settings(auto_complaints=True)
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == ["acme Ltd"]
    # Nor does one stop the step after the complaint.
    forge(world, number=2)
    world.cycle()
    assert world.case().status is Status.COMPLAINT_SENT


def test_a_forged_bounce_does_not_restart_the_deadline(world):
    before = world.case().deadline_on
    go_to(START + timedelta(days=20))
    forge(world)
    world.cycle()
    assert world.case().deadline_on == before


def test_forged_bounces_do_not_use_up_every_address(world):
    forge(world)
    world.cycle()
    forge(world, NEW, 2)
    world.cycle()
    assert world.case().status is Status.SENT


# A rebuild reads old ones again ---------------------------------------------------------------


def rebuilt(profile, shape, **changes):
    sent = letter(COMPANY, "STL-0000AAAA", datetime(2026, 1, 10, 9, tzinfo=UTC))
    raw = shape(COMPANY, without(sent.raw.decode(), **changes)).encode()
    return rebuild.rebuild(
        profile, FakeGmail([sent], [IncomingMail(raw, thread_id=sent.thread_id)]), BROKERS
    )


@pytest.mark.parametrize("shape", SHAPES)
def test_a_real_bounce_counts_again_in_a_rebuild(profile, shape):
    rebuilt(profile, shape)
    assert find_case(profile.conn, "acme").status is Status.BOUNCED


@pytest.mark.parametrize("shape", SHAPES)
def test_one_with_nothing_of_ours_is_only_filed_in_a_rebuild(profile, shape):
    report = rebuilt(profile, shape, message_id=True, ref=True)
    case = find_case(profile.conn, "acme")
    assert case.status is Status.SENT
    assert [m["kind"] for m in views.messages(profile, case)] == ["request", "unmatched_bounce"]
    assert report.cases[0].replies == 0
    lines = engine._timeline(profile, case, engine.jurisdiction_of(profile))
    assert lines[-1].endswith("didn't arrive (not confirmed)")


def test_the_stand_in_bounce_is_threaded_like_gmails():
    original = b"From: me@example.org\r\nMessage-ID: <a@example.org>\r\n\r\nHello"
    made = email.message_from_bytes(
        bounce_of(original, COMPANY, day=at(START)), policy=email.policy.default
    )
    assert made["In-Reply-To"] == made["References"] == "<a@example.org>"


# A bounce of a letter that isn't the latest -------------------------------------------------------


@pytest.fixture
def moved(world):
    """The first letter bounced, and Autopilot has written again to a new address."""
    world.cycle()
    world.first = world.sent_to(COMPANY).data
    world.imap.add(bounce_of(world.first, COMPANY, day=at(START)))
    world.cycle()
    world.cycle()
    assert world.case().status is Status.SENT and world.case().contact == NEW
    return world


def flagged(world):
    rows = world.profile.conn.execute("SELECT contact FROM broker_contact_flag").fetchall()
    return [row["contact"] for row in rows]


def of_kind(world, kind):
    rows = world.profile.conn.execute("SELECT path FROM message WHERE kind = ?", (kind,))
    return [world.profile.folder / row["path"] for row in rows]


def test_a_late_bounce_of_the_first_letter_leaves_the_new_address_alone(moved):
    moved.imap.add(bounce_of(moved.first, COMPANY, day=at(START)))
    report = process_inbox(moved.profile, moved.mailbox, moved.brokers)
    assert moved.case().status is Status.SENT and NEW not in flagged(moved)
    assert report.bounces == report.doubtful == [] and len(of_kind(moved, "bounce")) == 2
    raw = reply_to(moved.sent_to(NEW).data, NEW, "We have deleted all of your data.", day=at(START))
    moved.imap.add(checked_by_gmail(raw, "acme.example"))
    moved.cycle()
    assert moved.case().status is Status.REMOVED


def test_a_bounce_of_the_new_letter_still_counts(moved):
    moved.imap.add(bounce_of(moved.sent_to(NEW).data, NEW, day=at(START)))
    assert process_inbox(moved.profile, moved.mailbox, moved.brokers).bounces == ["acme Ltd"]
    assert moved.case().status is Status.BOUNCED and NEW in flagged(moved)


@pytest.mark.parametrize(("address", "counts"), [(NEW, True), (COMPANY, False)])
def test_a_bounce_with_only_a_reference_goes_by_the_address_it_names(moved, address, counts):
    raw = (
        f"From: mailer-daemon@mx.example.test\nTo: me@example.org\nDate: {DAY}\n"
        f"Message-ID: <late@mx.example.test>\nSubject: Undelivered [Ref {moved.case().ref}]\n\n"
        f"<{address}>: 550 5.1.1 User unknown\n"
    )
    moved.imap.add(raw.encode())
    report = process_inbox(moved.profile, moved.mailbox, moved.brokers)
    assert (report.bounces, report.doubtful) == (["acme Ltd"], []) if counts else ([], ["acme Ltd"])
    assert moved.case().status is (Status.BOUNCED if counts else Status.SENT)


def test_only_the_newest_few_that_nothing_matches_are_kept(moved):
    for i in range(12):
        moved.imap.add(
            f"From: mailer-daemon@evil.example\nTo: x@y.example\nDate: {DAY}\n"
            f"Message-ID: <{i}@evil.example>\n\n550 5.1.1 <{NEW}> no such user".encode()
        )
    process_inbox(moved.profile, moved.mailbox, moved.brokers)
    kept = of_kind(moved, "unmatched_bounce")
    assert len(kept) == 5 and all(path.exists() for path in kept)
    assert [f"<{i}@evil" in kept[i - 7].read_text() for i in range(7, 12)] == [True] * 5
    folder = kept[0].parent
    assert sum("evil.example" in p.read_text() for p in folder.iterdir()) == 5  # no stray files
    again = process_inbox(moved.profile, moved.mailbox, moved.brokers)
    assert again.doubtful == [] and of_kind(moved, "unmatched_bounce") == kept
