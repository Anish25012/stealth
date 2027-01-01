"""Needs you as a to-do list: what each waiting thing becomes. Made-up companies only."""

import json
import re
from html import unescape

import pytest

from stealth.cases.state import Status, all_cases, transition
from stealth.db import events
from stealth.inbox.processor import InboxReport, Matcher, handle
from stealth.mail import providers
from stealth_app import tasks
from tests.helpers import GMAIL, checked_by_gmail
from tests.test_dashboard import app, client, demo, post, real, wait_for_job  # noqa: F401


def opened(demo):  # noqa: F811
    return demo.store.open()


def _tasks(demo):  # noqa: F811
    with opened(demo) as profile:
        return tasks.for_profile(profile)


def test_every_task_has_a_sentence_a_time_and_one_button(client, demo):  # noqa: F811
    found = _tasks(demo)
    assert found
    for task in found:
        assert (task.text.endswith(".") and task.company in task.text) or task.key == "approve"
        assert task.minutes >= 1 and task.button and task.href
        assert task.group in tasks.GROUPS and task.why
    page = client.get("/needs").text
    for heading, _hint in (tasks.GROUPS[t.group] for t in found):
        assert heading in page
    assert page.count("Why am I seeing this?") == len(found)
    assert "Do these one by one" in page


def test_quick_clicks_come_first_and_optional_things_are_not_counted(client, demo):  # noqa: F811
    with opened(demo) as profile:
        case = next(c for c in all_cases(profile.conn) if c.status is Status.SENT)
        transition(profile.conn, case, Status.BOUNCED, reason="test")
        found = tasks.for_profile(profile)
    order = [list(tasks.GROUPS).index(t.group) for t in found]
    assert order == sorted(order)
    bounced = next(t for t in found if t.key == f"bounced-{case.id}")
    assert bounced.group == tasks.OPTIONAL
    assert tasks.count(found) == len(found) - sum(t.group == tasks.OPTIONAL for t in found)
    page = client.get("/needs").text
    assert f"{tasks.count(found)} things only you can do" in page
    assert page.index("Quick clicks") < page.index("Optional")


def test_a_confident_reading_is_one_click_to_confirm(client, demo):  # noqa: F811
    found = _tasks(demo)
    confirm = [t for t in found if t.key.startswith("confirm-")]
    for task in confirm:
        assert task.group == tasks.QUICK and task.post["outcome"]
        assert task.button == "Yes, that's right"
    if confirm:
        task = confirm[0]
        response = post(client, task.href, **task.post)
        assert response.status_code == 303
        assert task.key not in {t.key for t in _tasks(demo)}


def _reply_with(profile, case, urls):
    """A stored reply whose reading holds these links, then Autopilot leaving it alone."""
    import json

    from stealth.cases.engine import save_message

    reading = {
        "kind": "verify_link", "confident": True, "quote": "", "urls": urls, "proven": True,
        "sender": "unchecked", "addressed": True,
    }  # fmt: skip
    save_message(
        profile,
        case,
        direction="in",
        kind="reply",
        raw=b"Subject: Confirm\r\n\r\nPlease confirm.",
        rfc_message_id=f"<{len(urls)}-{case.id}-{urls[:1]}@company.test>",
        sender="privacy@company.test",
        subject="Confirm",
        classification=json.dumps(reading),
    )
    events.append(profile.conn, "verify_skipped", case_id=case.id, reason="x", hops=[])


@pytest.fixture
def link_button_on(monkeypatch):
    """The "Open the link" button is held back in this version (`tasks.LINK_BUTTON`). These
    tests of the button itself switch it on; what ships is the test after them."""
    monkeypatch.setattr(tasks, "LINK_BUTTON", True)


def test_a_link_left_for_the_person_is_a_quick_click(client, demo, link_button_on):  # noqa: F811
    with opened(demo) as profile:
        case = next(c for c in all_cases(profile.conn) if c.status is Status.SENT)
        case = transition(profile.conn, case, Status.REPLIED, reason="test")
        _reply_with(profile, case, ["https://links.mailer.example.com/c/abc?token=1"])
        name = case.broker_name
    task = next(t for t in _tasks(demo) if t.key == f"link-{case.id}")
    assert task.text == f"{name} emailed you a link. Click it to finish."
    assert (task.group, task.time, task.external) == (tasks.QUICK, "1 minute", True)
    page = client.get("/needs").text
    assert (
        'href="https://links.mailer.example.com/c/abc?token=1" target="_blank" rel="noopener'
        in page
    )


