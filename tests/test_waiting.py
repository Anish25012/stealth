"""More than one email can wait for the person under one case. Dealing with one never loses
another, and nothing that came later hides it. Made-up companies, no network."""

import re
from dataclasses import replace
from datetime import timedelta

import pytest

from stealth import cycle
from stealth.cases import engine, waiting
from stealth.cases.state import Status, find_case, transition
from stealth.core.errors import ProfileError
from stealth.custom.store import as_brokers
from stealth.db import events
from stealth.devmail.servers import LocalImap, reply_to
from stealth.inbox import processor, responses, sender
from stealth.inbox import verify as v
from stealth.inbox.processor import process_inbox
from stealth.inbox.verify import Response
from stealth.mail.smtp_imap import ImapMailbox
from stealth_app import tasks, views
from tests.helpers import checked_by_gmail
from tests.test_dashboard import app, client, demo, real  # noqa: F401
from tests.test_email_notes import pages, text_of  # noqa: F401
from tests.test_lifecycle import START, at, go_to
from tests.test_verify_relay import ACME, CLICK, HUBSPOT, OK, read, world  # noqa: F401

ID = "To proceed, please send a copy of your passport so we can verify your identity."
CALL = "Can you call us?"
GOT_IT = "Thank you. We have received your request and will respond within one month."
DELETED = "We have deleted all of your personal data."
OPTION = 'value="link_confirmed"'


def says(world, text, day=0, checks="pass"):  # noqa: F811
    day = START + timedelta(days=day)
    go_to(day)
    letter = world.sent_to("privacy@acme.example").data
    raw = reply_to(letter, "privacy@acme.example", text, day=at(day))
    world.imap.add(checked_by_gmail(raw, "acme.example", checks))
    return read(world)


def link_left(world, day=0, link=ACME):  # noqa: F811
    """A "click to confirm" email whose page didn't open."""
    world.answers = [Response(500)]
    says(world, CLICK.format(link), day)
    assert "acme Ltd" in to_do(world)


def to_do(world):  # noqa: F811
    return {t.company: t for t in tasks.for_profile(world.profile, brokers=world.brokers)}


def confirmed_myself(world):  # noqa: F811
    return engine.confirm(world.profile, "acme", "link_confirmed")


# "I've confirmed it myself" -----------------------------------------------------------------------


def test_it_leaves_an_id_request_with_the_person(world, pages):  # noqa: F811
    says(world, ID)
    assert world.case().status is Status.ID_REQUESTED
    link_left(world, 1)
    assert OPTION in pages.get("/cases/acme").text
    assert confirmed_myself(world).status is Status.ID_REQUESTED
    assert world.case().deadline_on is None  # their time is still stopped
    assert "ID" in to_do(world)["acme Ltd"].text
    assert responses.what_they_asked(world.profile, world.case()) == "id"


def test_it_leaves_an_earlier_reply_with_the_person(world, pages):  # noqa: F811
    says(world, CALL)
    link_left(world, 1)
    assert confirmed_myself(world).status is Status.REPLIED
    assert "link" not in to_do(world)["acme Ltd"].text
    page = pages.get("/cases/acme").text
    assert CALL in page and OPTION not in page
    with pytest.raises(ProfileError):
        confirmed_myself(world)


def test_a_later_reply_is_shown_and_the_link_is_still_offered(world, pages):  # noqa: F811
    link_left(world)
    says(world, CALL, 1)
    task = to_do(world)["acme Ltd"]
    assert "couldn't tell what it means" in task.text and "waiting too" in " ".join(task.why)
    page = pages.get("/cases/acme").text
    assert CALL in page and OPTION in page
    assert confirmed_myself(world).status is Status.REPLIED


def test_it_is_not_offered_without_a_link(world, pages):  # noqa: F811
    says(world, CALL)
    assert OPTION not in pages.get("/cases/acme").text
    with pytest.raises(ProfileError):
        confirmed_myself(world)
    assert world.case().status is Status.REPLIED


def test_it_is_offered_after_the_deadline_too(world, pages):  # noqa: F811
    link_left(world)
    due = world.case().deadline_on
    go_to(due + timedelta(days=1))
    world.cycle()
    assert world.case().status is Status.NEEDS_YOU
    assert OPTION in pages.get("/cases/acme").text
    after = confirmed_myself(world)
    assert (after.status, after.deadline_on) == (Status.SENT, due)


