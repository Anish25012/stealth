"""The dashboard, driven through its pages against the demo and real local mail servers."""

import email
import email.policy
import hashlib
import io
import json
import re
import zipfile
from email.message import EmailMessage

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from stealth.cases.state import Status, all_cases, find_case
from stealth.core.logging_scrub import clear_known_values
from stealth.demo import DRAFTS
from stealth.inbox import responses
from stealth_app import views
from stealth_app.server import create_app
from stealth_app.workspace import RealWorkspace
from tests.helpers import form_on

TOKEN = "t" * 43
PORT = 50124
BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture(autouse=True)
def _forget_scrub_values():
    yield
    clear_known_values()


@pytest.fixture
def real(store):
    return RealWorkspace(store)


@pytest.fixture
def app(real):
    application = create_app(TOKEN, PORT, workspace=real)
    yield application
    state = application.state.dashboard
    if state.demo is not None:
        state.demo.close()


@pytest.fixture
def client(app):
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    assert client.get("/auth", params={"t": TOKEN}).status_code == 303
    return client


def csrf(client):
    return client.app.state.dashboard.csrf


def post(client, url, **fields):
    data = {"csrf": csrf(client), **fields}
    return client.post(url, data=data)


def form_on_page(client, page, action):
    """The hidden parts of the form on `page` that goes to `action`, as a press would send them."""
    return form_on(client.get(page).text, action)


def complain(client, company):
    """Press "Send formal complaint" on the company's page."""
    action = f"/cases/{company}/complain"
    return client.post(action, data=form_on_page(client, f"/cases/{company}", action))


@pytest.fixture
def demo(client):
    response = post(client, "/demo/start")
    assert response.status_code == 303
    return client.app.state.dashboard.demo


def about_now(demo, broker):
    """What a form on the company's page would say it is about, for one the page doesn't have."""
    with demo.store.open() as profile:
        return responses.question(profile, find_case(profile.conn, broker))


def wait_for_job(client, response):
    assert response.status_code == 303, response.text
    job_id = response.headers["location"].rsplit("/", 1)[-1]
    job = client.app.state.dashboard.jobs.wait(job_id)
    page = client.get(f"/jobs/{job_id}")
    assert page.status_code == 200
    return job, page


def statuses(demo):
    with demo.store.open() as profile:
        return {c.broker_id: c.status for c in all_cases(profile.conn)}


# Acceptance check -------------------------------------------------------------------------


def test_acceptance_dashboard_loads_lists_demo_cases_and_approves_a_send(client, demo):
    """Phase 2 acceptance: the dashboard loads, lists demo cases and approves a send."""
    overview = client.get("/")
    assert overview.status_code == 200
    assert "Dashboard" in overview.text and "Alex Example" in overview.text

    listing = client.get("/cases")
    for name in ("Prompt Data Ltd", "Silent Lists Ltd", "Refusing Corp", "New Lists Ltd"):
        assert name in listing.text

    approve = client.get("/approve")
    assert "New Lists Ltd" in approve.text and "People Finder UK" in approve.text
    assert "Article 17" in approve.text  # the letter itself is shown before approval
    before = len(demo.smtp.delivered)

    job, page = wait_for_job(
        client,
        client.post(
            "/approve", data={"csrf": csrf(client), "broker": list(DRAFTS), "action": "approve"}
        ),
    )
    assert job.state == "done", job.error
    assert "Letters sent to: New Lists Ltd, People Finder UK." in page.text
    sent = demo.smtp.delivered[before:]
    assert sorted(d.recipients[0] for d in sent) == [
        "privacy@new-lists.test",
        "privacy@people-finder.test",
    ]
    assert all(statuses(demo)[b] is Status.SENT for b in DRAFTS)
    assert "Nothing to approve" in client.get("/approve").text


# Pages ------------------------------------------------------------------------------------


