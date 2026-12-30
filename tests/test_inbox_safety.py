"""Reading the inbox when something goes wrong: forged, odd and enormous emails, being stopped
half-way, and a person who answers at the same moment. Made-up companies, no network."""

import json
import logging
import time
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from email.message import EmailMessage

import pytest

from stealth import followups
from stealth.cases import engine
from stealth.cases.state import Status, all_cases, find_case
from stealth.db import events
from stealth.devmail.servers import reply_to
from stealth.inbox import classifier, processor, reread, responses
from stealth.inbox import verify as v
from stealth.inbox.processor import InboxReport, Matcher, handle
from stealth.inbox.verify import Response
from stealth_app import tasks, views
from tests.helpers import checked_by_gmail, email_broker, registry
from tests.test_lifecycle import START, at, go_to
from tests.test_verify_relay import (  # noqa: F401
    ACME,
    CLICK,
    FORMCO,
    OK,
    add_reply,
    read,
    world,
)

# Links in emails tied to the person by a web form alone are held back: see `form_links_on`. With
# them on, each "not opened" below is for its own reason. tests/test_held_back.py has them off.
pytestmark = pytest.mark.usefixtures("form_links_on")

ME = "test.person@example.org"
DELETED = "We have deleted all of your personal data."


def answers(world, text, day=START, *, checks="pass", domain="acme.example", company="acme"):  # noqa: F811
    letter = world.sent_to(f"privacy@{company}.example").data
    raw = reply_to(letter, f"privacy@{domain}", text, day=at(day))
    world.imap.add(checked_by_gmail(raw, domain, checks))


def form_email(world, link=FORMCO, day=START, text=CLICK):  # noqa: F811
    message = EmailMessage()
    message["From"], message["To"] = "noreply@formco.example", ME
    message["Subject"] = "Confirm your removal request"
    message["Message-ID"] = f"<{time.time_ns()}@formco.example>"
    message["Date"] = at(day)
    message.set_content(text.format(link))
    world.imap.add(checked_by_gmail(message.as_bytes(), "formco.example"))


def formco(world):  # noqa: F811
    return find_case(world.profile.conn, "formco")


def of_type(world, kind, company="acme"):  # noqa: F811
    case = find_case(world.profile.conn, company)
    return [e["payload"] for e in events.for_case(world.profile.conn, case.id) if e["type"] == kind]


def waiting_on_the_person(world):  # noqa: F811
    return [t.company for t in tasks.for_profile(world.profile, brokers=world.brokers)]


# One bad email ------------------------------------------------------------------------------------


@pytest.fixture
def parser_gives_up(monkeypatch):
    """Python's HTML parser gave up on a broken "<![" (an AssertionError) until a late 3.12
    release, and reads past it since. Stealth may be built with either, so the tests of what
    happens when it gives up don't depend on which one is running them."""
    real = classifier._Text.feed

    def feed(self, data):
        if "<![" in data:
            raise AssertionError("unexpected '[' char in declaration")
        return real(self, data)

    monkeypatch.setattr(classifier._Text, "feed", feed)


@pytest.mark.parametrize("body", ["<p>Hello <![1", "<p>Hello <![x[ there"])
@pytest.mark.parametrize("known", [True, False])
def test_an_email_nobody_can_read_goes_to_the_person_once(
    world,  # noqa: F811
    caplog,
    parser_gives_up,
    body,
    known,
):
    """Python's HTML parser raised on these. The check stopped there, every day."""
    message = EmailMessage()
    message["From"] = "privacy@acme.example" if known else "news@elsewhere.example"
    message["To"], message["Subject"], message["Date"] = ME, "Hi", at(START)
    message["Message-ID"] = "<odd@acme.example>"
    message.set_content(body, subtype="html")
    world.imap.add(checked_by_gmail(message.as_bytes(), "acme.example"))
    form_email(world, text="Can you call us?")
    with caplog.at_level(logging.WARNING):
        report = read(world)
    assert report.replies.pop() == "formco Ltd"  # the next email was read
    if not known:
        assert report.unmatched == 1 and report.replies == []
        return
    assert report.replies == ["acme Ltd"] and world.case().status is Status.REPLIED
    assert "UnreadableError" in caplog.text and "Hello" not in caplog.text
    reading = responses.latest_reading(world.profile, world.case())
    assert reading.unreadable and not reading.confident
    assert read(world).replies == []  # on file, so never read again
    reread.reread(world.profile, live=True)
    assert world.case().status is Status.REPLIED


