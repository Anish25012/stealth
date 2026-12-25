"""One company, one email or one website must never cost the rest of the daily check, and a check
that hasn't read all the mail says nothing about who hasn't answered. Made-up companies, no
network."""

import base64
import json
import re
import time
import urllib.parse
from dataclasses import replace
from datetime import timedelta
from email.message import EmailMessage
from unittest.mock import Mock

import pytest

from stealth import addresses, cycle, emails, followups, reach, senders
from stealth.cases import engine
from stealth.cases.fence import keep_to
from stealth.cases.state import MovedOnError, Status, transition
from stealth.core.errors import MailConnectionError, MayHaveGoneError
from stealth.core.watch import Stopped
from stealth.custom.blocklist import FixedBlocklist
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp, reply_to
from stealth.inbox import processor, responses
from stealth.inbox.processor import MORE_MAIL, InboxReport, Matcher, handle
from stealth.mail import gmail_api
from stealth.mail.base import LETTERS, thread_under
from stealth.profiles.models import PROVIDERS, provider_account
from stealth_app.scheduler import summary_line
from tests.helpers import checked_by_gmail, email_broker, registry
from tests.test_email_notes import pages, text_of  # noqa: F401
from tests.test_inbox_safety import DELETED, ME, form_email
from tests.test_lifecycle import START, World, at, go_to
from tests.test_reach import BROKERS as FORMS
from tests.test_reach import HOME, waiting  # noqa: F401
from tests.test_reply_types import Site
from tests.test_verify_relay import read, world  # noqa: F401

ACME = "privacy@acme.example"
ASKS = "Please provide proof of your identity so that we can deal with your request."
DETAILS = "Please provide additional information: which email address did you use with us?"

# An email's own ID ------------------------------------------------------------------------------

ODD_IDS = {
    "encoded": rb"<=?unicode_escape?q?\ud800?=@x.test>",
    "form feed": b"<a\x0cb@x.test>",
    "separator": b"<a\x1cb@x.test>",
    "line separator": "<a\u2028b@x.test>".encode(),
    "spaces": b"<a b@x.test>",
    "too long": b"<" + b"a" * 251 + b">",
}


def says(text, message_id, sender=ACME):
    return (
        f"From: {sender}\r\nTo: {ME}\r\nSubject: Your request\r\n"
        "Date: Thu, 15 Jan 2026 10:00:00 +0000\r\nMessage-ID: "
    ).encode() + (message_id + b"\r\n\r\n" + text.encode() + b"\r\n")


@pytest.mark.parametrize("name", ODD_IDS)
def test_an_odd_id_is_neither_kept_nor_answered_to(world, pages, name):  # noqa: F811
    world.imap.add(says(ASKS, ODD_IDS[name]))
    read(world)
    assert world.case().status is Status.REPLIED
    kept = responses.latest_reading(world.profile, world.case()).rfc_message_id
    assert kept is None or name == "encoded"  # it has the right shape, but Python alters it
    answer = responses.response_message(world.profile, world.case(), "id")
    assert answer["In-Reply-To"] is None and answer["References"] is None
    assert pages.get("/cases/acme").status_code == 200


@pytest.mark.parametrize("odd", ["<a b@x.test>", f"<{'a' * 251}>", "<a\u2028b@x.test>", "a@x.test"])
def test_an_odd_id_kept_by_an_older_version_is_not_answered_to(odd):
    letter = EmailMessage(policy=LETTERS)
    thread_under(letter, odd)
    assert letter.keys() == []


@pytest.mark.parametrize(
    "message_id",
    ["<CAHk=abc+1@mail.example>", "<" + "A1b2-" * 30 + "@eurprd02.prod.outlook.example>"],
)
def test_an_ordinary_id_is_answered_to_exactly(message_id):
    """Python would encode a long one, as Outlook's are, and it would match nothing."""
    message = EmailMessage(policy=LETTERS)
    thread_under(message, message_id)
    lines = message.as_bytes().split(b"\r\n")
    assert f"In-Reply-To: {message_id}".encode() in lines
    assert f"References: {message_id}".encode() in lines