def test_with_no_profile_the_welcome_page_offers_the_demo(client):
    page = client.get("/")
    assert "Welcome to Stealth" in page.text
    assert 'action="/demo/start"' in page.text


@pytest.mark.parametrize(
    ("url", "title"),
    [
        ("/cases", "Requests"),
        ("/scan", "Exposure"),
        ("/protect", "Protect yourself"),
        ("/recovery", "Something&#39;s gone wrong"),
        ("/old-accounts", "Find my old accounts"),
        ("/needs", "Needs you"),
        ("/approve", "Waiting for your OK"),
        ("/reports", "Reports"),
        ("/sent-automatically", "Sent automatically"),
    ],
)
def test_with_no_profile_every_tab_opens_and_says_why_its_empty(client, url, title):
    # These used to bounce back to the welcome page, which looked like the click did nothing.
    page = client.get(url)
    assert page.status_code == 200
    assert f"<h1>{title}</h1>" in page.text
    assert "Nothing here until Stealth is set up" in page.text
    assert 'href="/setup"' in page.text and 'action="/demo/start"' in page.text
    assert 'aria-current="page"' in page.text  # the sidebar shows where you are


def test_overview_counts_every_group(client, demo):
    page = client.get("/").text
    stat = r'data-stat="(\w+)".*?<span class="strip-number">(\d+)</span>'
    counts = dict(re.findall(stat, page, re.S))
    # Seven of the ten companies have been written to, one of them through its own web form;
    # two letters wait for an OK. "Deleted" and "Held nothing" are counted apart, never added up.
    # Scheduled: the repeat checks booked with the two companies that answered.
    assert counts == {
        "written": "7",
        "progress": "1",
        "deleted": "1",
        "held": "1",
        "scheduled": "2",
    }
    assert re.search(r'class="score-chip".*?<strong>\d+</strong>', page, re.S)
    # Needs you is the letters to approve (2) plus the things only the person can do (4), and the
    # one problem: seven in all, as the sidebar says.
    card = re.search(r'id="needs-h">Needs you</h2>\s*<span class="count">(\d+)</span>', page)
    side = re.search(r'aria-label="(\d+) waiting"', page)
    assert card and side and card.group(1) == side.group(1)  # one number, wherever it shows


def test_filtering_the_list_by_group(client, demo):
    page = client.get("/cases", params={"group": "done"}).text
    assert "Prompt Data Ltd" in page and "Find-a-Neighbour" in page
    assert "Silent Lists Ltd" not in page


def test_a_late_company_is_marked_late(client, demo):
    page = client.get("/cases").text
    row = re.search(r"Silent Lists Ltd.*?</tr>", page, re.S).group(0)
    assert "Late" in row


def test_case_page_shows_history_and_the_choices_that_apply(client, demo):
    page = client.get("/cases/chatty-data").text
    assert "Reply to read" in page
    assert "Removal request sent" in page and "Reply received" in page
    assert "We are looking into this" in page  # the reply sits beside the question about it
    assert 'value="removed"' in page and 'value="refused"' in page
    assert 'value="escalated"' not in page  # not until it's ready for the ICO


def test_saving_what_a_reply_meant(client, demo):
    path = "/cases/chatty-data/outcome"
    form = form_on_page(client, "/cases/chatty-data", path)
    response = post(client, path, **form, outcome="removed")
    assert response.status_code == 303
    assert statuses(demo)["chatty-data"] is Status.REMOVED


def test_an_outcome_that_does_not_apply_is_refused(client, demo):
    about = about_now(demo, "prompt-data")
    response = post(client, "/cases/prompt-data/outcome", about=about, outcome="info_supplied")
    assert response.status_code == 400
    assert "Choose one of the answers listed" in response.text
    assert statuses(demo)["prompt-data"] is Status.REMOVED


def test_unknown_company_gets_a_friendly_page(client, demo):
    response = client.get("/cases/no-such-company")
    assert response.status_code == 400
    assert "Stealth has no case for that company." in response.text


