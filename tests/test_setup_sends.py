"""Daily checks leave setup alone and give the person today to read the letters."""

from datetime import timedelta

import pytest

pytest.importorskip("fastapi")

from stealth import cycle
from stealth.cases.state import all_cases
from stealth.core import clock
from stealth.core.errors import StealthError
from stealth.profiles.models import MailAccount, Person
from stealth.setup import new_profile
from stealth_app.scheduler import STARTUP_GRACE, Scheduler, is_due
from stealth_app.server import create_app
from tests.helpers import email_broker, form_broker, registry
from tests.test_busy import NOON, Paced
from tests.test_dashboard import wait_for_job
from tests.test_setup import (  # noqa: F401 - fixtures
    BASE,
    PORT,
    TOKEN,
    mail,
    post,
    server_fields,
    through_details,
)

BROKERS = registry(*(email_broker(c) for c in ("acme", "bolt", "crane")), form_broker())


@pytest.fixture
def ws(store):
    return Paced(store, BROKERS)


@pytest.fixture
def client(ws):
    return launch(ws)


def launch(ws):
    from fastapi.testclient import TestClient

    clock.set_time(NOON)
    client = TestClient(
        create_app(TOKEN, PORT, workspace=ws), base_url=BASE, follow_redirects=False
    )
    assert client.get("/auth", params={"t": TOKEN}).status_code == 303
    return client


def looks(ws, *, force=False):
    scheduler = Scheduler(ws, now=clock.now)  # as in the app; the start-up grace is over
    scheduler.started -= STARTUP_GRACE
    return scheduler.tick(force=force)


def went(smtp):
    return sorted(str(d.message["To"]) for d in smtp.delivered)


@pytest.mark.parametrize("page", ["recovery", "companies", "finish"])
def test_nothing_goes_while_setup_is_unfinished(client, ws, store, mail, page):  # noqa: F811
    smtp, imap = mail
    through_details(client)
    assert looks(ws) == []  # no profile until the mailbox is connected
    post(client, "/setup/email", **server_fields(smtp, imap))
    if page != "recovery":
        post(client, "/setup/recovery", kept="yes")
    if page == "finish":
        client.post(
            "/setup/companies",
            data={"csrf": client.app.state.dashboard.csrf, "broker": ["bolt", "crane"]},
        )
        text = client.get("/setup/finish").text
        assert "Today it sends nothing by itself" in text
    (outcome,) = looks(ws)
    assert not outcome.ran and "Setup is not finished" in outcome.result
    with store.open() as profile:
        assert not list(all_cases(profile.conn))
    assert went(smtp) == []


@pytest.fixture
def connected(client, mail):  # noqa: F811
    smtp, imap = mail
    through_details(client)
    assert (
        post(client, "/setup/email", **server_fields(smtp, imap)).headers["location"]
        == "/setup/recovery"
    )
    return smtp


def choose(client):
    response = post(client, "/setup/companies", broker=["acme", "bolt", "crane"])
    assert response.headers["location"] == "/setup/finish"


def test_after_start_nothing_goes_before_the_person_has_said_ok(client, ws, connected):
    post(client, "/setup/recovery", kept="yes")
    choose(client)
    text = " ".join(client.get("/setup/finish").text.split())
    assert "Today it sends nothing by itself, so you can check your details first" in text
    assert "From tomorrow it sends the letters to your main list, a few each day" in text
    assert "Any other letter waits for your OK and goes only when you approve it" in text
    assert "To approve every letter yourself, switch Autopilot off in Settings" in text
    assert "3 letters written today." in text and "None goes today by itself" in text
    # True only with Autopilot off: on Autopilot these letters are never shown for an OK.
    assert "letters you've approved" not in text and "for you to read" not in text
    assert "only the ones you approve" not in text
    assert post(client, "/setup/finish").headers["location"] == "/approve?start=1"
    text = " ".join(client.get("/approve?start=1").text.split())
    assert "No letters are waiting." in text
    assert "Autopilot sends your first 3 letters by itself, from 10 November 2026" in text
    assert "will write your first letters" not in text and "appear here first" not in text
    assert looks(ws)[0].ran
    assert went(connected) == []
    clock.set_time(NOON + timedelta(days=1))
    assert looks(ws)[0].ran
    assert went(connected) == [
        "privacy@acme.example",
        "privacy@bolt.example",
        "privacy@crane.example",
    ]


# True only with Autopilot off, and a new profile has it on.
EVERY_LETTER_WAITS = (
    "letters you approve",
    "once you've approved them",
    "until you've read every letter",
    "you'll see every letter",
    "Once you approve it, from",
    "letters you choose to send",
)


