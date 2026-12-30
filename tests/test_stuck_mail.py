"""One email that can never be fetched, or never kept, doesn't hold every other company for good:
after three checks the person is asked to look at it. Made-up companies, no network."""

from contextlib import nullcontext
from datetime import timedelta

import pytest
from typer.testing import CliRunner

from stealth.cases import engine
from stealth.cases.state import Status
from stealth.core import clock
from stealth.core.errors import MailAuthError
from stealth.devmail import servers
from stealth.devmail.servers import reply_to
from stealth.inbox import processor, stuck
from stealth.mail import gmail_api
from stealth.mail.base import Arrivals
from stealth_app import tasks
from stealth_app.dashboard import _cycle_summary
from stealth_app.scheduler import summary_line
from stealth_cli import main
from tests.helpers import checked_by_gmail
from tests.test_daily_check import ACME, ME, Gmail, junk, two  # noqa: F401
from tests.test_dashboard import post
from tests.test_email_notes import pages, text_of  # noqa: F401
from tests.test_inbox_safety import DELETED, answers
from tests.test_lifecycle import START, at, go_to
from tests.test_verify_relay import world  # noqa: F401

BETA = "privacy@beta.example"
INFECTED = "Please see the attached form. INFECTED"


class Broken(Gmail):
    """Google lists every email, but sends some with nothing in them, every time."""

    broken = ("m1",)

    def call(self, method, path):
        found = super().call(method, path)
        return {"id": found["id"]} if found.get("id") in self.broken else found


@pytest.fixture
def late(two):  # noqa: F811
    """Two companies that are both late, and the person has complaints sent for them."""
    two.cycle()
    two.profile.save_settings(auto_complaints=True)
    go_to(two.case().deadline_on + timedelta(days=1))
    return two


def another_day(world):  # noqa: F811
    go_to(clock.now().date() + timedelta(days=1))
    return world.cycle()


def never_fetched(late, mail=3):
    late.mailbox = gmail_api.GmailApiMailbox(Broken([junk(n) for n in range(mail)]))
    return late.mailbox.session


def never_kept(late, monkeypatch, text=INFECTED):
    """What an antivirus does to a reply from beta."""
    real = processor.save_message

    def save(*args, **kwargs):
        if text.encode() in kwargs["raw"]:
            raise PermissionError(13, "the file contains a virus")
        return real(*args, **kwargs)

    monkeypatch.setattr(processor, "save_message", save)
    raw = reply_to(late.sent_to(BETA).data, BETA, text, day=at(START))
    late.mailbox = gmail_api.GmailApiMailbox(
        Gmail([junk(0), checked_by_gmail(raw, "beta.example")])
    )


def asked(world):  # noqa: F811
    found = tasks.for_profile(world.profile, brokers=world.brokers)
    return [t for t in found if t.href == "/needs/looked"]


def test_one_that_is_never_handed_over_is_the_persons_after_three_checks(late):
    google = never_fetched(late)
    for number in range(2):
        report = late.cycle() if number == 0 else another_day(late)
        assert (report.inbox.unfinished, report.complaints) == (1, []) and asked(late) == []
    report = another_day(late)
    assert (report.inbox.unfinished, report.inbox.set_aside) == (0, 1)
    assert sorted(report.complaints) == ["acme Ltd", "beta Ltd"]
    said = "Stealth couldn't read an email. Needs you says which"
    assert said in " ".join(_cycle_summary(report)) and said in summary_line(report, 1)
    (task,) = asked(late)
    assert task.group == tasks.DECISION and task.text == (
        f"Stealth couldn't read one email. It came by 16 February 2026. Open your mailbox, {ME}, "
        "and look for it yourself."
    )
    google.fetched.clear()
    again = another_day(late)
    # Tried once more, in case the mailbox hands it over now, but it counts for nothing:
    assert google.fetched == ["m1"] and len(asked(late)) == 1
    assert (again.inbox.unfinished, again.inbox.set_aside, again.inbox.all_read) == (0, 0, True)


def test_the_others_are_read_when_one_cant_be_fetched(late):
    """Whatever is wrong with one, a reply that came after it still counts."""
    google = never_fetched(late)
    google.mail.append(
        checked_by_gmail(
            reply_to(
                late.sent_to(ACME).data, ACME, "We have deleted all of your data.", day=at(START)
            ),
            "acme.example",
        )
    )
    report = late.cycle()
    assert late.case("acme").status is Status.REMOVED and google.fetched == ["m0", "m1", "m2", "m3"]
    assert (report.inbox.unfinished, report.inbox.all_read) == (1, False)


def test_checking_again_at_once_isnt_another_try(late):
    never_fetched(late)
    for _ in range(4):
        assert late.cycle().inbox.unfinished == 1
    assert asked(late) == []


def test_the_company_it_may_be_from_is_left_alone_until_they_have_looked(late, monkeypatch):
    never_kept(late, monkeypatch)
    late.cycle()
    another_day(late)
    report = another_day(late)
    assert report.complaints == ["acme Ltd"] and late.case("beta").status is Status.SENT
    (task,) = asked(late)
    assert task.company == "beta Ltd" and task.more == "/cases/beta"
    assert "may be from beta Ltd. It is dated 15 January 2026 and says it is from" in task.text
    late.profile.save_settings(auto_complaints=False)  # nor is its silence put to them as well
    assert [t.text for t in tasks.for_profile(late.profile) if t.company == "beta Ltd"] == [
        task.text
    ]
    # Nor can the person send one over it, from the page or with `stealth complain`.
    before = len(late.smtp.delivered)
    with pytest.raises(engine.ComplaintNotDueError, match="couldn't read an email"):
        engine.send_complaint(late.profile, late.case("beta"), late.transport)
    assert len(late.smtp.delivered) == before
    late.profile.save_settings(auto_complaints=True)
    assert another_day(late).complaints == []
    stuck.looked(late.profile, [int(n) for n in task.post["emails"].split()])
    assert asked(late) == []
    kept = late.profile.conn.execute("SELECT sender, dated, case_id FROM stuck_mail").fetchone()
    assert tuple(kept) == ("", "", None)  # nothing more of it than its name
    assert another_day(late).complaints == ["beta Ltd"]