def test_case_urls_need_the_exact_id(client, demo):
    """The command line matches names loosely; a URL must not pick a different company."""
    assert client.get("/cases/silent").status_code == 400


def test_skipping_drafts_from_the_approval_page(client, demo):
    response = client.post(
        "/approve", data={"csrf": csrf(client), "broker": ["new-lists"], "action": "skip"}
    )
    assert response.status_code == 303
    assert statuses(demo)["new-lists"] is Status.SKIPPED
    assert statuses(demo)["people-finder"] is Status.DRAFT


def test_approving_with_nothing_ticked_explains(client, demo):
    response = post(client, "/approve", action="approve")
    assert response.status_code == 400
    assert "No letters were ticked" in response.text


def test_run_cycle_holds_complaints_and_new_letters_for_your_ok(client, demo):
    before = len(demo.smtp.delivered)
    job, page = wait_for_job(client, post(client, "/cycle"))
    assert job.state == "done", job.error
    assert "Deadline passed, complaint waiting for your OK: Silent Lists Ltd." in page.text
    assert "Formal complaints sent to" not in page.text
    assert "Needs you: Form Only Ltd." in page.text
    assert "2 letters are waiting for your OK" in page.text
    assert demo.smtp.delivered[before:] == []  # nothing went without approval
    assert statuses(demo)["silent-lists"] is Status.SENT
    assert statuses(demo)["new-lists"] is Status.DRAFT
    needs = client.get("/needs").text
    assert 'href="/cases/silent-lists?from=needs"' in needs and "Deadline passed" in needs
    case_page = client.get("/cases/silent-lists").text
    assert "didn't answer by the deadline" in case_page and "Send formal complaint" in case_page
    # Pressing the button is the OK, and the letter says they didn't reply (not that they refused).
    job, _page = wait_for_job(client, complain(client, "silent-lists"))
    assert job.state == "done", job.error
    assert statuses(demo)["silent-lists"] is Status.COMPLAINT_SENT
    sent = demo.smtp.delivered[-1]
    assert "privacy@silent-lists.test" in sent.recipients
    assert "refus" not in sent.message.get_body().get_content().lower()


def test_run_cycle_complains_by_itself_once_you_turn_that_on(client, demo):
    page = client.get("/settings").text
    assert 'id="f-auto_complaints" name="auto_complaints" value="yes">' in page  # off
    assert post(client, "/settings/complaints", auto_complaints="yes").status_code == 303
    assert 'name="auto_complaints" value="yes" checked' in client.get("/settings").text
    before = len(demo.smtp.delivered)
    job, page = wait_for_job(client, post(client, "/cycle"))
    assert job.state == "done", job.error
    assert "Formal complaints sent to: Silent Lists Ltd." in page.text
    recipients = [d.recipients[0] for d in demo.smtp.delivered[before:]]
    assert recipients == ["privacy@silent-lists.test"]  # the drafts stayed unsent
    assert statuses(demo)["new-lists"] is Status.DRAFT
    post(client, "/settings/complaints")
    with demo.store.open() as profile:
        assert profile.settings().auto_complaints is False


def test_sending_a_complaint_after_a_refusal(client, demo):
    job, _page = wait_for_job(client, complain(client, "refusing-corp"))
    assert job.state == "done", job.error
    assert statuses(demo)["refusing-corp"] is Status.COMPLAINT_SENT
    assert demo.smtp.delivered[-1].recipients[0] == "privacy@refusing-corp.test"


def test_the_case_page_shows_stealths_reading_and_a_drafted_answer(client, demo):
    page = client.get("/cases/chatty-data").text
    assert "Stealth's reading: they want more details." in page
    assert "It isn't sure" in page  # a mixed reply: it deleted one thing, asked about another
    assert re.search(r'value="id_requested" required checked', page)  # its guess, preselected
    assert "Send them the details they asked for" in page
    assert "alex.example@stealth-demo.test" in page  # the draft gives the details from the profile


