"""Attack on what follows from an email, on the 14 more days and on out-of-date pages. Made-up
companies, mail servers on this computer. A failing test here is a defect."""

import json
from datetime import timedelta

import pytest

pytest.importorskip("fastapi")

from stealth import unsure
from stealth.cases import engine, waiting
from stealth.cases.state import Status, find_case
from stealth.inbox import responses
from stealth.inbox.processor import process_inbox
from tests.helpers import email_broker, form_broker, form_on, registry
from tests.test_bounces import forge
from tests.test_dashboard import app, client, demo, real  # noqa: F401
from tests.test_email_notes import pages  # noqa: F401
from tests.test_lifecycle import START, go_to
from tests.test_more_time import DAY, _start, waiting_until_late
from tests.test_old_pages import send
from tests.test_round_three import given
from tests.test_sender_evidence import gmail, in_doubt, second_round, stored  # noqa: F401
from tests.test_sender_evidence import says as gmail_says
from tests.test_verify_relay import ACME, CLICK, world  # noqa: F401
from tests.test_waiting import confirmed_myself, says

ACK = "Thank you. We have received your request and will respond within one month."
VAGUE = "Can you call us?"
ID = "To proceed, please send a copy of your passport so we can verify your identity."


def as_kept_by_0_5_2(w):
    """What 0.5.1 and 0.5.2 kept: who sent it, to whom and when, but no `latest` or `named`."""
    for number, data in stored(w):
        for later in ("latest", "named"):
            data.pop(later, None)
        w.profile.conn.execute(
            "UPDATE message SET classification = ? WHERE id = ?", (json.dumps(data), number)
        )


# A complaint that says "you never answered" over a reply ---------------------------------------


@pytest.mark.parametrize("text", [VAGUE, ID])
def test_no_complaint_of_silence_goes_over_a_reply_once_the_deadline_has_passed(
    gmail,  # noqa: F811
    text,
):
    """`stealth complain acme`: the case has only moved from "replied" to "needs you" (or waits
    for ID). The complaint says that they never answered."""
    gmail_says(gmail, text, result="pass")
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    go_to(START + timedelta(days=45))
    gmail.cycle()
    assert gmail.case().status in (Status.NEEDS_YOU, Status.ID_REQUESTED)
    before = len(gmail.smtp.delivered)
    with pytest.raises(engine.ComplaintNotDueError):
        engine.send_complaint(gmail.profile, gmail.case(), gmail.transport)
    assert len(gmail.smtp.delivered) == before


def test_control_no_complaint_over_one_just_come(gmail):  # noqa: F811
    gmail_says(gmail, VAGUE, result="pass")
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    with pytest.raises(engine.ComplaintNotDueError):
        engine.send_complaint(gmail.profile, gmail.case(), gmail.transport)


# Replies stored by 0.5.2 -----------------------------------------------------------------------


@pytest.mark.parametrize("old", [False, True])
def test_a_question_an_honest_reply_settled_stays_settled_after_the_update(gmail, old):  # noqa: F811
    """On the letter's own thread, from a help desk Gmail can't vouch for. 0.5.2 took it to show
    that the letter arrived, and so does this version for a new one (old=False: control)."""
    forge(gmail)
    gmail.cycle()
    assert waiting.unsure_bounce(gmail.profile.conn, gmail.case()) is not None
    gmail_says(gmail, ACK, result=None)
    gmail.cycle()
    assert waiting.unsure_bounce(gmail.profile.conn, gmail.case()) is None
    if old:
        as_kept_by_0_5_2(gmail)
        gmail.cycle()
    assert waiting.unsure_bounce(gmail.profile.conn, gmail.case()) is None


@pytest.mark.parametrize("old", [False, True])
def test_an_old_reference_from_before_the_update_does_not_answer_a_bounce(gmail, old):  # noqa: F811
    """It only quotes the reference, which last round's letter carried too."""
    day = second_round(gmail)
    forge(gmail)
    gmail.cycle()
    gmail_says(gmail, ACK, result="pass", quote_only=True, day=day + DAY)
    gmail.cycle()
    if old:
        as_kept_by_0_5_2(gmail)
        gmail.cycle()
    assert waiting.unsure_bounce(gmail.profile.conn, gmail.case()) is not None


# Fourteen more days ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "link",
    [
        ACME + "#again",  # control: known as the same link already
        ACME.replace("https://acme", "HTTPS://ACME"),  # control
        ACME + "&utm_source=x",  # control
        ACME + "&_kx=klaviyo77",
        ACME + "&elqTrackId=77",
        ACME.replace("/verify", "/verify/"),
        "https://links.acme.example/c/77",
    ],
)
def test_one_page_gives_time_once(world, link):  # noqa: F811
    due = waiting_until_late(world)
    until = confirmed_myself(world).reply_by
    says(world, CLICK.format(link), (due + 10 * DAY - _start(world)).days)
    if responses.link_to_confirm(world.profile, world.case()) is not None:
        confirmed_myself(world)
    assert world.case().reply_by == until and sum(given(world)) == 1


