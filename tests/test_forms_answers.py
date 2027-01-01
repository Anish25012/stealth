"""Telling the truth after a web form is sent: what counts as a receipt, what may have gone, and
what the person is asked. No browser unless a test says so; made-up companies only."""

import html
import io
import re
import time
import zipfile
from dataclasses import replace
from datetime import timedelta

import pytest

from stealth.cases import engine
from stealth.cases.state import Status, find_case, get_case, transition
from stealth.core import clock
from stealth.core.errors import StealthError
from stealth.db import events
from stealth.forms import flow, receipt
from stealth.forms import window as windows
from stealth.forms.window import CHANGED, FormWindow
from stealth_app import tasks, views
from tests.forms_helpers import (
    THANKS,
    FakeWindow,
    Server,
    broker,
    case_for,
    fake_window,
    prepared,
    removal,
    sent,
)
from tests.test_dashboard import app, client, demo, post, real, wait_for_job  # noqa: F401

pytestmark = pytest.mark.usefixtures("held_back_features_on")

ID = "orbit-data"
FORM, CASE = "/forms/" + ID, "/cases/" + ID


@pytest.fixture(autouse=True)
def _reset():
    FakeWindow.sent, FakeWindow.opened = [], []


# Wording --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        THANKS,
        "Your opt-out request has been received.",
        "We've received your request",
        "We\u2019ve received your deletion request.",
        "Request received",
        "Request submitted successfully!",
        "Thank you, your request has been submitted.",
        "Your request was successfully submitted",
        "Thank you.\nYour request has been received and will be processed within 30 days.",
        "Your request has been submitted. If we are unable to verify your identity we will "
        "contact you.",
        "We have received your request. If you do not hear from us, please try again in 30 days.",
    ],
)
def test_a_receipt(text):
    assert receipt.verdict(text) == receipt.RECEIVED


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Sending\u2026", ""),
        ("Thank you for contacting us.", ""),
        ("Once your request is received we will reply within a month.", ""),
        ("You will get an email when your request has been received.", ""),
        ("Your request will be submitted.", ""),
        ("After your request has been received, we act.", ""),
        ("Has your request been received?", ""),
        ("Your newsletter request has been received.", ""),
        ("Your request to be kept informed has been received.", ""),
        ("Your cancellation request has been received.", ""),
        ("Your request has not been received.", receipt.ERROR),
        ("Your request was not submitted.", receipt.ERROR),
        ("An error occurred. Your request has been received.", receipt.ERROR),
        ("Please enter the code we sent you.", receipt.MORE),
        ("We've emailed you a link. Your request is submitted once you click it.", receipt.MORE),
        (
            "Your request was received but we need you to upload ID before we can act on it.",
            receipt.MORE,
        ),
        ("Your request has been received. Please confirm your email address.", receipt.MORE),
    ],
)
def test_not_a_receipt(text, expected):
    assert receipt.verdict(text) == expected


def test_words_that_were_there_before_say_nothing():
    assert receipt.verdict("Your request has been received", before=THANKS) == receipt.RECEIVED
    assert receipt.verdict(THANKS + ".", before="Hello\n" + THANKS + ".") == ""


# The flow --------------------------------------------------------------------------------------


@pytest.fixture
def one(profile):
    b = broker()
    case = case_for(profile, b)
    profile.save_settings(forms="show")
    return case, {b.id: b}


def fill_and_send(profile, one, **kw):
    case, brokers = one
    with fake_window(**kw) as window:
        item = flow.prepare(profile, case, window, brokers)
        return sent(profile, item, window)


def the_task(profile, brokers):
    (task,) = [t for t in tasks.build(profile, brokers=brokers) if t.company == "Orbit"]
    return task


UNCLEAR = [
    {"page": "Thank you for contacting us."},
    {"page": "An error occurred"},
    {"page": "Please enter the code we sent you."},
    {"error": StealthError(CHANGED)},
    {"error": RuntimeError("the browser went away")},
]


@pytest.mark.parametrize("what", UNCLEAR)
def test_an_unclear_answer_may_have_gone(profile, one, what):
    case, brokers = one
    out = fill_and_send(profile, one, **what)
    assert (
        not out.sent and "It may have gone" in out.reason and "Nothing was sent" not in out.reason
    )
    assert flow.may_have_gone(profile, case) and profile.settings().forms_approved == 0
    task = the_task(profile, brokers)
    assert task.text == "Your form to Orbit may have gone. Check for an email from them."
    assert (task.button, task.href) == ("It went", "/forms/orbit/went")
    assert (task.other, task.other_href) == ("It didn't go", "/forms/orbit/not-gone")
    # Stealth won't fill it in or send it again by itself.
    with fake_window() as window, pytest.raises(StealthError, match="may have gone"):
        flow.prepare(profile, case, window, brokers)
    assert len(FakeWindow.sent) == 1