def test_one_that_can_be_kept_after_all_is_read_as_usual(late, monkeypatch):
    never_kept(late, monkeypatch)
    late.cycle()
    another_day(late)
    monkeypatch.undo()
    late.cycle()
    assert late.case("beta").status is not Status.SENT and asked(late) == []
    assert late.profile.conn.execute("SELECT count(*) FROM stuck_mail").fetchone()[0] == 0


def test_one_that_has_gone_from_the_mailbox_is_not_asked_about(late):
    never_fetched(late)
    for _ in range(3):
        another_day(late)
    assert len(asked(late)) == 1
    late.mailbox = gmail_api.GmailApiMailbox(Gmail([junk(0)]))
    late.cycle()
    assert asked(late) == []


def test_a_mailbox_that_gives_nothing_at_all_is_not_one_emails_trouble(late):
    """Nothing is set aside while nothing can be read: the fault isn't in the emails."""
    google = never_fetched(late, mail=stuck.MANY)
    google.broken = tuple(f"m{n}" for n in range(stuck.MANY))
    for _ in range(5):
        report = another_day(late)
        assert report.inbox.unfinished == stuck.MANY and report.complaints == []
    google.mail.append(junk(9))
    for _ in range(3):
        report = another_day(late)
        google.mail.append(junk(len(google.mail)))
    assert report.inbox.set_aside == stuck.MANY
    (task,) = asked(late)  # one thing to do, however many there are
    assert f"{stuck.MANY} emails" in task.text and len(task.post["emails"].split()) == stuck.MANY


def test_the_person_says_they_have_looked(world, pages):  # noqa: F811
    world.mailbox = gmail_api.GmailApiMailbox(Broken([junk(n) for n in range(3)]))
    for _ in range(3):
        another_day(world)
    page = text_of(pages.get("/needs"))
    assert "Stealth couldn't read one email." in page and "I've looked" in page
    assert 'value="one-' in pages.get("/needs/one?at=0").text  # and on to the next from there
    (task,) = asked(world)
    assert post(pages, task.href, **task.post).headers["location"] == "/needs"
    assert asked(world) == [] and "couldn't read" not in text_of(pages.get("/needs"))


def test_the_command_line_asks_too(late, monkeypatch):
    never_fetched(late)
    for _ in range(3):
        another_day(late)
    monkeypatch.setattr(main, "_profile", lambda *_a, **_k: nullcontext(late.profile))
    monkeypatch.setattr(main, "open_mail", lambda _p: (late.transport, late.mailbox))
    monkeypatch.setattr(main, "_brokers", lambda: late.brokers)
    said = CliRunner().invoke(main.app, ["inbox"]).output
    assert "Stealth couldn't read one email." in said and "stealth inbox --looked" in said
    said = CliRunner().invoke(main.app, ["inbox", "--looked"]).output
    assert "couldn't read" not in said and asked(late) == []


def test_an_email_set_aside_is_read_once_the_mailbox_hands_it_over(world, monkeypatch):  # noqa: F811
    """A quiet mailbox says "later" to every fetch at the checks of three days, so the company's
    answer is set aside. When the mailbox works again the answer is read after all: being set
    aside only stops an email from holding the others up."""
    answers(world, DELETED)
    works = servers._ImapSession._fetch

    def later(self, tag, args):
        self._line(f"{tag} NO [UNAVAILABLE] try again later")

    monkeypatch.setattr(servers._ImapSession, "_fetch", later)
    for _ in range(3):
        another_day(world)
    assert stuck.to_look_at(world.profile)
    monkeypatch.setattr(servers._ImapSession, "_fetch", works)
    another_day(world)
    assert world.case().status is Status.REMOVED
    assert stuck.to_look_at(world.profile) == []


def many_set_aside(late, mail=30):
    google = never_fetched(late, mail=mail)
    google.broken = tuple(f"m{n}" for n in range(1, mail))
    for _ in range(3):
        google.mail.append(junk(len(google.mail)))  # one good new email a day
        another_day(late)
    assert len(stuck.passed_by(late.profile.conn)) == mail - 1
    return google


def test_only_a_few_set_aside_are_tried_at_a_check_and_each_has_its_turn(late):
    google = many_set_aside(late)
    tried: set[str] = set()
    for _ in range(10):
        google.fetched.clear()
        another_day(late)
        assert len(google.fetched) == processor.AGAIN_MISSES
        tried |= set(google.fetched)
    assert tried == set(google.broken)


def test_a_mailbox_that_refuses_isnt_asked_again_for_each_one_set_aside(late):
    many_set_aside(late)
    tries = []

    def refused(name):
        tries.append(name)
        raise MailAuthError("Your mailbox refused the sign-in.", hint="Sign in again.")

    listed = late.mailbox.fetch_since(START)
    late.mailbox.fetch_since = lambda _since: Arrivals(listed.ids, refused)
    report = late.cycle()
    assert len(tries) == 1 and report.inbox.all_read
