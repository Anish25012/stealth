"""What the app tells the person about an email it left for them: who sent it, what its link is,
and what they can answer. Made-up companies, no network."""

import re
from datetime import timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from html import unescape

import pytest

from stealth.cases import engine
from stealth.cases.state import Status, find_case, transition
from stealth.db import events
from stealth.devmail.servers import reply_to
from stealth.inbox import reread, responses
from stealth.inbox import verify as v
from stealth.inbox.verify import Response
from stealth.mail import providers
from stealth_app import tasks, views
from tests.helpers import checked_by_gmail, form_on
from tests.test_dashboard import app, client, demo, real  # noqa: F401
from tests.test_inbox_safety import DELETED, ME, answers, form_email, of_type
from tests.test_lifecycle import START, at, go_to
from tests.test_verify_relay import (  # noqa: F401
    ACME,
    CLICK,
    FORMCO,
    HUBSPOT,
    OK,
    add_reply,
    read,
    world,
)

# Links in emails tied to the person by a web form alone are held back: see `form_links_on`. With
# them on, each "not opened" below is for its own reason. tests/test_held_back.py has them off.
pytestmark = pytest.mark.usefixtures("form_links_on")

FAILED = "This email failed its sender checks. It may not be from them."
UNSURE = "Stealth couldn't confirm who sent this."