def test_a_crash_while_sending_may_have_gone(profile, one):
    """Stealth stopped between writing the attempt down and hearing the answer."""
    case, brokers = one
    with fake_window() as window:
        flow._record_attempt(profile, flow.prepare(profile, case, window, brokers), "you")
    assert flow.may_have_gone(profile, case)
    assert the_task(profile, brokers).button == "It went"


def test_it_went_starts_the_clock_on_the_day_it_was_sent(profile, one):
    case, _brokers = one
    fill_and_send(profile, one, page="Hello")
    day = clock.local_date("Europe/London")
    clock.set_time(clock.now() + timedelta(days=3))
    done = flow.it_went(profile, case)
    assert done.status is Status.SENT and done.last_request_on == day
    assert not flow.may_have_gone(profile, done)
    for answer in (flow.it_went, flow.it_did_not_go):
        with pytest.raises(StealthError):
            answer(profile, get_case(profile.conn, case.id))


def test_it_did_not_go_allows_one_more_try(profile, one):
    case, brokers = one
    fill_and_send(profile, one, page="Hello")
    flow.it_did_not_go(profile, case)
    assert not flow.may_have_gone(profile, case)
    assert the_task(profile, brokers).button != "It went"
    assert fill_and_send(profile, one).sent
    assert get_case(profile.conn, case.id).status is Status.SENT


def test_the_next_round_starts_afresh(profile, one):
    case, brokers = one
    assert fill_and_send(profile, one).sent
    case = engine.apply_outcome(profile, get_case(profile.conn, case.id), "removed", actor="you")
    case = transition(profile.conn, case, Status.AWAITING_FORM, reason="repeat request due")
    assert not flow.may_have_gone(profile, case)
    assert fill_and_send(profile, (case, brokers)).sent and len(FakeWindow.sent) == 2


def test_a_failed_picture_does_not_lose_a_confirmed_send(profile, one):
    assert fill_and_send(profile, one, picture_fails=True).sent
    assert get_case(profile.conn, one[0].id).status is Status.SENT
    assert profile.settings().forms_approved == 1


def test_the_form_is_opened_and_not_the_page_that_lists_the_person(profile, one):
    from stealth.scan import results

    case, brokers = one
    results._set_listing(profile, case, "https://orbit.example/people/test-person-london")
    with fake_window() as window:
        flow.prepare(profile, get_case(profile.conn, case.id), window, brokers)
    assert FakeWindow.opened == ["https://orbit.example/remove"]


def test_the_form_gives_the_address_stealth_reads(profile, one):
    person = profile.person()
    person.emails = ["old.address@example.org", "test.person@example.org"]
    profile.save_person(person)
    with fake_window() as window:
        item = flow.prepare(profile, one[0], window, one[1])
    assert item.plan.values["e"] == profile.mail_account().address == "test.person@example.org"
    assert ("email", "test.person@example.org") in item.plan.typed


def test_the_pictures_are_in_the_evidence_pack(profile, one):
    assert fill_and_send(profile, one).sent
    pack = zipfile.ZipFile(
        io.BytesIO(views.evidence_pack(profile, get_case(profile.conn, one[0].id)))
    )
    assert len([n for n in pack.namelist() if n.endswith(".png")]) == 2
    assert "form_sent" in pack.read("manifest.json").decode()


# The robot check --------------------------------------------------------------------------------


def test_the_person_is_let_through_to_a_robot_check_once(profile, one):
    case, brokers = one
    with fake_window(robot=True) as window:
        item = flow.prepare(profile, case, window, brokers)
        assert not flow.send(profile, item, window, actor="you").sent
        assert not flow.sent_by_person(profile, item, window).sent  # not let through yet
        assert not flow.may_have_gone(profile, case)
        flow.hand_over(profile, item, window)
        assert flow.may_have_gone(profile, case)  # on record before the way out is opened
        with pytest.raises(StealthError):
            flow.hand_over(profile, item, window)
        out = flow.sent_by_person(profile, item, window)
        assert out.again and not out.sent and "hasn't gone yet" in out.reason
        window.passed = 1  # their button was pressed, and one submission left
        assert flow.sent_by_person(profile, item, window).sent
    assert profile.settings().forms_approved == 0  # the person sent that one, not Stealth


@pytest.mark.parametrize("left", [0, 1, None])
def test_closing_a_form_after_the_robot_check(profile, one, left):
    case, brokers = one
    with fake_window(robot=True) as window:
        item = flow.prepare(profile, case, window, brokers)
        flow.hand_over(profile, item, window)
        window.passed = left
        flow.let_go(profile, item)
    # Only when Stealth knows that nothing left is it as if it never happened.
    assert flow.may_have_gone(profile, case) is (left != 0)