def test_sending_the_drafted_answer_restarts_their_clock(client, demo):
    path = "/cases/chatty-data/respond"
    form = form_on_page(client, "/cases/chatty-data", path)
    job, _page = wait_for_job(client, post(client, path, **form))
    assert job.state == "done", job.error
    sent = demo.smtp.delivered[-1]
    assert sent.recipients[0] == "privacy@chatty-data.test"
    assert sent.message["In-Reply-To"]  # threaded under their email
    assert "details I use" in sent.message.get_body().get_content()
    with demo.store.open() as profile:
        case = find_case(profile.conn, "chatty-data")
    assert case.status is Status.SENT and case.deadline_on is not None
    page = client.get("/cases/chatty-data").text
    assert "Your answer to their request sent" in page


def test_there_is_nothing_to_answer_on_a_finished_case(client, demo):
    before = len(demo.smtp.delivered)
    about = about_now(demo, "prompt-data")
    response = post(client, "/cases/prompt-data/respond", about=about)
    assert response.status_code == 400
    assert len(demo.smtp.delivered) == before


def test_replies_stealth_read_by_itself_say_so(client, demo):
    page = client.get("/cases/prompt-data").text
    assert "Stealth&#39;s reading: They&#39;ve deleted your data" in page


def test_ico_draft_is_refused_until_ready(client, demo):
    response = post(client, "/cases/silent-lists/ico")
    assert response.status_code == 400
    assert "ready for a complaint to the ICO yet" in response.text


def test_a_second_job_waits_for_the_first(client, demo):
    demo.lock.acquire()
    try:
        response = post(client, "/cycle")
        assert response.status_code == 409
        assert "Stealth is finishing something else" in response.text
        response = post(client, "/cases/chatty-data/outcome", outcome="removed")
        assert response.status_code == 409
        assert statuses(demo)["chatty-data"] is Status.REPLIED
    finally:
        demo.lock.release()


def test_leaving_the_demo_deletes_it(client, demo):
    folder = demo.store.home
    assert folder.exists()
    assert post(client, "/demo/stop").status_code == 303
    assert not folder.exists()
    assert "Welcome to Stealth" in client.get("/").text


PAGES = (
    "/",
    "/cases",
    "/cases/chatty-data",
    "/approve",
    "/needs",
    "/reports",
    "/settings",
    "/scan",
    "/protect",
    "/recovery",
    "/old-accounts",
    "/companies/add",
)


def test_every_page_has_help_and_one_h1(client, demo):
    for url in PAGES:
        page = client.get(url).text
        assert page.count("<h1") == 1, url
        assert "Help with this page" in page, url
        assert 'href="#main"' in page, url  # skip link


# Replies are hostile input ------------------------------------------------------------------


def _add_reply(demo, broker_id, message: EmailMessage):
    """Store a reply as evidence the way the inbox does, without going through IMAP."""
    from stealth.cases import engine

    with demo.store.open() as profile:
        case = find_case(profile.conn, broker_id)
        engine.save_message(
            profile,
            case,
            direction="in",
            kind="reply",
            raw=message.as_bytes(),
            rfc_message_id=f"<{broker_id}-hostile@test>",
            sender=message["From"],
            subject=message["Subject"],
        )
        row = profile.conn.execute("SELECT max(id) FROM message").fetchone()
        return row[0]


def test_html_in_a_reply_is_never_rendered(client, demo):
    message = EmailMessage()
    message["From"] = "privacy@chatty-data.test"
    message["Subject"] = "<script>alert(1)</script>Re: your request"
    message.set_content(
        "<html><head><style>p{}</style><script>steal()</script></head><body>"
        '<p>We have <b>erased</b> your data.</p><img src="https://tracker.test/pixel.gif">'
        "</body></html>",
        subtype="html",
    )
    message_id = _add_reply(demo, "chatty-data", message)
    page = client.get(f"/cases/chatty-data/messages/{message_id}").text
    assert "We have\nerased\nyour data." in page or "We have erased your data." in page
    assert "<script>" not in page and "steal()" not in page
    assert "&lt;script&gt;alert(1)" in page  # the subject is shown, escaped
    assert "tracker.test" not in page
    assert "<b>" not in page


