"""Mail that can't be matched to a company yet, or can't be had just now, is never taken for
silence. Made-up companies, no network."""

import imaplib
from dataclasses import replace
from datetime import timedelta

import pytest

from stealth.cases import engine
from stealth.cases.state import Status
from stealth.core.errors import MailConnectionError
from stealth.db import connection
from stealth.devmail import servers
from stealth.devmail.servers import reply_to
from stealth.inbox.processor import SPAM_UNREAD, InboxReport
from stealth.mail import gmail_api
from stealth.mail.smtp_imap import ImapMailbox
from stealth.profiles.models import MailAccount
from stealth_app.scheduler import summary_line
from tests.helpers import checked_by_gmail, email_broker
from tests.test_autopilot import FakeServer
from tests.test_daily_check import ACME, Gmail, junk, says
from tests.test_inbox_safety import DELETED, answers
from tests.test_lifecycle import START, at, go_to
from tests.test_verify_relay import read, world  # noqa: F401

GROUP = "privacy@acme-group.example"
LATE = START + timedelta(days=40)
ODD = says("", b"<odd@x.test>", GROUP).replace(b"\r\n\r\n", b"\r\nContent-Type: a/b; c*\r\n\r\n")


def from_the_group(text="Can you call us? [Ref STL-0000AAAA]"):
    raw = says(text, b"<1@acme-group.example>", GROUP)
    return checked_by_gmail(raw, "acme-group.example")


def known_by_its_group(world):  # noqa: F811
    """What an update of the list of companies does."""
    broker = replace(email_broker("acme"), reply_domains=("acme-group.example",))
    world.brokers = {**world.brokers, "acme": broker}


def written_to_at_its_group(world):  # noqa: F811
    """What Autopilot does after the first address bounced."""
    world.profile.conn.execute("UPDATE cases SET contact = ? WHERE broker_id = 'acme'", (GROUP,))


def added(world):  # noqa: F811
    """A company the person adds, or that is opened later."""
    broker = replace(email_broker("group"), domain="acme-group.example")
    world.brokers = {**world.brokers, "group": broker}
    engine.open_cases(world.profile, world.brokers)


@pytest.fixture
def google(world):  # noqa: F811
    """Three emails about no company, the last from one that isn't known to be one yet."""
    session = Gmail([junk(0), junk(1), from_the_group()])
    world.mailbox = gmail_api.GmailApiMailbox(session)
    assert read(world).unmatched == 3
    return session


def under_its_old_reference(world):  # noqa: F811
    """What a rebuild from Gmail does: the reference its letters had comes back."""
    world.profile.conn.execute("UPDATE cases SET ref = 'STL-0000AAAA' WHERE broker_id = 'acme'")


LEARNT = [known_by_its_group, written_to_at_its_group, added, under_its_old_reference]


@pytest.mark.parametrize("learn", LEARNT)
def test_a_reply_nobody_knew_is_read_again_once_it_can_be_known(world, google, learn):  # noqa: F811
    read(world)
    assert google.fetched == ["m0", "m1", "m2"]  # nothing had changed, so none was read again
    learn(world)
    assert read(world).replies == ["group Ltd" if learn is added else "acme Ltd"]
    assert google.fetched == ["m0", "m1", "m2"] * 2
    assert read(world) == InboxReport() and len(google.fetched) == 6  # and then it's settled


def test_it_is_read_again_from_a_mailbox_with_no_lasting_names_too(world, monkeypatch):  # noqa: F811
    go_to_it = ImapMailbox._go_to
    monkeypatch.setattr(ImapMailbox, "_go_to", lambda *args: go_to_it(*args) and "")
    world.imap.add(from_the_group())
    assert read(world).unmatched == 1 and read(world) == InboxReport()
    known_by_its_group(world)
    assert read(world).replies == ["acme Ltd"] and read(world) == InboxReport()


def test_no_complaint_says_a_company_never_answered_when_it_had(world):  # noqa: F811
    world.profile.save_settings(auto_complaints=True)
    world.imap.add(from_the_group(DELETED))
    assert world.cycle().inbox.unmatched == 1
    known_by_its_group(world)
    go_to(LATE)
    assert world.cycle().complaints == [] and world.case().status is Status.NEEDS_YOU


def test_what_was_settled_or_cant_be_read_is_read_only_once(world):  # noqa: F811
    reply = reply_to(world.sent_to(ACME).data, ACME, "Can you call us?", day=at(START))
    google = Gmail([junk(0), checked_by_gmail(reply, "acme.example"), ODD])
    world.mailbox = gmail_api.GmailApiMailbox(google)
    report = read(world)
    assert (report.unmatched, report.replies, report.unreadable) == (1, ["acme Ltd"], 1)
    known_by_its_group(world)
    assert read(world) == InboxReport(unmatched=1)
    assert google.fetched == ["m0", "m1", "m2", "m0"]