def test_no_page_on_the_way_in_says_every_letter_waits_for_an_ok(client, mail):  # noqa: F811
    smtp, imap = mail
    seen = {"/": client.get("/").text, "/help": client.get("/help").text}
    assert "Welcome to Stealth" in seen["/"]
    assert "Nothing is sent while you set up" in " ".join(seen["/"].split())
    post(client, "/setup/who", **{"for": "me"})
    seen["/setup/details"] = client.get("/setup/details").text
    assert "only go into the letters sent to those companies" in " ".join(
        seen["/setup/details"].split()
    )
    post(client, "/setup/details", name="Sam Sample", emails="sam@example.org")
    post(client, "/setup/email", **server_fields(smtp, imap))
    post(client, "/setup/recovery", kept="yes")
    seen["/setup/companies"] = client.get("/setup/companies").text
    assert "The next page says what will be sent, and when." in seen["/setup/companies"]
    choose(client)
    for path in ("/setup/finish", "/help"):
        seen[path + " (set up)"] = client.get(path).text
    assert "stays on this computer, except the letters sent to companies." in " ".join(
        seen["/help (set up)"].split()
    )  # the sidebar, on every page once set up
    for path, page in seen.items():
        text = " ".join(page.split())
        for claim in EVERY_LETTER_WAITS:
            assert claim not in text, (path, claim)


def test_check_now_waits_for_setup(client, ws, store, connected):
    assert not looks(ws, force=True)[0].ran
    _, page = wait_for_job(client, post(client, "/cycle"))
    assert "Finish setting up" in page.text
    with store.open() as profile:
        assert not list(all_cases(profile.conn))
    assert went(connected) == []
    post(client, "/setup/recovery", kept="yes")
    choose(client)
    post(client, "/setup/finish")
    wait_for_job(client, post(client, "/approve", broker="bolt", action="approve"))
    assert went(connected) == ["privacy@bolt.example"]
    with store.open() as profile:
        assert is_due(profile.settings(), NOON)


def test_a_check_started_from_elsewhere_waits_for_setup_too(ws, store, connected):
    """`stealth cycle --live` from a scheduled task, with the person half-way through setup."""
    with store.open() as profile:
        transport, mailbox = ws.mail(profile)
        with pytest.raises(StealthError, match="Setup is not finished"):
            cycle.run_cycle(profile, BROKERS, transport, mailbox, sleep=lambda _seconds: None)
        assert not list(all_cases(profile.conn))
    assert went(connected) == []


def test_restart_goes_back_to_companies(ws, store, connected):
    client = launch(ws)
    assert not client.app.state.setup_drafts
    assert client.get("/").headers["location"] == "/setup/companies"
    assert client.get("/setup/companies").status_code == 200
    assert client.get("/setup/recovery").headers["location"] == "/setup/companies"
    choose(client)
    assert client.get("/setup/finish").status_code == 200
    assert post(client, "/setup/finish").headers["location"] == "/approve?start=1"
    with store.open() as profile:
        assert not profile.settings().setting_up
        assert list(all_cases(profile.conn))
    assert client.get("/").status_code == 200


def test_autopilot_off_waits_for_approval(client, ws, store, connected):
    with store.open() as profile:
        profile.save_settings(autopilot=False)
    assert not looks(ws)[0].ran
    with store.open() as profile:
        assert not list(all_cases(profile.conn))
    choose(client)
    text = " ".join(client.get("/setup/finish").text.split())
    assert "3 letters for you to read." in text and "sends only the ones you approve" in text
    assert "Nothing goes out until you've read them and said OK." in text
    assert "sends letters you've approved" in text and "From tomorrow" not in text
    assert "by itself" not in text.split("Let Stealth run by itself")[0]


def test_later_start_is_kept(client, store, connected):
    with store.open() as profile:
        profile.save_settings(autopilot_from="2027-01-01")
    choose(client)
    assert post(client, "/setup/finish").status_code == 303
    with store.open() as profile:
        assert profile.settings().autopilot_from == "2027-01-01"


def test_new_profile_is_ready_by_default(ws, store, mail):  # noqa: F811
    clock.set_time(NOON)
    smtp, imap = mail
    fields = server_fields(smtp, imap)
    password = fields.pop("password")
    fields.update(
        provider="smtp", username=fields["address"], smtp_port=smtp.port, imap_port=imap.port
    )
    person = Person(display_name="Sam Sample", names=["Sam Sample"], emails=[fields["address"]])
    new_profile(store, person, MailAccount(**fields), password)
    assert looks(ws)[0].ran
    assert went(smtp)