def test_any_failure_while_reading_is_that_emails_alone(world, monkeypatch):  # noqa: F811
    real = classifier.classify

    def classify(subject, body, headers=None):
        if "odd" in body:
            raise RecursionError
        return real(subject, body, headers)

    monkeypatch.setattr(classifier, "classify", classify)
    answers(world, "Something odd")
    form_email(world, text="Thank you. We have received your request.")
    assert read(world).replies == ["acme Ltd", "formco Ltd"]


# How long it takes --------------------------------------------------------------------------------


def growth(call, make, size):
    """How many times longer four times the text takes, in CPU time: about 4 if in proportion."""
    spent = []
    for n in (size, 4 * size):
        text, began = make(n), time.process_time()
        call(text)
        spent.append(time.process_time() - began)
    return spent[1] / max(spent[0], 0.05), spent


@pytest.mark.parametrize(
    "make",
    [
        lambda n: "a" * n,
        lambda n: "x@" + "a." * (n // 2) + "1",
        lambda n: "www.a-" * (n // 6),
        lambda n: "We have received your request" + " \n" * (n // 2) + "x",
        lambda n: "we have received your request. " + "you must not copy " * (n // 18),
        lambda n: "a. " * (n // 3),
        lambda n: "- a\n" * (n // 4),
    ],
    ids=["a word", "an address", "www", "blank lines", "no full stop", "sentences", "list"],
)
def test_reading_takes_time_in_proportion_to_the_email(make):
    ratio, spent = growth(lambda text: classifier.classify("Re: x", text), make, 10_000)
    assert ratio < 8 and spent[1] < 3, spent
    began = time.process_time()
    assert not classifier.classify("Re: x", make(2_000_000)).confident
    assert time.process_time() - began < 5


def test_a_bounce_takes_time_in_proportion_too():
    ratio, spent = growth(
        processor.FINAL_RECIPIENT.search, lambda n: "Final-Recipient:\n" * (n // 17), 64_000
    )
    assert ratio < 8, spent
    for line in ("rfc822; privacy@acme.example", "rfc822;privacy@acme.example", "\n rfc822; p@a.b"):
        assert processor.FINAL_RECIPIENT.search(f"x: y\nFinal-Recipient: {line}\nAction: failed")


def test_an_email_too_long_to_read_to_the_end_settles_nothing(world):  # noqa: F811
    """The whole of it is kept. What wasn't read might say the opposite."""
    assert classifier.classify("Re", DELETED).confident
    fillers = (
        "Our office is in London. " * 3_000,  # too many sentences
        "<p>x</p>" * 70_000,
        f"Our office is {'very ' * 20}big. " * 600,  # too many words
        f"<p title='{'x' * 1_000}'>Hello.</p>" * 600,  # too much of what isn't words
    )
    for filler in fillers:
        reading = classifier.classify("Re", f"{DELETED}\n\n{filler}")
        assert reading.kind == classifier.REMOVED
        assert reading.cut and not reading.confident and not reading.marketing_only
    answers(world, f"{DELETED}\n\n" + "Our office is in London.\n" * 3_000 + "The end.")
    assert read(world).replies == ["acme Ltd"] and world.case().status is Status.REPLIED
    (row,) = world.profile.conn.execute("SELECT path FROM message WHERE direction = 'in'")
    assert b"The end." in (world.profile.folder / row["path"]).read_bytes()


# Who sent it --------------------------------------------------------------------------------------

BY_ITSELF = {
    "deleted": DELETED,
    "held nothing": "We have searched our records and we hold no personal data about you.",
    "refused": "We are refusing your request because it is manifestly unfounded.",
    "longer": "Your request is complex, so we need a further two months to respond.",
}


@pytest.mark.parametrize("text", BY_ITSELF.values(), ids=BY_ITSELF)
def test_nothing_follows_from_a_reply_the_provider_doesnt_vouch_for(world, text):  # noqa: F811
    """It quotes our letter, which anyone who has seen it can do. The genuine one is acted on."""
    answers(world, text, domain="evil.example")
    assert read(world).resolved == [] and world.case().status is Status.REPLIED
    answers(world, text, checks="fail")
    assert read(world).resolved == [] and world.case().status is Status.REPLIED
    letter = world.sent_to("privacy@acme.example").data
    raw = reply_to(letter, "privacy@acme.example", text, day=at(START))
    passed_on = raw.replace(ME.encode(), b"somebody.else@example.org")
    world.imap.add(checked_by_gmail(passed_on, "acme.example"))
    assert read(world).resolved == [] and world.case().status is Status.REPLIED
    answers(world, text)
    assert [name for name, _meaning in read(world).resolved] == ["acme Ltd"]


@pytest.mark.parametrize(("domain", "sent"), [("acme.example", True), ("evil.example", False)])
def test_autopilot_answers_only_a_sender_the_provider_vouches_for(world, domain, sent):  # noqa: F811
    answers(
        world, "Please provide more information so that we can locate your data.", domain=domain
    )
    read(world)
    assert bool(followups.due(world.profile)) is sent


def test_a_failed_check_isnt_filed_away_as_an_acknowledgement(world):  # noqa: F811
    text = "Thank you. We have received your request."
    answers(world, text, checks="fail")
    report = read(world)
    assert report.acknowledged == [] and report.replies == ["acme Ltd"]


def test_a_reply_stored_before_senders_were_kept_is_checked_when_read_again(world):  # noqa: F811
    answers(world, DELETED, domain="evil.example")
    read(world)
    conn = world.profile.conn
    conn.execute(
        "UPDATE message SET classification = json_remove(classification, '$.sender', "
        "'$.addressed', '$.tied') WHERE direction = 'in'"
    )
    assert responses.latest_reading(world.profile, world.case()).origin.sender == ""
    reread.reread(world.profile, live=True)
    assert world.case().status is Status.REPLIED
    assert responses.latest_reading(world.profile, world.case()).origin.sender == "unconfirmed"


# Stopped half-way ---------------------------------------------------------------------------------


@pytest.mark.parametrize("text", [CLICK.format(ACME), DELETED, "Can you call us?"])
@pytest.mark.parametrize("step", range(1, 6))
def test_stopped_at_any_step_a_reply_is_never_lost(world, monkeypatch, step, text):  # noqa: F811
    world.answers = [Response(200, "Thanks!")]
    answers(world, text)
    real, count = events.append, [0]

    def dies(conn, kind, **kw):
        count[0] += 1
        if count[0] == step:
            raise KeyboardInterrupt
        return real(conn, kind, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(events, "append", dies)
        with suppress(KeyboardInterrupt):
            read(world)
    read(world)
    settled = world.case().status is Status.REMOVED
    assert settled is (text == DELETED)
    assert settled or "acme Ltd" in waiting_on_the_person(world)
    assert events.verify_chain(world.profile.conn)


@pytest.mark.parametrize("answer", [OK, Response(500)], ids=["worked", "failed"])
def test_an_answer_given_while_the_link_is_open_is_kept(world, monkeypatch, answer):  # noqa: F811
    add_reply(world, ACME)

    def fetch(_request):  # the person, in the seconds this takes
        engine.confirm(world.profile, "acme", "removed")
        return answer

    monkeypatch.setattr(v, "_fetch", fetch)
    monkeypatch.setattr(v, "_bounded", lambda call, _deadline: call())  # one thread: one database
    report = read(world)
    assert world.case().status is Status.REMOVED and report.replies == []
    assert of_type(world, "status_changed")[-1]["after"] == "removed"


def test_an_answer_given_during_a_visit_is_kept_when_another_reply_waited(world, monkeypatch):  # noqa: F811
    world.answers = [Response(500)]
    add_reply(world, ACME)
    read(world)
    assert world.case().status is Status.REPLIED
    add_reply(world, ACME + "&step=two")

    def fetch(_request):
        engine.confirm(world.profile, "acme", "removed")
        return OK

    monkeypatch.setattr(v, "_fetch", fetch)
    monkeypatch.setattr(v, "_bounded", lambda call, _deadline: call())
    assert read(world).verified == ["acme Ltd"]
    assert world.case().status is Status.REMOVED


# Links, once each ---------------------------------------------------------------------------------


def test_the_same_link_in_the_next_round_isnt_filed_unseen(world):  # noqa: F811
    """A link made from the email address alone is the same every time. A new request needs
    confirming again."""
    world.answers = [OK]
    add_reply(world, ACME)
    assert read(world).verified == ["acme Ltd"]
    engine.confirm(world.profile, "acme", "removed")
    due = world.case().next_action_on + timedelta(days=1)
    go_to(due)
    world.cycle()
    assert world.case().round == 2 and world.case().status is Status.SENT
    world.answers = [OK]
    answers(world, CLICK.format(ACME), due)
    assert read(world).verified == ["acme Ltd"]
    answers(world, CLICK.format(ACME) + " ", due)
    report = read(world)
    assert report.repeated == ["acme Ltd"] and len(world.asked) == 2


def test_one_link_sent_for_two_companies_is_opened_once(world):  # noqa: F811
    """One group, two names, one page."""
    world.brokers.update(registry(replace(email_broker("other"), reply_domains=("acme.example",))))
    world.cycle()
    world.answers = [OK]
    for company in ("acme", "other"):
        answers(world, CLICK.format(ACME), company=company)
    report = read(world)
    assert (report.verified, report.repeated) == (["acme Ltd"], ["other Ltd"])
    assert len(world.asked) == 1


def test_a_reminder_that_works_clears_the_first_from_needs_you(world):  # noqa: F811
    world.answers = [Response(503), OK]
    add_reply(world, ACME)
    assert read(world).replies == ["acme Ltd"]
    before = world.case().deadline_on
    add_reply(world, ACME + "2")
    assert read(world).verified == ["acme Ltd"]
    assert world.case().status is Status.SENT and world.case().deadline_on == before
    assert "acme Ltd" not in waiting_on_the_person(world)


def test_a_reminder_that_works_clears_nothing_else(world):  # noqa: F811
    world.answers = [OK]
    answers(world, "Can you call us?")
    read(world)
    add_reply(world, ACME)
    assert read(world).verified == ["acme Ltd"] and world.case().status is Status.REPLIED


def test_the_person_can_say_they_opened_it_themselves(world):  # noqa: F811
    world.answers = [Response(500)]
    add_reply(world, ACME)
    read(world)
    before = world.case()
    after = engine.confirm(world.profile, "acme", "link_confirmed")
    assert after.status is Status.SENT and after.deadline_on == before.deadline_on
    (*_rest, move) = events.for_case(world.profile.conn, after.id)
    assert move["actor"] == "you" and "you confirmed the request" in move["payload"]["reason"]


def test_a_link_replayed_by_a_rebuild_is_never_opened(world):  # noqa: F811
    """The rebuilt profile has the old email, and no record of whether its link was opened."""
    letter = world.sent_to("privacy@acme.example").data
    raw = reply_to(letter, "privacy@acme.example", CLICK.format(ACME), day=at(START))
    raw = checked_by_gmail(raw, "acme.example")
    report = InboxReport()
    matcher = Matcher(world.profile, world.brokers)
    handle(world.profile, matcher, raw, report, replayed=True, follow_links=True)
    assert world.asked == [] and of_type(world, "link_opening") == []
    add_reply(world, ACME)  # the reminder, in the daily check
    assert read(world).replies == ["acme Ltd"] and world.asked == []
    assert "before Stealth was rebuilt" in of_type(world, "verify_skipped")[0]["reason"]


# The web-form stage -------------------------------------------------------------------------------


def test_quoting_the_reference_doesnt_start_a_form_companys_clock(world):  # noqa: F811
    form_email(world, text=f"Ref {formco(world).ref}. " + CLICK)
    read(world)
    assert formco(world).status is Status.AWAITING_FORM and world.asked == []


@pytest.mark.parametrize("late", [0, 14, 15, 200])
def test_a_confirmation_email_waits_for_the_person_whatever_its_age(world, late):  # noqa: F811
    """The usual order: fill the form in, the email comes, then tell Stealth. The person may have
    used its link by then, so Stealth never opens it: it stays in front of them until they say."""
    form_email(world)
    read(world)
    assert world.asked == [] and formco(world).status is Status.AWAITING_FORM
    go_to(START + timedelta(days=late))
    engine.form_done(world.profile, "formco")
    due = formco(world).deadline_on
    for _day in range(3):
        assert read(world).verified == [] and "formco Ltd" in waiting_on_the_person(world)
    assert world.asked == []
    engine.confirm(world.profile, "formco", "link_confirmed")
    assert formco(world).status is Status.SENT and formco(world).deadline_on == due
    assert "formco Ltd" not in waiting_on_the_person(world)


def test_only_a_link_email_keeps_a_form_company_in_needs_you(world):  # noqa: F811
    form_email(world, text="Thank you for visiting. Fill in our form.")
    read(world)
    assert engine.form_done(world.profile, "formco").status is Status.SENT
    assert len(all_cases(world.profile.conn)) == 2


@pytest.mark.parametrize("body", ["<p>Hello <![1", "<p>Hello <![x[ there"])
def test_an_email_nobody_can_read_can_still_be_shown(world, parser_gives_up, body):  # noqa: F811
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = "privacy@acme.example", ME, "Hi"
    message["Date"] = at(START)
    message.set_content(body, subtype="html")
    world.imap.add(checked_by_gmail(message.as_bytes(), "acme.example"))
    read(world)
    assert "Hello" in views.latest_reply(world.profile, world.case()).body


# What the pages let the person do with it ---------------------------------------------------------

THEIRS = "https://acme.example/your-privacy-choices"


@pytest.mark.parametrize(
    ("origin", "link", "clickable"),
    [
        ({}, THEIRS, True),
        ({"tied": True, "proven": False}, THEIRS, False),  # only a web form sent lately
        ({"sender": "unconfirmed"}, THEIRS, False),
        ({"sender": "unchecked"}, THEIRS, False),
        ({"sender": "failed"}, THEIRS, False),
        ({"addressed": False}, THEIRS, False),
        ({}, "https://acme.example.evil.example/form", False),
        ({}, "https://evil.example\\@acme.example/form", False),
        ({}, "http://acme.example/form", False),
        ({}, "https://forms.elsewhere.example/acme", False),
    ],
)
def test_their_form_is_a_link_only_in_an_email_that_is_surely_theirs(
    world,  # noqa: F811
    origin,
    link,
    clickable,
):
    answers(world, "Please use our web form to make your request: https://acme.example/form")
    read(world)
    conn = world.profile.conn
    row = conn.execute("SELECT id, classification FROM message WHERE direction = 'in'").fetchone()
    stored = json.loads(row["classification"])
    assert stored["kind"] == "form_required" and stored["proven"] and stored["addressed"]
    stored |= {"urls": [link], **origin}
    conn.execute(
        "UPDATE message SET classification = ? WHERE id = ?", (json.dumps(stored), row["id"])
    )
    suggested = views.suggestion(world.profile, world.case(), {"acme.example"})
    assert suggested.link == (link if clickable else None)


@pytest.mark.parametrize("gmail", [True, False])
@pytest.mark.parametrize("forged", [True, False])
def test_a_quick_click_is_only_for_an_email_that_is_surely_theirs(world, gmail, forged):  # noqa: F811
    if not gmail:
        account = replace(world.profile.mail_account(), provider="smtp")
        world.profile.save_mail_account(account, password="pw")
    text = "We hold no personal data about you. Please provide us with more details."
    if forged:
        message = EmailMessage()
        message["From"], message["To"], message["Date"] = "privacy@acme.example", ME, at(START)
        message["Message-ID"], message["Subject"] = "<1@evil.example>", "Your data"
        message.set_content(DELETED)
        world.imap.add(checked_by_gmail(message.as_bytes(), "evil.example"))
    else:
        answers(world, "We may have deleted some of your data. " + text)
    read(world)
    conn = world.profile.conn
    conn.execute(
        "UPDATE message SET classification = json_set(classification, '$.kind', 'removed') "
        "WHERE direction = 'in'"
    )
    (task,) = [
        t
        for t in tasks.for_profile(world.profile, brokers=world.brokers)
        if t.company == "acme Ltd"
    ]
    if not forged:
        about = responses.question(world.profile, world.case())  # the reply it was read from
        assert task.group == tasks.QUICK
        assert task.post == {"outcome": "removed", "about": about}
        return
    assert task.group == tasks.DECISION and task.post == {}
    assert task.button == "Read the reply"
    assert (
        "couldn't confirm who sent this" if gmail else "can't tell whether this is"
    ) in task.text