def test_plain_text_replies_are_escaped(client, demo):
    message = EmailMessage()
    message["From"] = "privacy@chatty-data.test"
    message["Subject"] = "Hello"
    message.set_content('Click <a href="https://evil.test">here</a>')
    message_id = _add_reply(demo, "chatty-data", message)
    page = client.get(f"/cases/chatty-data/messages/{message_id}").text
    assert "&lt;a href=" in page
    assert '<a href="https://evil.test">' not in page


def test_a_message_from_another_case_is_not_shown(client, demo):
    with demo.store.open() as profile:
        other = profile.conn.execute(
            "SELECT m.id FROM message m JOIN cases c ON c.id = m.case_id "
            "WHERE c.broker_id = 'prompt-data' LIMIT 1"
        ).fetchone()[0]
    response = client.get(f"/cases/chatty-data/messages/{other}")
    assert response.status_code == 400


def test_a_changed_evidence_file_is_flagged(client, demo):
    with demo.store.open() as profile:
        row = profile.conn.execute(
            "SELECT m.id, m.path FROM message m JOIN cases c ON c.id = m.case_id "
            "WHERE c.broker_id = 'prompt-data' AND m.direction = 'out'"
        ).fetchone()
        (profile.folder / row["path"]).write_bytes(b"Subject: edited\n\ntampered")
    page = client.get(f"/cases/prompt-data/messages/{row['id']}").text
    assert "no longer matches" in page


def test_html_to_text_drops_scripts_and_keeps_words():
    text = views.html_to_text("<p>One</p><script>x()</script><div>Two &amp; three</div>")
    assert text == "One\nTwo & three"


# Evidence --------------------------------------------------------------------------------


def test_evidence_pack_holds_every_email_and_an_intact_log(client, demo):
    response = client.get("/cases/refusing-corp/evidence.zip")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert "attachment" in response.headers["content-disposition"]
    pack = zipfile.ZipFile(io.BytesIO(response.content))
    names = pack.namelist()
    assert {"README.txt", "manifest.json", "audit-log.json"} <= set(names)
    manifest = json.loads(pack.read("manifest.json"))
    assert {(m["direction"], m["kind"]) for m in manifest} == {("out", "request"), ("in", "reply")}
    for item in manifest:
        assert hashlib.sha256(pack.read(item["file"])).hexdigest() == item["sha256"]
        email.message_from_bytes(pack.read(item["file"]), policy=email.policy.default)
    log = json.loads(pack.read("audit-log.json"))
    assert log["chain_intact"] is True
    assert "Audit log intact: yes" in pack.read("README.txt").decode()


# Security ----------------------------------------------------------------------------------


def _post_routes(app):
    return [
        route.path.replace("{broker_id}", "chatty-data")
        .replace("{result_id}", "1")
        .replace("{company_id}", "custom-x")
        .replace("{item_id}", "tps")
        .replace("{alert_id}", "1")
        .replace("{found_id}", "1")
        .replace("{incident_id}", "1")
        .replace("{action_id}", "bank")
        .replace("{entry_id}", "1")
        .replace("{domain}", "example.org")
        for route in app.routes
        # /show and /quit are for other copies of the app and check the launch token instead.
        if "POST" in getattr(route, "methods", set()) and route.path not in {"/show", "/quit"}
    ]


def test_every_post_route_needs_the_csrf_token(client, demo):
    routes = _post_routes(client.app)
    assert len(routes) >= 9
    before = statuses(demo)
    for url in routes:
        for data in ({}, {"csrf": "wrong"}):
            response = client.post(url, data={**data, "outcome": "removed", "broker": "new-lists"})
            assert response.status_code == 403, url
            assert "out of date" in response.text, url
    assert statuses(demo) == before
    assert client.app.state.dashboard.demo is demo  # /demo/stop didn't run either