# With a real browser: waiting for the answer ------------------------------------------------------


@pytest.fixture
def live(profile):
    with Server() as site:
        site.pages["/"] = removal()
        b = broker(form_url=site.origin + "/")
        case = case_for(profile, b)
        profile.save_settings(forms="show")
        window = FormWindow(headless=True, demo_origin=site.origin)
        try:
            yield (
                site,
                window,
                case,
                lambda: sent(profile, prepared(profile, case, window, {b.id: b}), window),
            )
        finally:
            window.close()


def slowly(h):
    time.sleep(7)
    h.html(THANKS)


def top_first(h):
    h.head()
    h.wfile.write(b"<!doctype html><html><head><title>Thanks</title>")
    h.wfile.flush()
    time.sleep(1)
    h.wfile.write(("</head><body>" + THANKS).encode())


def words_later(h):
    h.html(
        "<p id=s>Sending\u2026</p><script>setTimeout(()=>{s.textContent='" + THANKS + "'},1500)"
        "</script><form action=/search><input name=q></form>"
    )


def moved(h):
    h.head(303, Location="/thanks")


@pytest.mark.parametrize("answer", [slowly, top_first, words_later, moved])
def test_stealth_waits_for_the_answer(profile, live, answer):
    site, _, case, go = live
    site.answer, site.pages["/thanks"] = answer, THANKS
    out = go()
    assert out.sent and len(site.posts) == 1
    assert get_case(profile.conn, case.id).status is Status.SENT


def test_a_page_that_says_sending_first(profile, live):
    site, _, _, go = live
    site.pages["/"] = removal(
        more="""<p id=s></p><script>f.addEventListener('submit',async e=>{
        e.preventDefault(); s.textContent='Sending...';
        const r=await fetch('/submit',{method:'POST',body:new URLSearchParams(new FormData(f))});
        const t=await r.text(); setTimeout(()=>{s.textContent=t},1000)})</script>"""
    )
    assert go().sent and len(site.posts) == 1


def test_the_form_coming_back_is_not_a_receipt(profile, live, monkeypatch):
    monkeypatch.setattr(windows, "ANSWER", 4.0)
    site, _, case, go = live
    site.answer = lambda h: h.html(removal(more=f"<p>{THANKS}</p>"))
    out = go()
    assert not out.sent and "form came back" in out.reason
    assert flow.may_have_gone(profile, case)


def test_a_page_their_server_calls_an_error_is_not_a_receipt(profile, live, monkeypatch):
    monkeypatch.setattr(windows, "ANSWER", 4.0)
    site, _, case, go = live
    site.answer = lambda h: h.html(THANKS, code=500)
    out = go()
    assert not out.sent and "website reported a problem" in out.reason
    assert flow.may_have_gone(profile, case)


@pytest.mark.parametrize("_again", range(3))
def test_a_line_that_drops_may_have_gone(profile, live, monkeypatch, _again):
    monkeypatch.setattr(windows, "ANSWER", 6.0)
    site, _, case, go = live
    site.answer = lambda h: h.connection.close()
    out = go()
    assert not out.sent and "may have gone" in out.reason and "stopped answering" in out.reason
    assert len(site.posts) == 1 and flow.may_have_gone(profile, case)


# The app's pages ----------------------------------------------------------------------------------


def words(page):
    main = page.split("<main", 1)[-1].split("</main>")[0]
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", main)).split())


@pytest.fixture
def fake(client, demo, monkeypatch):  # noqa: F811
    """Fill in the demo's form with a window that has no browser."""
    made = []

    def start(**kw):
        def make():
            window = FakeWindow(**kw)
            window.demo_origin = demo.forms_site.origin
            made.append(window)
            return window

        monkeypatch.setattr(demo, "form_window", make)
        assert post(client, "/settings/forms", forms="show").status_code == 303
        job, _ = wait_for_job(client, post(client, FORM + "/fill"))
        assert job.state == "done", job.error
        return demo.review.token

    start.made = made
    return start


def test_the_review_page_lists_what_was_typed_as_words(client, demo, fake):  # noqa: F811
    fake()
    with demo.store.open() as profile:
        person = profile.person()
    page = client.get(FORM).text
    listed = page.split("What Stealth filled in")[1].split("</dl>")[0]
    assert person.display_name in listed and person.emails[0] in listed
    assert "<dt>Your name</dt>" in listed and "Nothing has left your computer yet." in page


def test_the_review_page_says_the_sites_own_button_does_nothing_here(client, fake):  # noqa: F811
    fake()
    fake.made[-1].pressed = True
    assert "own button doesn't work here" in words(client.get(FORM).text)