def test_a_doubtful_link_is_never_a_button(client, demo, link_button_on):  # noqa: F811
    with opened(demo) as profile:
        case = next(c for c in all_cases(profile.conn) if c.status is Status.SENT)
        case = transition(profile.conn, case, Status.REPLIED, reason="test")
        for urls in (
            ["http://links.mailer.example.com/c"],
            ["javascript:alert(1)"],
            [],
            ["https://a.example.com/confirm/1", "https://b.example.com/confirm/2"],
        ):
            _reply_with(profile, case, urls)
            assert not any(t.key.startswith("link-") for t in tasks.for_profile(profile)), urls


def test_as_it_ships_no_link_from_an_email_is_on_a_button(client, demo):  # noqa: F811
    assert tasks.LINK_BUTTON is False
    with opened(demo) as profile:
        case = next(c for c in all_cases(profile.conn) if c.status is Status.SENT)
        case = transition(profile.conn, case, Status.REPLIED, reason="test")
        _reply_with(profile, case, ["https://links.mailer.example.com/c/abc?token=1"])
        for extra in ({}, {"held": True}):
            events.append(
                profile.conn, "verify_skipped", case_id=case.id, reason="x", hops=[], **extra
            )
            found = tasks.for_profile(profile)
            assert not any(t.external or t.key.startswith("link-") for t in found)
            assert all(t.href.startswith("/") for t in found)
            mine = next(t for t in found if t.company == case.broker_name)
            assert (mine.button, mine.href) == ("Read the reply", f"/cases/{case.broker_id}")
    assert "links.mailer.example.com" not in client.get("/needs").text


def test_one_by_one_walks_the_list_and_ends(client, demo):  # noqa: F811
    must = [t for t in _tasks(demo) if t.group != tasks.OPTIONAL]
    first = client.get("/needs/one").text
    assert must[0].text in first and f"1 of {len(must)}" in first and "Skip for now" in first
    last = client.get(f"/needs/one?at={len(must) - 1}").text
    assert must[-1].text in last and "This is the last one." in last
    assert must[-1].text in client.get("/needs/one?at=999").text  # out of range: the last one


def test_the_sidebar_number_matches_the_page(client, demo):  # noqa: F811
    number = tasks.count(_tasks(demo))
    link = client.get("/").text.split('href="/needs"')[1][:400]
    assert f">{number}<" in link


def test_only_searched_one_address_is_never_a_yes_click(demo):  # noqa: F811
    from stealth.inbox import classifier

    with demo.store.open() as profile:
        row = profile.conn.execute(
            "SELECT id, case_id, classification FROM message WHERE direction = 'in' "
            "AND kind = 'reply' AND classification IS NOT NULL ORDER BY id LIMIT 1"
        ).fetchone()
        reading = {**json.loads(row["classification"]), "kind": classifier.SENDER_ONLY}
        reading.update(confident=True, proven=True)
        profile.conn.execute(
            "UPDATE message SET classification = ? WHERE id = ?", (json.dumps(reading), row["id"])
        )
        profile.conn.execute("UPDATE cases SET status = 'replied' WHERE id = ?", (row["case_id"],))
        profile.conn.commit()
        found = [t for t in tasks.for_profile(profile) if t.key.endswith(f"-{row['case_id']}")]
        assert [t.key.split("-")[0] for t in found] == ["sender"]
        assert found[0].group == tasks.DECISION and not found[0].post
        assert "only searched the address" in found[0].text


# What an email can put in front of the person -----------------------------------------------------

FORM_FIRST = "We can't accept requests by email. Please complete our online form:\n{}\n"


def _arrives(profile, demo, case, body, *, vouched, subject="Your request"):  # noqa: F811
    """An email from the company's own address, read as if from a Gmail mailbox."""
    domain = case.broker_domain
    raw = (
        f"From: privacy@{domain}\r\nTo: {profile.mail_account().address}\r\n"
        f"Subject: {subject}\r\n"
        f"Message-ID: <{subject}-{vouched}@{domain}>\r\n\r\n{body}"
    ).encode()
    report = InboxReport()
    handle(
        profile,
        Matcher(profile, demo.brokers()),
        checked_by_gmail(raw, domain, "pass" if vouched else "fail"),
        report,
        follow_links=True,
        get=lambda *_: pytest.fail("a link was opened"),
    )
    return report