@pytest.fixture
def pages(store, world):  # noqa: F811
    """The app, open on the same profile as `world`."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from stealth_app.server import create_app
    from stealth_app.workspace import RealWorkspace

    token, port = "t" * 43, 50127
    made = create_app(token, port, workspace=RealWorkspace(store))
    found = TestClient(made, base_url=f"http://127.0.0.1:{port}", follow_redirects=False)
    assert found.get("/auth", params={"t": token}).status_code == 303
    return found


def text_of(page):
    page = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", page.text)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", page)).split())


def task_for(world, company="acme Ltd"):  # noqa: F811
    found = tasks.for_profile(world.profile, brokers=world.brokers)
    (task,) = [t for t in found if t.company == company]
    return task


def email_page(world, pages, company="acme"):  # noqa: F811
    case = find_case(world.profile.conn, company)
    reply = [m for m in views.messages(world.profile, case) if m["direction"] == "in"][-1]
    return pages.get(f"/cases/{company}/messages/{reply['id']}")


# Who sent it ------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", [CLICK.format(ACME), DELETED, "Please send a copy of your ID."])
@pytest.mark.parametrize(
    ("checks", "domain", "warning"),
    [("fail", "acme.example", FAILED), ("pass", "evil.example", UNSURE)],
)
def test_an_email_nobody_vouches_for_says_so_wherever_it_is_shown(
    world,  # noqa: F811
    pages,
    text,
    checks,
    domain,
    warning,
):
    answers(world, text, checks=checks, domain=domain)
    read(world)
    assert world.asked == [] and world.case().status is Status.REPLIED
    task = task_for(world)
    assert task.text.endswith(warning)
    if checks == "fail":
        assert not task.post  # no one-click answer
    top = text_of(pages.get("/cases/acme")).split("Save answer")[0]
    assert warning in top.split("What did they say?")[1]
    page = email_page(world, pages)
    assert warning in text_of(page) and "it hasn't been changed" not in text_of(page)
    assert "That says nothing about who sent it." in text_of(page)
    assert "notice good" not in page.text
    assert "Open the email in your own mailbox to use" not in text_of(page)  # no urging


def test_a_vouched_email_has_no_warning(world, pages):  # noqa: F811
    answers(world, "Can you call us?")
    read(world)
    page = text_of(email_page(world, pages))
    assert "it hasn't been changed" in page
    for text in (page, text_of(pages.get("/cases/acme")), task_for(world).text):
        assert FAILED not in text and UNSURE not in text


@pytest.mark.parametrize("sent", [True, False])
def test_a_vouched_form_email_isnt_said_to_be_from_who_knows(world, sent):  # noqa: F811
    """What isn't known is only whether it's about a form that was sent."""
    if sent:
        engine.form_done(world.profile, "formco")
        world.answers = [Response(500)]
    form_email(world)
    read(world)
    task = task_for(world, "formco Ltd")
    told = " ".join([task.text, *task.why])
    assert "who sent" not in told
    assert ("couldn't match this" in task.text) is not sent


@pytest.mark.parametrize("sure", [True, False])
@pytest.mark.parametrize("gmail", [True, False])
def test_needs_you_says_it_is_unsure_only_when_it_is(world, monkeypatch, sure, gmail):  # noqa: F811
    if not gmail:
        monkeypatch.setattr(providers, "authserv_ids", lambda _account: frozenset())
    world.answers = [Response(500)]
    answers(world, CLICK.format(ACME) if sure else "Please click the link below.")
    read(world)
    text = task_for(world).text
    assert ("isn't sure" in text or "couldn't tell" in text) is not sure
    if sure:
        assert "they want you to click a link to confirm. Read it" in text


# Its link ---------------------------------------------------------------------------------------


def html_email(world, link=FORMCO, plain=None, extra=""):  # noqa: F811
    message = EmailMessage()
    message["From"], message["To"] = "noreply@formco.example", ME
    message["Subject"], message["Date"] = "Confirm your removal request", at(START)
    message["Message-ID"] = "<html@formco.example>"
    html = (
        "<html><body><p>Please confirm your removal request by clicking the link below.</p>"
        f'<p><a href="{link.replace("&", "&amp;")}">Confirm my request</a></p>{extra}</body></html>'
    )
    if plain is None:
        message.set_content(html, subtype="html")
    else:
        message.set_content(plain)
        message.add_alternative(html, subtype="html")
    world.imap.add(checked_by_gmail(message.as_bytes(), "formco.example"))


@pytest.mark.parametrize("plain", [None, "To confirm your removal request, click the link below."])
def test_the_link_behind_the_words_of_an_html_email_is_found(world, plain):  # noqa: F811
    engine.form_done(world.profile, "formco")
    world.answers = [OK]
    html_email(world, plain=plain)
    assert read(world).verified == ["formco Ltd"] and world.asked == [("GET", FORMCO)]


def test_reading_it_again_keeps_the_link(world):  # noqa: F811
    engine.form_done(world.profile, "formco")
    world.answers = [Response(500)]
    html_email(world)
    read(world)
    before = responses.latest_reading(world.profile, find_case(world.profile.conn, "formco"))
    reread.reread(world.profile, live=True)
    after = responses.latest_reading(world.profile, find_case(world.profile.conn, "formco"))
    assert after.urls == before.urls == (FORMCO,) and after.confident


def test_a_link_in_what_an_html_email_quotes_is_not_the_one(world):  # noqa: F811
    engine.form_done(world.profile, "formco")
    quoted = f'<blockquote><a href="{FORMCO}2">Confirm</a></blockquote>'
    world.answers = [OK]
    html_email(world, extra=quoted)
    assert read(world).verified == ["formco Ltd"] and world.asked == [("GET", FORMCO)]


@pytest.mark.parametrize(
    "query", ["id=1&timestamp=2", "i=1&region=uk", "a=1&section=b", "t=1&copy=1"]
)
@pytest.mark.parametrize("layout", ["plain", "both", "both, in brackets", "html"])
def test_the_address_opened_is_the_one_in_the_email(world, query, layout):  # noqa: F811
    engine.form_done(world.profile, "formco")
    url = f"https://formco.example/removals/confirm?{query}"
    world.answers = [OK]
    if layout == "plain":
        form_email(world, url, text="To confirm your removal request, please click the link {}.")
    else:
        shown = {"both": url, "both, in brackets": f"Confirm <{url}>"}.get(layout)
        html_email(world, url, plain=shown and CLICK.format(shown))
    assert read(world).verified == ["formco Ltd"] and world.asked == [("GET", url)]


COPY = "copy this address into your web browser: "
NOT_SHOWN = (
    "This email has a link. Stealth won't let you click it, because it can't be sure who wrote it."
)


def test_a_link_left_for_the_person_is_shown_as_text(world, pages):  # noqa: F811
    world.answers = [Response(500)]
    add_reply(world, ACME)
    read(world)
    task = task_for(world)
    assert ACME in " ".join(task.why)
    assert "Why Stealth left the link for you: the page didn't open (error 500)." in task.why
    for page in (pages.get("/cases/acme"), pages.get("/needs"), email_page(world, pages)):
        assert COPY + ACME in text_of(page)
        assert not re.search(r"<a [^>]*verify\?secret", page.text)


def from_their_contact_form(text, to=ME):
    """A website's form that emails a copy of what was typed in it, to the address typed in it.
    So the company signs it, and somebody else wrote it."""
    raw = (
        f"From: Acme <noreply@acme.example>\r\nTo: {to}\r\nSubject: Copy of your message\r\n"
        f"Date: {format_datetime(at(START))}\r\nMessage-ID: <form1@acme.example>\r\n\r\n{text}"
    )
    return checked_by_gmail(raw.encode(), "acme.example")


@pytest.mark.parametrize("link", ["https://acme-privacy.test/confirm?token=abc", ACME])
@pytest.mark.parametrize("to", [ME, "somebody.else@example.org"])
def test_a_link_a_stranger_can_have_sent_is_not_shown_to_use(world, pages, to, link):  # noqa: F811
    world.imap.add(from_their_contact_form(CLICK.format(link), to))
    read(world)
    assert world.asked == [] and world.case().status is Status.REPLIED
    assert link not in " ".join(task_for(world).why)
    for page in (pages.get("/cases/acme"), pages.get("/needs"), email_page(world, pages)):
        assert NOT_SHOWN in text_of(page) and "copy this address" not in text_of(page)
        assert "Go to their website yourself instead" in text_of(page)
        # Beside the email's words the address can be read, so that is said there.
        said = "Its address is in the email's words, but don't copy it." in text_of(page)
        assert said is (link in text_of(page))


@pytest.mark.parametrize("layout", ["plain", "html"])
def test_a_web_forms_link_is_not_shown_to_use(world, pages, layout):  # noqa: F811
    """A form was sent, but nothing in the email shows it answers that form."""
    engine.form_done(world.profile, "formco")
    world.answers = [Response(500)]
    form_email(world) if layout == "plain" else html_email(world)
    read(world)
    page = text_of(pages.get("/cases/formco"))
    assert NOT_SHOWN in page and COPY not in page


@pytest.mark.parametrize("ours", [True, False])
def test_words_that_may_not_be_theirs_are_marked_as_the_emails(world, ours):  # noqa: F811
    text = "Please send a copy of your passport to privacy@evil.example."
    answers(world, text, checks="pass" if ours else "fail")
    read(world)
    case = world.case()
    row = next(r for r in views.rows(world.profile) if r.case.id == case.id)
    reading = responses.latest_reading(world.profile, case)
    why = " ".join(tasks._why(row, reading))
    assert ("The email says: \u201c" in why) is not ours
    assert ("The sentence that decided it" in why) is ours
    assert task_for(world).text.startswith("Someone who says they're acme Ltd wants") is not ours
    assert views.suggestion(world.profile, case, set()) is None or (
        views.suggestion(world.profile, case, set()).theirs is ours
    )


@pytest.mark.parametrize(
    "links",
    [
        f"{ACME} {ACME}2",  # which one?
        "https://acme.example/verify/cancel?t=1",
        "https://acme.example@evil.example/verify?t=1",
        "http://acme.example/verify?t=1",
        HUBSPOT,  # somebody else's website
    ],
)
def test_a_link_stealth_cant_vouch_for_is_not_offered_to_copy(world, pages, links):  # noqa: F811
    add_reply(world, links)
    read(world)
    page = text_of(pages.get("/cases/acme"))
    assert "Open the email in your own mailbox to use its link." in page
    assert "copy this address" not in page and world.asked == []


def test_a_mailbox_that_checks_nothing_shows_no_link(
    world,  # noqa: F811
    pages,
    monkeypatch,
):
    monkeypatch.setattr(providers, "authserv_ids", lambda _account: frozenset())
    for link in (HUBSPOT, ACME):
        letter = world.sent_to("privacy@acme.example").data
        raw = reply_to(letter, "privacy@acme.example", CLICK.format(link), day=at(START))
        world.imap.add(raw)  # nothing in it from Gmail's own checks
        read(world)
        assert world.asked == []
        page = text_of(pages.get("/cases/acme"))
        assert "copy this address" not in page and NOT_SHOWN in page


# What came of it --------------------------------------------------------------------------------


def test_a_repeated_link_is_not_said_to_mean_they_got_the_letter(world):  # noqa: F811
    from stealth.cycle import CycleReport
    from stealth_app.dashboard import _cycle_summary

    world.answers = [OK]
    add_reply(world, ACME)
    assert read(world).verified == ["acme Ltd"]
    add_reply(world, ACME)
    report = read(world)
    assert report.repeated == ["acme Ltd"] and report.acknowledged == report.replies == []
    assert "got your letter" not in " ".join(_cycle_summary(CycleReport(inbox=report)))


def test_a_reminder_that_warns_of_cancelling_doesnt_bring_it_back(world):  # noqa: F811
    world.answers = [OK]
    add_reply(world, ACME)
    read(world)
    warned = CLICK.format(ACME) + "\n\nThe request will be cancelled if you wait."
    assert v.wrong_email(warned)
    answers(world, warned)
    report = read(world)
    assert report.repeated == ["acme Ltd"] and report.replies == []
    assert world.case().status is Status.SENT and len(world.asked) == 1


def test_offline_for_a_moment_isnt_called_opened(world, monkeypatch):  # noqa: F811
    def offline(_host):
        raise OSError("offline")

    with monkeypatch.context() as m:
        m.setattr(v, "_resolve", offline)
        add_reply(world, ACME)
        read(world)
    assert world.asked == [] and of_type(world, "link_opening") == []
    world.answers = [OK]
    add_reply(world, ACME)
    assert read(world).verified == ["acme Ltd"]


# "I've confirmed it myself" ---------------------------------------------------------------------

LABEL = "I've confirmed it myself with the link they sent"


def test_the_person_can_say_so_on_the_companys_page(world, pages):  # noqa: F811
    world.answers = [Response(500)]
    add_reply(world, ACME)
    read(world)
    deadline = world.case().deadline_on
    page = pages.get("/cases/acme").text
    assert f'<label for="o-link_confirmed">{LABEL}</label>' in unescape(page)
    data = {**form_on(page, "/cases/acme/outcome"), "outcome": "link_confirmed"}
    headers = {"origin": "http://127.0.0.1:50127"}
    assert pages.post("/cases/acme/outcome", data=data, headers=headers).status_code == 303
    assert world.case().status is Status.SENT and world.case().deadline_on == deadline
    last = events.for_case(world.profile.conn, world.case().id)[-1]
    assert last["actor"] == "you"


def test_it_is_offered_only_while_a_link_is_waiting(world, pages):  # noqa: F811
    answers(world, "Please send a copy of your passport so we can find you.")
    read(world)
    assert "link_confirmed" not in pages.get("/cases/acme").text
    go_to(START + timedelta(days=1))
    answers(world, "Hello, can you call us?", day=START + timedelta(days=1))
    read(world)
    assert "link_confirmed" not in pages.get("/cases/acme").text
    refused = transition(world.profile.conn, world.case(), Status.REFUSED, reason="test")
    assert "link_confirmed" not in dict(views.outcomes_for(refused))


# Autopilot, in words ----------------------------------------------------------------------------


@pytest.mark.parametrize("on", [True, False])
def test_what_settings_says_of_links_is_true_with_the_switches_on_or_off(
    client,  # noqa: F811
    demo,  # noqa: F811
    monkeypatch,
    on,
):
    monkeypatch.setattr(v, "RELAYS_ALLOWED", on)
    monkeypatch.setattr(v, "PRESS_ALLOWED", on)
    said = (
        text_of(client.get("/settings")).split('"Click to confirm" links')[1].split("Follow-ups")[0]
    )
    assert "only when Gmail confirms" in said and "leads to their own website" in said
    assert "robot check" in said and "won't do or isn't sure about" in said
    assert "button" not in said and "is on their own website" not in said