@pytest.mark.parametrize(
    "kw", [{"error": StealthError(CHANGED)}, {"error": RuntimeError("x")}, {"page": "Hello"}]
)
def test_a_fault_while_sending_never_says_nothing_was_sent(client, demo, fake, kw):  # noqa: F811
    token = fake(**kw)
    page = words(post(client, FORM + "/send", review=token).text)
    assert "may have gone" in page and "othing was sent" not in page
    assert "It went" in page and "It didn't go" in page
    assert "Your form to Orbit Data may have gone." in words(client.get("/needs").text)
    # Opening the page again asks the same question, and offers no second try.
    again = client.get(FORM).text
    assert "It went" in again and FORM + "/fill" not in again
    job, _ = wait_for_job(client, post(client, FORM + "/fill"))
    assert job.state == "failed" and len(FakeWindow.sent) == 1


def test_a_fault_after_a_receipt_is_still_sent(client, demo, fake, monkeypatch):  # noqa: F811
    token = fake()
    real_save = flow._save

    def save(profile, c, kind, png):
        if kind == "form_sent":
            raise PermissionError("antivirus is holding the file")
        real_save(profile, c, kind, png)

    monkeypatch.setattr(flow, "_save", save)
    assert post(client, FORM + "/send", review=token).headers["location"] == CASE


@pytest.mark.parametrize("answer", ["went", "not-gone"])
def test_the_two_answers(client, demo, fake, answer):  # noqa: F811
    post(client, FORM + "/send", review=fake(page="Hello"))
    for page in (client.get("/needs").text, client.get(CASE).text):
        assert f'action="{FORM}/went"' in page and f'action="{FORM}/not-gone"' in page
    assert CASE + "/form-done" not in page  # its own page asks this instead
    assert client.post(f"{FORM}/{answer}").status_code == 403  # no token, no change
    assert post(client, f"{FORM}/{answer}").headers["location"] == CASE
    with demo.store.open() as profile:
        case = find_case(profile.conn, ID)
        assert case.status is (Status.SENT if answer == "went" else Status.AWAITING_FORM)
        assert not flow.may_have_gone(profile, case)
        last = [e for e in events.for_case(profile.conn, case.id) if e["type"] == "form_unsent"]
        assert [e["actor"] for e in last] == ([] if answer == "went" else ["you"])
    assert ("Fill in the form" in client.get(FORM).text) is (answer == "not-gone")


def test_the_robot_check_in_steps(client, demo, fake):  # noqa: F811
    token = fake(robot=True)
    page = client.get(FORM).text
    assert "Go to the robot check" in page and FORM + "/sent" not in page
    assert FORM + "/send" not in page
    assert post(client, FORM + "/robot", review=token).headers["location"] == FORM
    page = client.get(FORM).text
    assert "Tick the robot check." in page and FORM + "/sent" in page
    early = post(client, FORM + "/sent", review=token)
    assert "hasn't gone yet" in words(early.text) and FORM + "/sent" in early.text
    demo.review.item.window.passed = 1
    assert post(client, FORM + "/sent", review=token).headers["location"] == CASE


def test_a_form_page_with_no_profile(client, real):  # noqa: F811
    assert client.get("/forms/x").status_code < 500


# Things that already worked, kept that way ------------------------------------------------------


@pytest.mark.parametrize(
    "change", ["this company off", "all off", "skipped", "done by hand", "sent elsewhere"]
)
def test_a_change_between_filling_and_sending(profile, one, change):
    case, brokers = one
    with fake_window() as window, fake_window() as other:
        item = flow.prepare(profile, case, window, brokers)
        if change == "this company off":
            profile.save_settings(forms_off=[case.broker_id])
        elif change == "all off":
            profile.save_settings(forms="off")
        elif change == "skipped":
            engine.skip(profile, case.broker_id)
        elif change == "done by hand":
            engine.form_done(profile, case.broker_id)
        else:
            assert sent(profile, flow.prepare(profile, case, other, brokers), other).sent
            FakeWindow.sent.clear()
        assert not sent(profile, item, window).sent
    assert not FakeWindow.sent


def test_someone_elses_mailbox_is_left_to_the_person(profile, one):
    profile.save_mail_account(replace(profile.mail_account(), is_own_mailbox=False))
    with fake_window() as window:
        item = flow.prepare(profile, one[0], window, one[1])
    assert item.plan.blockers and not item.plan.values


def test_a_second_fill_replaces_the_first(client, fake):  # noqa: F811
    old, new = fake(), fake()
    assert old != new
    post(client, FORM + "/send", review=old)
    assert not FakeWindow.sent
    post(client, FORM + "/send", review=new)
    assert len(FakeWindow.sent) == 1


def test_switching_a_company_off_closes_its_form(client, demo, fake):  # noqa: F811
    token = fake()
    assert post(client, CASE + "/forms").status_code == 303
    assert demo.review is None
    post(client, FORM + "/send", review=token)
    assert not FakeWindow.sent