@pytest.mark.parametrize("vouched", [True, False])
def test_a_forged_emails_link_is_never_clickable_on_the_company_page(
    client,  # noqa: F811
    demo,  # noqa: F811
    monkeypatch,
    vouched,
):
    monkeypatch.setattr(providers, "authserv_ids", lambda _account: GMAIL)
    with opened(demo) as profile:
        found = [c for c in all_cases(profile.conn) if c.status is Status.SENT and c.contact]
        case = found[0]
        url = f"https://{case.broker_domain}/redirect?to=https://evil.example/phish"
        # It quotes our reference, as anyone who has seen a letter can.
        report = _arrives(
            profile, demo, case, FORM_FIRST.format(url), vouched=vouched, subject=f"Re {case.ref}"
        )
        assert report.replies == [case.broker_name]
    page = client.get(f"/cases/{case.broker_id}").text
    links = re.findall(r"<a [^>]*evil\.example[^>]*>", page)
    assert bool(links) is vouched
    warned = "Stealth won't link to an address in an email it can't check."
    assert (warned in unescape(page)) is not vouched
    said, _, reading = unescape(page).partition("Stealth's reading:")
    assert "redirect?to=https://evil.example/phish" in said  # to read, as the email's words
    assert ("evil.example" in reading) is vouched  # and never as Stealth's


@pytest.mark.parametrize("vouched", [True, False])
def test_a_confirmation_email_for_a_web_form_shows_under_needs_you(
    client,  # noqa: F811
    demo,  # noqa: F811
    monkeypatch,
    vouched,
):
    monkeypatch.setattr(providers, "authserv_ids", lambda _account: GMAIL)
    with opened(demo) as profile:
        found = [c for c in all_cases(profile.conn) if c.status is Status.AWAITING_FORM]
        case = found[0]
        body = "To confirm your removal request, please click the link below:\n"
        body += f"https://{case.broker_domain}/verify?t=1\n"
        assert _arrives(profile, demo, case, body, vouched=vouched).replies == [case.broker_name]
    (task,) = [t for t in _tasks(demo) if t.company == case.broker_name]
    assert task.key == f"form-{case.id}" and task.group == tasks.DECISION
    # No web form was sent, so even a vouched email isn't tied to anything Stealth asked for.
    assert task.text == (
        f"{case.broker_name} emailed you a link to confirm its web form. Read it before you use "
        "it. Stealth couldn't match this to your request."
        if vouched
        else f"An email that says it's from {case.broker_name} asks you to confirm its web form "
        "with a link. Read it before you do anything. This email failed its sender checks. It may "
        "not be from them."
    )
    said = "Stealth couldn't confirm who sent the email."
    assert (said in task.why) is not vouched
    assert not task.external and task.href.startswith(f"/cases/{case.broker_id}/messages/")
    assert "/verify?t=1" in client.get(task.href).text  # as text: the page has no such link
    for path in (task.href, "/needs"):
        assert not re.search(r"<a [^>]*/verify\?t=1", client.get(path).text)


def test_a_confirmation_email_tied_to_a_sent_form_is_said_plainly(demo, monkeypatch):  # noqa: F811
    monkeypatch.setattr(providers, "authserv_ids", lambda _account: GMAIL)
    with opened(demo) as profile:
        found = [c for c in all_cases(profile.conn) if c.status is Status.AWAITING_FORM]
        case = found[0]
        events.append(profile.conn, "form_attempt", case_id=case.id, round=case.round)
        body = "To confirm your removal request, please click the link below:\n"
        body += "https://elsewhere.example/verify?t=1\n"
        _arrives(profile, demo, case, body, vouched=True)
    (task,) = [t for t in _tasks(demo) if t.company == case.broker_name]
    assert task.text == (
        f"{case.broker_name} emailed you a link to confirm its web form. Read the email and decide."
    )
    assert not task.external and task.href.startswith("/cases/")