def test_the_same_link_again_isnt_asked_about_or_opened(world):  # noqa: F811
    link_left(world)
    confirmed_myself(world)
    asked = len(world.asked)
    report = says(world, CLICK.format(ACME) + "\n\nA reminder.", 2)
    assert report.repeated == ["acme Ltd"] and len(world.asked) == asked
    assert world.case().status is Status.SENT and "acme Ltd" not in to_do(world)
    kept = [e["payload"] for e in events.for_case(world.profile.conn, world.case().id)]
    assert not any("secret" in str(payload) for payload in kept)


def test_a_link_only_the_person_opened_isnt_opened_after_them(world, extra):  # noqa: F811
    """It came to a mailbox where Stealth opens nothing. The reminder comes to Gmail."""
    imap, look = extra
    letter = world.sent_to("privacy@acme.example").data
    imap.add(reply_to(letter, "privacy@acme.example", CLICK.format(ACME), day=at(START)))
    look()
    confirmed_myself(world)
    assert says(world, CLICK.format(ACME) + "\n\nA reminder.", 2).repeated == ["acme Ltd"]
    assert world.asked == [] and "acme Ltd" not in to_do(world)


# What came later ----------------------------------------------------------------------------------


@pytest.mark.parametrize("late", [False, True])
def test_an_acknowledgement_doesnt_hide_a_waiting_link(world, pages, late):  # noqa: F811
    link_left(world)
    if late:
        go_to(world.case().deadline_on + timedelta(days=1))
        world.cycle()
    says(world, GOT_IT, 40 if late else 1)
    assert "link" in to_do(world)["acme Ltd"].text
    page = pages.get("/cases/acme").text
    assert "please click the link" in page and GOT_IT not in page


def test_a_copy_of_a_confirmed_email_doesnt_clear_a_new_link(world):  # noqa: F811
    world.answers = [OK]
    says(world, CLICK.format(ACME))
    link_left(world, 1, ACME + "&step=two")
    assert says(world, CLICK.format(ACME) + "\n\nA reminder.", 2).repeated == ["acme Ltd"]
    assert "link" in to_do(world)["acme Ltd"].text and world.case().status is Status.REPLIED


def test_an_answer_deals_with_everything_that_was_waiting(world):  # noqa: F811
    says(world, CALL)
    link_left(world, 1)
    engine.confirm(world.profile, "acme", "refused")
    assert waiting.replies(world.profile.conn, world.case()) == []


def test_a_refusal_read_again_as_something_else_waits(world):  # noqa: F811
    says(world, "We are refusing your request because it is manifestly unfounded.")
    assert world.case().status is Status.REFUSED
    transition(world.profile.conn, world.case(), Status.REPLIED, reason="read again")
    assert len(waiting.replies(world.profile.conn, world.case())) == 1