def test_new_mail_comes_before_what_is_read_again(world, google, monkeypatch):  # noqa: F811
    """Each day something else changes, and there is time for two: everything has its turn, and
    until it has nobody is said not to have answered."""
    monkeypatch.setattr(gmail_api, "MAX_MESSAGES", 2)
    google.mail.append(junk(3))
    for number, fetched in enumerate((["m3", "m0"], ["m1", "m2"], ["m0", "m3"])):
        google.fetched.clear()
        go_to(START + timedelta(days=number + 1))
        world.profile.conn.execute("UPDATE cases SET contact = ?", (f"a@{number}.example",))
        report = read(world)
        assert google.fetched == fetched and report.left == 2 and not report.all_read


def test_what_a_trial_copy_had_read_is_looked_at_once_more(store, monkeypatch):
    """Before this, nobody noted which emails were about no company."""
    migrations = connection.available_migrations()
    with monkeypatch.context() as patch:
        patch.setattr(
            connection, "available_migrations", lambda: [m for m in migrations if m[0] < 15]
        )
        store.create()
        with store.open() as old:
            old.conn.execute("INSERT INTO unreadable_mail (sha256, seen_at) VALUES ('a', 'b')")
    with store.open() as profile:
        (row,) = profile.conn.execute("SELECT matched_against FROM unreadable_mail").fetchall()
        assert row["matched_against"] == ""


def test_an_old_bounce_isnt_taken_for_one_of_a_later_letter(world):  # noqa: F811
    raw = says(f"550 5.1.1 <{GROUP}> no such user", b"<2@x.test>", "mailer-daemon@x.test")
    world.imap.add(raw)
    read(world)
    written_to_at_its_group(world)
    assert read(world) == InboxReport()


# A mailbox that won't say ------------------------------------------------------------------------


def test_an_email_the_server_wont_give_isnt_taken_for_gone(world, monkeypatch):  # noqa: F811
    """A busy server answers "NO [UNAVAILABLE]" (RFC 5530). The others are still read."""
    world.profile.save_settings(auto_complaints=True)
    world.imap.add(junk(0))
    answers(world, "Can you call us?")
    works = servers._ImapSession._fetch

    def busy(self, tag, args):
        if args.startswith("2 "):
            self._line(f"{tag} NO [UNAVAILABLE] try again later")
        else:
            works(self, tag, args)

    monkeypatch.setattr(servers._ImapSession, "_fetch", busy)
    go_to(LATE)
    report = world.cycle()
    assert (report.inbox.unmatched, report.inbox.unfinished) == (1, 1)
    assert report.complaints == [] and world.case().status is Status.SENT
    monkeypatch.setattr(servers._ImapSession, "_fetch", works)
    assert world.cycle().inbox.replies == ["acme Ltd"]


def test_a_folder_the_server_wont_list_isnt_taken_for_empty(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        servers._ImapSession, "_search", lambda self, tag, _args: self._line(f"{tag} NO later")
    )
    with pytest.raises(MailConnectionError, match="INBOX"):
        read(world)


class Server(FakeServer):
    """One whose spam folder won't open, in one way or another."""

    def __init__(self, trouble):
        super().__init__()
        self.trouble = trouble

    def list(self):
        if self.trouble == "bad":
            raise imaplib.IMAP4.error("LIST => unknown command")
        return ("NO", [b"later"]) if self.trouble == "list" else super().list()

    def select(self, name, readonly=False):
        super().select(name, readonly)
        return ("NO", [b"later"]) if self.trouble == "open" and "Spam" in name else ("OK", [b"1"])

    def uid(self, command, *what):
        if command == "SEARCH" and "Spam" in self.selected:
            if self.trouble == "search":
                return "NO", [b"later"]
            if self.trouble == "cut off":
                raise imaplib.IMAP4.abort("the connection has gone")
        return super().uid(command, *what)


@pytest.mark.parametrize(
    ("trouble", "unread"),
    [("list", 1), ("open", 1), ("search", 1), ("cut off", 1), ("bad", 0), ("", 0)],
)
def test_a_spam_folder_that_wont_open_isnt_taken_for_empty(world, monkeypatch, trouble, unread):  # noqa: F811
    monkeypatch.setattr(ImapMailbox, "_connect", lambda _self: Server(trouble))
    account = MailAccount(provider="test", address="a@b.test", imap_host="mail.test")
    world.mailbox = ImapMailbox(account, "pw")
    world.profile.save_settings(auto_complaints=True)
    go_to(LATE)
    report = world.cycle()
    assert report.inbox.unmatched == (1 if unread or trouble else 2)  # the inbox still is read
    assert report.inbox.spam_unread == unread
    assert (SPAM_UNREAD in summary_line(report, 0)) == bool(unread)
    assert report.complaints == ([] if unread else ["acme Ltd"])