@pytest.mark.parametrize("text", [ASKS, DETAILS])
def test_an_odd_id_in_a_real_reply_doesnt_stop_the_check(world, text):  # noqa: F811
    raw = reply_to(world.sent_to(ACME).data, ACME, text, day=at(START))
    raw = re.sub(rb"(?im)^Message-ID: .*?\r?\n(?![ \t])", b"Message-ID: <a\x0cb@x.test>\r\n", raw)
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    world.cycle()
    assert world.cycle().unfinished_steps == []


# A trouble with one company ---------------------------------------------------------------------


@pytest.fixture
def two(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        made = World(profile, smtp, imap, registry(email_broker("acme"), email_broker("beta")))
        yield made


def fails_for(monkeypatch, where, name, company):
    """Make a function go wrong, in a way nobody thought of, for one company."""
    real = getattr(where, name)

    def broken(*args, **kwargs):
        if any(company in str(getattr(a, "broker_id", a)) for a in [*args, *kwargs.values()]):
            raise ValueError("nobody thought of this")
        return real(*args, **kwargs)

    monkeypatch.setattr(where, name, broken)


def test_a_letter_that_cant_be_written_doesnt_cost_the_others_theirs(two, monkeypatch, caplog):
    fails_for(monkeypatch, engine, "request_message", "acme")
    report = two.cycle()
    assert report.send.sent == ["beta Ltd"] and report.send.failed == ["acme Ltd"]
    assert "ValueError" in caplog.text and "nobody thought" not in caplog.text


def test_a_complaint_that_cant_be_written_doesnt_cost_the_others_theirs(two, monkeypatch):
    two.cycle()
    go_to(two.case().deadline_on + timedelta(days=1))
    fails_for(monkeypatch, engine, "complaint_message", "acme")
    report = two.cycle()
    assert report.complaints == ["beta Ltd"] and report.complaints_failed == ["acme Ltd"]
    assert "Stealth couldn't complain to acme Ltd. It will try again." in report.warnings()
    assert two.case().status is Status.SENT and not two.case().complained


def test_a_case_that_cant_be_brought_up_to_date_doesnt_cost_the_others(two, monkeypatch):
    two.cycle()
    go_to(two.case().deadline_on + timedelta(days=1))
    two.cycle()
    go_to(two.case().deadline_on + timedelta(days=41))
    real = cycle._update_state

    def broken(profile, case, *args, **kwargs):
        if case.broker_id == "acme":
            raise ValueError
        return real(profile, case, *args, **kwargs)

    monkeypatch.setattr(cycle, "_update_state", broken)
    assert two.cycle().ico_ready == ["beta Ltd"]


@pytest.mark.parametrize("stage", ["due", "sent"])
def test_an_answer_that_cant_be_written_doesnt_cost_the_others_theirs(two, monkeypatch, stage):
    two.profile.save_settings(autopilot=True)
    two.cycle()
    for company in ("acme", "beta"):
        two.reply(company, DETAILS)
    where, name = (followups, "_due_for") if stage == "due" else (responses, "response_message")
    fails_for(monkeypatch, where, name, "acme")
    report = two.cycle()
    assert report.followups == ["beta Ltd"]
    assert report.followups_failed == ([] if stage == "due" else ["acme Ltd"])


def test_a_note_that_cant_be_written_doesnt_cost_the_others_theirs(two, monkeypatch):
    two.cycle()
    person = two.profile.person()
    two.profile.save_person(replace(person, emails=[*person.emails, "extra@example.test"]))
    emails.queue(two.profile, [two.case("acme").id, two.case("beta").id], actor="you")
    fails_for(monkeypatch, emails, "message_for", "acme")
    report = two.cycle()
    assert report.email_followups == ["beta Ltd"] and report.email_followups_failed == ["acme Ltd"]


@pytest.mark.parametrize(
    "trouble", [Stopped("let go of"), MayHaveGoneError(), MovedOnError(Mock())]
)
def test_what_has_its_own_handling_is_never_kept_quiet(trouble):
    with pytest.raises(type(trouble)):
        keep_to(trouble, "test")


def test_a_page_opens_even_if_an_answer_cant_be_written(world, pages, monkeypatch):  # noqa: F811
    raw = reply_to(world.sent_to(ACME).data, ACME, ASKS, day=at(START))
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    read(world)
    assert "Send this reply" in text_of(pages.get("/cases/acme"))
    monkeypatch.setattr(responses, "response_message", Mock(side_effect=ValueError))
    page = pages.get("/cases/acme")
    assert page.status_code == 200 and "Send this reply" not in text_of(page)


def test_a_page_opens_even_if_a_note_or_complaint_cant_be_written(world, pages, monkeypatch):  # noqa: F811
    person = world.profile.person()
    world.profile.save_person(replace(person, emails=[*person.emails, "extra@example.test"]))
    assert "cover" in text_of(pages.get("/details/follow-up"))
    monkeypatch.setattr(emails, "message_for", Mock(side_effect=ValueError))
    assert "Stealth can't show it just now." in text_of(pages.get("/details/follow-up"))
    monkeypatch.setattr(engine, "complaint_message", Mock(side_effect=ValueError))
    go_to(world.case().deadline_on + timedelta(days=1))
    assert pages.get("/cases/acme").status_code == 200


# A trouble with a whole step ----------------------------------------------------------------------


def check(profile, lookups=None):
    mailbox = Mock()
    mailbox.fetch_since.return_value = []
    return cycle.run_cycle(
        profile, FORMS, Mock(wants_bcc=False), mailbox, hold_for_approval=True, lookups=lookups
    )


@pytest.mark.parametrize(
    ("where", "name"),
    [
        (followups, "send_due"),
        (addresses, "run"),
        (reach, "run"),
        (emails, "send_queued"),
        (cycle, "_update_states"),
        (cycle, "_send_complaints"),
        (cycle, "_autopilot_batch"),
        (cycle, "_extra_mail"),
        (cycle, "process_inbox"),
    ],
)
def test_a_step_that_goes_wrong_doesnt_stop_the_next(profile, waiting, monkeypatch, where, name):  # noqa: F811
    monkeypatch.setattr(where, name, Mock(side_effect=ValueError("private words")))
    last = Mock(return_value=engine.SendReport())
    monkeypatch.setattr(engine, "send_requests", last)
    report = check(profile, addresses.Lookups(Site({}), FixedBlocklist()))
    assert len(report.unfinished_steps) == 1 and last.called
    assert "Stealth couldn't finish one step. It will try again." in summary_line(report, 0)
    assert "private words" not in summary_line(report, 0)


def test_a_step_that_stealth_has_words_for_still_says_them(profile, waiting, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cycle, "process_inbox", Mock(side_effect=MailConnectionError("No line.")))
    with pytest.raises(MailConnectionError, match="No line"):
        check(profile)


def test_nobody_is_complained_about_after_a_half_finished_update(two, monkeypatch):
    two.cycle()
    go_to(two.case().deadline_on + timedelta(days=1))
    monkeypatch.setattr(cycle, "_update_states", Mock(side_effect=ValueError))
    assert two.cycle().complaints == [] and two.case().status is Status.SENT


@pytest.mark.parametrize("step", ["process_inbox", "_extra_mail"])
def test_nobody_is_complained_about_when_the_mail_couldnt_be_read(two, monkeypatch, step):
    two.cycle()
    go_to(two.case().deadline_on + timedelta(days=1))
    with monkeypatch.context() as broken:
        broken.setattr(cycle, step, Mock(side_effect=ValueError))
        assert two.cycle().complaints == []
    assert two.case().status is Status.SENT
    assert two.cycle().complaints == ["acme Ltd", "beta Ltd"]


# A company's website ------------------------------------------------------------------------------


@pytest.mark.parametrize("trouble", ["a link", "look_up", "judge"])
def test_whatever_is_wrong_with_a_website_counts_as_the_one_try(
    profile,
    waiting,  # noqa: F811
    monkeypatch,
    trouble,
):
    site = Site({HOME: '<a href="https://[your-site]/privacy">Privacy policy</a>'})
    if trouble != "a link":
        monkeypatch.setattr(reach.addresses, "look_up", Mock(side_effect=ValueError))
        monkeypatch.setattr(reach, "_try_email", Mock(side_effect=ValueError))
    report = check(profile, addresses.Lookups(site, FixedBlocklist()))
    assert report.reach.held and report.unfinished_steps == []
    assert reach.due(profile) == []  # and it isn't met again tomorrow
    kinds = [e["type"] for e in events.for_case(profile.conn, waiting.id)]
    assert kinds.count(reach.EVENT) == 1


def test_whatever_goes_wrong_after_a_bounce_counts_as_the_one_try(world, monkeypatch):  # noqa: F811
    transition(world.profile.conn, world.case(), Status.BOUNCED, reason="test")
    monkeypatch.setattr(addresses, "readdress", Mock(side_effect=ValueError("private words")))
    lookups = addresses.Lookups(Site({}), FixedBlocklist())
    with monkeypatch.context() as short:
        short.setattr(addresses, "STEP_WITHIN", -1)
        assert addresses.run(world.profile, world.brokers, lookups).held == []
        assert addresses.bounced_due(world.profile)  # no time left: at the next check
    assert addresses.run(world.profile, world.brokers, lookups).held == ["acme Ltd"]
    assert addresses.bounced_due(world.profile) == []  # not met again tomorrow
    assert addresses.run(world.profile, world.brokers, lookups).held == []


def test_whatever_goes_wrong_with_a_named_company_counts_as_the_one_try(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        addresses,
        "named_controller",
        lambda _p, case, _b: "retail.example" if case.id == world.case().id else None,
    )
    monkeypatch.setattr(addresses, "redirect", Mock(side_effect=ValueError("private words")))
    lookups = addresses.Lookups(Site({}), FixedBlocklist())
    assert addresses.run(world.profile, world.brokers, lookups).held == ["acme Ltd"]
    assert addresses.run(world.profile, world.brokers, lookups).held == []


def test_a_check_reads_websites_for_only_so_long(profile, waiting, monkeypatch):  # noqa: F811
    monkeypatch.setattr(addresses, "STEP_WITHIN", -1)
    site = Site({})
    report = reach.run(profile, FORMS, addresses.Lookups(site, FixedBlocklist()))
    assert site.asked == [] and not report.held
    assert [case.id for case in reach.due(profile)] == [waiting.id]  # left for the next one


# More email than one check can read ---------------------------------------------------------------


class Gmail:
    """Gmail's API: lists the newest first, a page at a time."""

    def __init__(self, mail):
        self.mail, self.fetched = mail, []  # oldest first, as they came

    def call(self, _method, path):
        name, _, query = path.partition("?")
        if name == "messages":
            asked = dict(urllib.parse.parse_qsl(query))
            ids = [f"m{n}" for n in range(len(self.mail))][::-1]
            start, end = (n := int(asked.get("pageToken", 0))), n + int(asked["maxResults"])
            found = {"messages": [{"id": i} for i in ids[start:end]]}
            return found | ({"nextPageToken": str(end)} if end < len(ids) else {})
        self.fetched.append(name.rpartition("/")[2])
        raw = self.mail[int(name.rpartition("/m")[2])]
        return {"id": self.fetched[-1], "raw": base64.urlsafe_b64encode(raw).decode()}


def junk(number):
    return says("Buy now", f"<{number}@shop.test>".encode(), f"news{number}@shop.test")


@pytest.fixture
def bombed(two, monkeypatch):
    """Two companies written to, one of which answered just before twenty junk emails came, and
    checks that each have time for five."""
    two.profile.save_settings(autopilot=True)
    two.cycle()
    real = reply_to(two.sent_to(ACME).data, ACME, DELETED, day=at(START))
    google = Gmail([*map(junk, range(7)), real, *map(junk, range(7, 20))])
    two.mailbox = gmail_api.GmailApiMailbox(google)
    monkeypatch.setattr(gmail_api, "MAX_MESSAGES", 5)
    monkeypatch.setattr(gmail_api, "PAGE_SIZE", 3)
    go_to(two.case().deadline_on + timedelta(days=1))
    return two


def test_nothing_rests_on_silence_until_all_the_mail_is_read(bombed):
    google = bombed.mailbox.session
    for number, left in enumerate((16, 11, 6, 1), 1):
        report = bombed.cycle()
        assert report.inbox.left == left and len(google.fetched) == 5 * number
        assert report.complaints == report.followups == report.resends == []
        assert MORE_MAIL in summary_line(report, 0)
    assert bombed.case("acme").status is Status.REMOVED  # read in its turn, at the second
    assert bombed.case("beta").status is Status.SENT
    report = bombed.cycle()
    assert report.inbox.left == 0 and MORE_MAIL not in summary_line(report, 0)
    assert report.complaints == ["beta Ltd"]
    assert google.fetched == [f"m{n}" for n in range(21)]  # oldest first, and each only once
    bombed.cycle()
    assert len(google.fetched) == 21


def test_a_check_also_stops_reading_when_its_time_is_up(bombed, monkeypatch):
    monkeypatch.setattr(processor, "LONGEST", -1)
    report = bombed.cycle()
    assert report.inbox.left == 21 and bombed.mailbox.session.fetched == []
    assert report.complaints == []


def test_no_repeat_request_goes_while_mail_is_left(bombed):
    for _ in range(5):
        bombed.cycle()
    again = bombed.case("acme").next_action_on
    go_to(again + timedelta(days=1))
    bombed.mailbox.session.mail += map(junk, range(20, 30))
    report = bombed.cycle()
    assert report.inbox.left and report.send.sent == [] and report.resends == []
    assert bombed.cycle().send.sent == ["acme Ltd"]


def test_no_answer_goes_while_mail_is_left(bombed):
    """What they wrote next, still unread, may say that it isn't needed."""
    go_to(START + timedelta(days=2))  # in time: after the deadline a late question is the person's
    google = bombed.mailbox.session
    google.mail = [
        reply_to(bombed.sent_to(ACME).data, ACME, DETAILS, day=at(START)),
        *map(junk, range(7)),
    ]
    report = bombed.cycle()
    assert report.inbox.left and bombed.case("acme").status is Status.REPLIED
    assert report.followups == []
    assert bombed.cycle().followups == ["acme Ltd"]


ONLY_THIS = (
    "We have not found any data associated with the email address you sent this message from. We "
    "can only process requests for the email address the request was sent from."
)
OTHER = "other.person@icloud.com"


def with_another_address(two):
    """The person's second address, its mailbox connected. Returns the check to run."""
    main = two.profile.mail_account().address
    two.profile.save_person(replace(two.profile.person(), emails=[main, OTHER]))
    account = provider_account(PROVIDERS["icloud"], OTHER, is_own_mailbox=True)
    senders.connect(two.profile, account, "made up")
    box = Mock()
    box.fetch_since.return_value = []

    def check(mailbox):
        return cycle.run_cycle(
            two.profile,
            two.brokers,
            two.transport,
            mailbox,
            sleep=lambda _seconds: None,
            mail_for=lambda _profile, _account: (two.transport, box),
        )

    return check, box


def answered(two, text=ONLY_THIS, who=ACME):
    return reply_to(two.sent_to(who).data, who, text, day=at(START))


def test_no_letter_from_another_address_goes_while_mail_is_left(bombed):
    """Their next reply, still unread, may ask for something else."""
    go_to(START + timedelta(days=2))
    check, _ = with_another_address(bombed)
    bombed.mailbox.session.mail = [answered(bombed), *map(junk, range(7))]
    report = check(bombed.mailbox)
    assert report.inbox.left and bombed.case("acme").status is Status.REPLIED
    assert report.email_followups == []
    assert not bombed.profile.conn.execute("SELECT 1 FROM sender_request").fetchone()
    assert check(bombed.mailbox).email_followups == ["acme Ltd"]


def test_a_second_mailbox_that_wont_open_holds_only_its_own_companies(two):
    two.profile.save_settings(autopilot=True)
    two.cycle()
    check, box = with_another_address(two)
    two.imap.add(answered(two))
    go_to(START + timedelta(days=1))
    report = check(two.mailbox)
    assert report.email_followups == ["acme Ltd"] == report.inbox.replies
    assert report.to_read == []  # it has been answered: there is nothing to look for
    box.fetch_since.side_effect = OSError("no answer")
    go_to(two.case().deadline_on + timedelta(days=2))
    report = check(two.mailbox)
    assert report.complaints == ["beta Ltd"] and two.case("acme").status is Status.SENT
    assert report.not_opened == [OTHER]
    box.fetch_since.side_effect = None
    assert check(two.mailbox).complaints == ["acme Ltd"]


def test_an_email_already_on_file_is_downloaded_once_more_at_most(world):  # noqa: F811
    """As after an update from a version that kept no list of the emails it had read."""
    raw = checked_by_gmail(answered(world, "Can you call us?"), "acme.example")
    google = Gmail([raw])
    world.mailbox = gmail_api.GmailApiMailbox(google)
    assert read(world).replies == ["acme Ltd"]
    world.profile.conn.execute("DELETE FROM unreadable_mail")
    for _ in range(3):
        assert read(world) == InboxReport()
    assert google.fetched == ["m0", "m0"]


def test_an_email_gone_from_the_mailbox_is_forgotten(bombed):
    bombed.cycle()
    count = "SELECT count(*) FROM unreadable_mail WHERE mailbox_id != ''"
    assert bombed.profile.conn.execute(count).fetchone()[0] == 5
    bombed.mailbox = gmail_api.GmailApiMailbox(Gmail([]))
    bombed.cycle()
    assert bombed.profile.conn.execute(count).fetchone()[0] == 0


def test_emails_are_handed_over_one_at_a_time():
    google = Gmail([junk(n) for n in range(4)])
    arrived = gmail_api.GmailApiMailbox(google).fetch_since(START)
    assert len(arrived) == 4 and google.fetched == []
    next(iter(arrived))
    assert google.fetched == ["m0"]


def test_an_imap_mailbox_is_downloaded_once_too(world):  # noqa: F811
    for number in range(3):
        world.imap.add(junk(number))
    assert world.cycle().inbox.unmatched == 3
    commands = world.imap.state.commands
    before = commands.count("UID")
    report = world.cycle()
    assert report.inbox == InboxReport() and commands.count("UID") == before + 1  # only a list


# Whose email it is --------------------------------------------------------------------------------


def test_a_copied_id_doesnt_make_stealth_pass_by_the_real_email(world):  # noqa: F811
    """A forged email that comes first with the ID the real one will have."""
    real = checked_by_gmail(
        reply_to(world.sent_to(ACME).data, ACME, DELETED, day=at(START)), "acme.example"
    )
    its_id = re.search(rb"(?im)^Message-ID: *(<[^>]+>)", real).group(1)
    world.imap.add(says("Can you call us?", its_id))
    read(world)
    assert world.case().status is Status.REPLIED
    world.imap.add(real)
    read(world)
    assert world.case().status is Status.REMOVED


def test_the_same_email_in_two_folders_is_one(world):  # noqa: F811
    raw = reply_to(world.sent_to(ACME).data, ACME, "Can you call us?", day=at(START))
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    world.imap.add(checked_by_gmail(raw, "acme.example") + b"\r\n")  # not the same to the byte
    assert read(world).replies == ["acme Ltd"]


@pytest.mark.parametrize("proves", [True, False])
def test_a_copy_that_shows_who_sent_it_is_still_read(world, proves):  # noqa: F811
    """The first copy, forwarded say, carries nothing from Gmail about its sender."""
    raw = answered(world, DELETED)
    world.imap.add(raw)
    assert read(world).replies == ["acme Ltd"]
    assert world.case().status is Status.REPLIED
    world.imap.add(checked_by_gmail(raw, "acme.example") if proves else b"X-Again: 1\r\n" + raw)
    report = read(world)
    assert [name for name, _meaning in report.resolved] == (["acme Ltd"] if proves else [])
    assert world.case().status is (Status.REMOVED if proves else Status.REPLIED)


def test_whether_a_form_was_sent_isnt_looked_up_for_each_email(world, monkeypatch):  # noqa: F811
    """It takes longer the more emails a company has, and anybody can send some. Once more after
    the first of them, which moves the case on."""
    engine.form_done(world.profile, "formco")
    looked = Mock(side_effect=processor._form_sent_lately)
    monkeypatch.setattr(processor, "_form_sent_lately", looked)
    for name in "abcd":
        form_email(world, f"https://formco.example/{name}")
    began = time.process_time()
    matcher = Matcher(world.profile, world.brokers)
    for item in world.mailbox.fetch_since(START):
        handle(world.profile, matcher, item.raw, InboxReport())
    assert looked.call_count == 2 and time.process_time() - began < 5


def test_nothing_from_an_email_is_in_what_a_failed_step_logs(world, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(cycle, "process_inbox", Mock(side_effect=ValueError(json.dumps(ME))))
    world.cycle()
    assert "ValueError" in caplog.text and ME not in caplog.text