def test_stopped_before_the_history_says_so_a_reply_still_waits(world, monkeypatch):  # noqa: F811
    def stopped(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(v, "follow", stopped)
    with pytest.raises(KeyboardInterrupt):
        says(world, CLICK.format(ACME))
    assert world.case().status is Status.REPLIED
    assert len(waiting.replies(world.profile.conn, world.case())) == 1


# Nobody answered ----------------------------------------------------------------------------------


@pytest.fixture
def formco(world):  # noqa: F811
    """A web-form company whose confirmation link the person has used."""
    raw = (
        "From: noreply@formco.example\r\nTo: test.person@example.org\r\n"
        "Subject: Confirm your removal request\r\nMessage-ID: <f@formco.example>\r\n"
        "Date: Thu, 15 Jan 2026 10:00:00 +0000\r\n\r\n" + CLICK.format("https://formco.example/v?1")
    )
    world.imap.add(checked_by_gmail(raw.encode(), "formco.example"))
    read(world)
    engine.form_done(world.profile, "formco")
    engine.confirm(world.profile, "formco", "link_confirmed")
    return world


def test_a_company_that_stays_silent_after_its_link_is_said_to_be_silent(formco, pages):  # noqa: F811
    case = find_case(formco.profile.conn, "formco")
    assert case.status is Status.SENT
    go_to(case.deadline_on + timedelta(days=1))
    formco.cycle()
    assert find_case(formco.profile.conn, "formco").status is Status.NEEDS_YOU
    assert to_do(formco)["formco Ltd"].text == "formco Ltd hasn't answered in time."
    page = text_of(pages.get("/cases/formco"))
    assert "Their latest reply" not in page and OPTION not in pages.get("/cases/formco").text


def test_a_late_reply_from_them_is_shown_again(formco):
    case = find_case(formco.profile.conn, "formco")
    go_to(case.deadline_on + timedelta(days=1))
    formco.cycle()
    raw = (
        "From: privacy@formco.example\r\nTo: test.person@example.org\r\nSubject: Hello\r\n"
        "Message-ID: <late@formco.example>\r\nDate: Mon, 2 Mar 2026 10:00:00 +0000\r\n\r\n" + CALL
    )
    formco.imap.add(checked_by_gmail(raw.encode(), "formco.example"))
    read(formco)
    assert "replied" in to_do(formco)["formco Ltd"].text


# Another mailbox ----------------------------------------------------------------------------------


@pytest.fixture
def extra(world):  # noqa: F811
    """The person's other mailbox, which isn't Gmail."""
    with LocalImap("pw") as imap:
        account = world.profile.mail_account()
        box = ImapMailbox(replace(account, address="other@example.org", imap_port=imap.port), "pw")

        def look():
            return process_inbox(
                world.profile, box, world.brokers, own="other@example.org", follow_links=True
            )

        yield imap, look


def test_another_mailboxs_mail_is_never_judged_by_gmails_name(world, extra):  # noqa: F811
    """There, a header that says it is Gmail's was written by the sender."""
    imap, look = extra
    letter = world.sent_to("privacy@acme.example").data
    raw = reply_to(letter, "privacy@acme.example", CLICK.format(ACME), day=at(START))
    imap.add(checked_by_gmail(raw, "acme.example"))
    look()
    reading = responses.latest_reading(world.profile, world.case())
    assert reading.origin.sender == sender.UNCHECKED and world.asked == []


def test_a_copy_in_another_mailbox_of_a_link_already_used(world, extra):  # noqa: F811
    imap, look = extra
    world.answers = [OK]
    says(world, CLICK.format(ACME))
    letter = world.sent_to("privacy@acme.example").data
    imap.add(reply_to(letter, "privacy@acme.example", CLICK.format(ACME), day=at(START)))
    assert look().repeated == ["acme Ltd"] and len(world.asked) == 1
    assert "acme Ltd" not in to_do(world)


def test_what_another_mailbox_found_is_in_the_days_report(world, monkeypatch):  # noqa: F811
    found = processor.InboxReport(doubtful=["a"], repeated=["b"])
    monkeypatch.setattr(cycle.senders, "connected", lambda _p: [world.profile.mail_account()])
    monkeypatch.setattr(cycle, "process_inbox", lambda *_a, **_k: found)
    report = cycle.CycleReport()
    guard = cycle.Guard(cycle.Watch(lambda _s: None), world.profile, on_autopilot=False)
    cycle._extra_mail(world.profile, {}, lambda _p, _a: (None, None), guard, report, False)
    assert (report.inbox.doubtful, report.inbox.repeated) == (["a"], ["b"])


# Why a link was left ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("link", "gmail", "why"),
    [
        ("https://links.acme.example/ls/click?upn=u001.9Zk3bQ9x", True, "doesn't show what it"),
        ("https://acme.example/privacy-policy", True, "couldn't find the confirmation link"),
        (HUBSPOT, True, "another website (d2x4q04.na1.hubspotlinks.com)"),
        (HUBSPOT, False, "and Stealth can only check who sent an email in a Gmail mailbox"),
    ],
)
def test_the_reason_a_link_was_left_is_the_real_one(link, gmail, why):
    raw = b"From: privacy@acme.example\r\nTo: me@example.org\r\n\r\nx"
    message = processor.parsing.parse(checked_by_gmail(raw, "acme.example"))
    result = v.follow(
        [link],
        {"acme.example"},
        message,
        proven=True,
        confident=True,
        authserv={"mx.google.com"} if gmail else (),
        own=["me@example.org"],
        fetch=lambda _r: pytest.fail("opened"),
    )
    assert why in result.why and "couldn't confirm" not in result.why
    assert result.held is (link == HUBSPOT)


# Rules whose removal nothing else would notice ----------------------------------------------------


def test_only_a_confident_reading_leads_to_a_link_being_opened(world):  # noqa: F811
    """This email asks for a click, and is too long to be sure what else it says."""
    says(world, CLICK.format(ACME) + "\n\n" + "Our office is in London.\n" * 3_000)
    reading = responses.latest_reading(world.profile, world.case())
    assert reading.kind == "verify_link" and not reading.confident
    assert world.asked == [] and world.case().status is Status.REPLIED


def test_a_services_own_page_never_confirms(world, monkeypatch):  # noqa: F811
    """Only the company's own site can, wherever the link began."""
    monkeypatch.setattr(v, "RELAYS_ALLOWED", True)
    world.answers = [OK]
    assert says(world, CLICK.format(HUBSPOT)).verified == []
    assert len(world.asked) == 1 and "acme Ltd" in to_do(world)