# Pages ------------------------------------------------------------------------------------------


@pytest.fixture
def two_people(store, person):
    """Two people on one computer, each with a letter to acme and a form at formco to deal with.
    `web` shows the second; `old(action)` is what the first one's page of that form carried."""
    from fastapi.testclient import TestClient

    from stealth.profiles.store import MailAccount
    from stealth_app.server import create_app
    from stealth_app.workspace import RealWorkspace

    listed = registry(email_broker("acme"), form_broker("formco"))
    ids = []
    for _ in range(2):
        profile_id, _code = store.create()
        ids.append(profile_id)
        with store.open(profile_id) as p:
            p.save_person(person)
            p.save_mail_account(
                MailAccount(
                    provider="smtp",
                    address="test.person@example.org",
                    smtp_host="127.0.0.1",
                    smtp_port=1,
                    smtp_security="none",
                    imap_host="127.0.0.1",
                    imap_port=1,
                    imap_security="none",
                    username="test.person@example.org",
                ),
                password="pw",
            )
            p.save_settings(autopilot=False)
            engine.open_cases(p, listed, hold=True)
    ws = RealWorkspace(store)
    ws.brokers = lambda: listed
    made = create_app("t" * 43, 50127, workspace=ws)
    web = TestClient(made, base_url="http://127.0.0.1:50127", follow_redirects=False)
    assert web.get("/auth", params={"t": "t" * 43}).status_code == 303

    def press(page, action, fields, whose):
        """Open the first person's page, switch, then press a button on it."""
        store.set_active(ids[0])
        old = form_on(web.get(page).text, action)
        assert send(web, "/people/switch", {"csrf": old["csrf"], "profile": ids[whose]})
        assert store.active_id() == ids[whose]
        sent = send(web, action, {**old, **fields})
        if "/jobs/" in sent.headers.get("location", ""):
            made.state.dashboard.jobs.wait(sent.headers["location"].rsplit("/", 1)[-1])
        with store.open(ids[whose]) as p:
            return {c: find_case(p.conn, c).status for c in ("acme", "formco")}

    return press


PRESSES = {
    "approve": ("/approve", "/approve", {"broker": "acme", "action": "approve"}, "acme"),
    "skip": ("/approve", "/approve", {"broker": "acme", "action": "skip"}, "acme"),
    "form done": ("/cases/formco", "/cases/formco/form-done", {}, "formco"),
}


@pytest.mark.parametrize("name", PRESSES)
def test_a_button_on_one_persons_page_does_nothing_to_anyone_elses(two_people, name):
    """The window has been switched to the other person since the page was opened."""
    page, action, fields, company = PRESSES[name]
    now = two_people(page, action, fields, 1)
    assert now[company] in (Status.DRAFT, Status.AWAITING_FORM)


@pytest.mark.parametrize("name", PRESSES)
def test_control_the_same_buttons_work_for_the_person_shown(two_people, name):
    page, action, fields, company = PRESSES[name]
    now = two_people(page, action, fields, 0)
    assert now[company] not in (Status.DRAFT, Status.AWAITING_FORM)


def test_did_this_email_go_needs_the_email_named(in_doubt, store):  # noqa: F811
    """Without `email`, the route answers about whichever one there is."""
    from fastapi.testclient import TestClient

    from stealth_app.server import create_app
    from stealth_app.workspace import RealWorkspace

    made = create_app("t" * 43, 50127, workspace=RealWorkspace(store))
    web = TestClient(made, base_url="http://127.0.0.1:50127", follow_redirects=False)
    assert web.get("/auth", params={"t": "t" * 43}).status_code == 303
    old = form_on(web.get("/cases/acme").text, "/cases/acme/unsure")
    send(web, "/cases/acme/unsure", {"csrf": old["csrf"], "went": "yes"})
    assert len(unsure.every(in_doubt.profile)) == 1


def test_no_complaint_goes_before_the_deadline(gmail):  # noqa: F811
    """`stealth complain acme` on the fifth day: "you did not reply"."""
    go_to(START + timedelta(days=5))
    before = len(gmail.smtp.delivered)
    with pytest.raises(engine.ComplaintNotDueError):
        engine.send_complaint(gmail.profile, gmail.case(), gmail.transport)
    assert len(gmail.smtp.delivered) == before