def test_error_pages_keep_the_security_headers(client, demo):
    response = client.get("/cases/no-such-company")
    assert "default-src 'self'" in response.headers["content-security-policy"]


def test_an_unexpected_error_shows_scrubbed_details_not_a_traceback(client, demo, monkeypatch):
    def broken(profile):
        raise RuntimeError("database exploded for Alex Example at alex.example@stealth-demo.test")

    monkeypatch.setattr(views, "rows", broken)
    response = client.get("/")
    assert response.status_code == 500
    assert "Something went wrong" in response.text
    assert "Copy details" in response.text
    assert "Traceback" not in response.text
    assert "Alex Example" not in response.text
    assert "alex.example@stealth-demo.test" not in response.text
    assert "RuntimeError: database exploded for [personal] at [email]" in response.text
    assert "test_dashboard.py:" in response.text  # file names, never full paths
    assert "Users" not in response.text.split("Where:")[1]


def test_the_dashboard_has_no_inline_scripts_or_styles(client, demo):
    for url in (*PAGES, "/help"):
        page = client.get(url).text
        assert "<style" not in page and " style=" not in page, url
        assert not re.search(r"<script(?![^>]*\bsrc=)", page), url


def test_quitting_the_app_cleans_up_an_open_demo():
    from stealth_app.server import start_server

    server = start_server()
    state = server.dashboard
    from stealth_app.workspace import DemoWorkspace

    state.demo = DemoWorkspace()
    folder = state.demo.store.home
    server.stop()
    assert state.demo is None
    assert not folder.exists()


# The look: kept by the server, because the window's own storage doesn't outlive a launch ---------


def _restarted(real):
    """A second launch: a new server on another port, and nothing the old page kept."""
    port = PORT + 7
    again = create_app(TOKEN, port, workspace=real)
    fresh = TestClient(again, base_url=f"http://127.0.0.1:{port}", follow_redirects=False)
    assert fresh.get("/auth", params={"t": TOKEN}).status_code == 303
    return fresh


def test_stealth_is_dark_until_the_person_chooses(client):
    assert '<html lang="en-GB" data-theme="dark"' in client.get("/").text


@pytest.mark.parametrize(
    ("choice", "written"),
    [("light", ' data-theme="light"'), ("dark", ' data-theme="dark"'), ("system", "")],
)
def test_the_chosen_look_survives_a_restart(client, real, choice, written):
    assert (
        post(client, "/settings/theme", theme=choice, back="/help").headers["location"] == "/help"
    )
    for page in (client.get("/").text, _restarted(real).get("/").text):
        assert f'<html lang="en-GB"{written}' in page
        assert "localStorage" not in page and "theme.js" not in page


def test_the_page_can_save_the_look_without_reloading(client, real):
    data = {"csrf": csrf(client), "theme": "light"}
    response = client.post("/settings/theme", data=data, headers={"X-Requested-With": "stealth"})
    assert response.status_code == 204
    assert ' data-theme="light"' in _restarted(real).get("/settings").text


def test_an_unknown_look_changes_nothing_and_needs_the_token(client):
    post(client, "/settings/theme", theme="light")
    post(client, "/settings/theme", theme="neon")
    assert ' data-theme="light"' in client.get("/").text
    assert client.post("/settings/theme", data={"theme": "dark"}).status_code in (400, 403)
    assert ' data-theme="light"' in client.get("/").text


def test_the_look_only_goes_back_to_a_page_of_this_app(client):
    response = post(client, "/settings/theme", theme="dark", back="//elsewhere.example")
    assert response.headers["location"] == "/settings"


def test_nothing_keeps_the_look_in_the_window(client):
    script = client.get("/static/app.js").text
    assert "localStorage" not in script
    assert client.get("/static/theme.js").status_code == 404