def test_what_was_cut_off_before_reading_is_never_forgotten():
    """The end of an over-long email is dropped before it's read, and that is always said."""
    raw = b"From: a@acme.example\r\nContent-Type: text/html\r\n\r\n"
    raw += b"<p>We have deleted all of your personal data.</p>\r\n"
    raw += (b"<p title='" + b"x" * 1_000 + b"'>Hello.</p>\r\n") * 600 + b"Only in part."
    text = processor._body_text(processor.parsing.parse(raw))
    assert "Only in part" not in text
    reading = processor.classifier.classify("Re", text)
    assert reading.cut and not reading.confident


# Replays, and shared hosts ------------------------------------------------------------------------


def replayed(world, **changes):  # noqa: F811
    """Their genuine signed email, sent on by somebody else: the signature holds, SPF doesn't."""
    letter = world.sent_to("privacy@acme.example").data
    raw = reply_to(letter, "privacy@acme.example", DELETED, day=at(START))
    for old, new in changes.items():
        raw = re.sub(rb"(?m)^%s: .*\r\n(?:[ \t].*\r\n)*" % old.encode(), new, raw)
    top = (
        b"Authentication-Results: mx.google.com; dkim=pass header.i=@acme.example header.s=s1; "
        b"spf=fail (google.com: no) smtp.mailfrom=m@evil.example\r\n"
    )
    world.imap.add(top + raw)
    return read(world)


def test_a_replayed_signed_email_is_stopped_because_it_isnt_to_the_person(world):  # noqa: F811
    report = replayed(world, To=b"To: somebody.else@example.org\r\n")
    assert report.resolved == [] and world.case().status is Status.REPLIED


def test_a_replayed_signed_email_is_stopped_because_it_answers_no_letter(world):  # noqa: F811
    report = replayed(
        world, **{"In-Reply-To": b"", "References": b"", "Subject": b"Subject: x\r\n"}
    )
    assert report.resolved == [] and world.case().status is Status.REPLIED


def test_the_same_email_sent_on_by_a_forwarder_counts(world):  # noqa: F811
    assert [name for name, _ in replayed(world).resolved] == ["acme Ltd"]


HOSTS = ["freshdesk.com", "helpscoutapp.com", "carrd.co", "godaddysites.com", "framer.website"]


@pytest.mark.parametrize("host", [*HOSTS, "zendesk.com", "github.io"])
def test_a_company_on_a_shared_host_doesnt_own_its_neighbours(world, monkeypatch, host):  # noqa: F811
    from stealth.custom import store

    company = store.CustomCompany(
        **{
            **dict.fromkeys(store.CustomCompany.__dataclass_fields__, ""),
            "id": "custom-x",
            "name": "X",
            "domain": f"acme.{host}",
            "category": "other",
            "email": "privacy@acme.example",
            "added_at": "2026-01-01",
        }
    )
    monkeypatch.setattr(store, "all_companies", lambda _p: [company])
    (broker,) = as_brokers(world.profile).values()
    assert host not in broker.all_domains
    assert not sender.on(f"evil.{host}", set(broker.all_domains))
    assert sender.site_of(f"help.acme.{host}") == f"acme.{host}" != sender.site_of(f"evil.{host}")


def test_a_failed_email_is_no_reply_in_the_monthly_report(world):  # noqa: F811
    from stealth_app import monthly

    says(world, DELETED, checks="fail")
    month = monthly.Month(START.year, START.month)
    go_to(START + timedelta(days=1))
    assert monthly.build(world.profile, month).replies == 0
    says(world, DELETED, 1)
    go_to(START + timedelta(days=2))
    assert monthly.build(world.profile, month).replies == 1
    assert views.messages(world.profile, world.case())


def test_sending_the_form_answers_none_of_their_emails(world):  # noqa: F811
    case = find_case(world.profile.conn, "formco")
    raw = checked_by_gmail(
        b"From: privacy@formco.example\r\nTo: test.person@example.org\r\nSubject: Hello\r\n"
        b"Date: Thu, 15 Jan 2026 10:00:00 +0000\r\nMessage-ID: <1@formco.example>\r\n\r\n"
        + CALL.encode(),
        "formco.example",
    )
    world.imap.add(raw)
    read(world)
    before = [e.message_id for e in waiting.replies(world.profile.conn, case)]
    engine.form_done(world.profile, "formco")
    case = find_case(world.profile.conn, "formco")
    assert case.status is Status.SENT
    assert before and [e.message_id for e in waiting.replies(world.profile.conn, case)] == before
