"""The setup screens, driven page by page against real local mail servers."""

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from stealth.cases.engine import drafts_waiting
from stealth.devmail.servers import LocalImap, LocalSmtp
from stealth.profiles import keys
from stealth_app.server import create_app
from stealth_app.workspace import RealWorkspace

TOKEN = "s" * 43
PORT = 50125
BASE = f"http://127.0.0.1:{PORT}"
PASSWORD = "app-password-1"  # the local test servers' password


@pytest.fixture
def real(store):
    return RealWorkspace(store)


@pytest.fixture
def client(real):
    app = create_app(TOKEN, PORT, workspace=real)
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    assert client.get("/auth", params={"t": TOKEN}).status_code == 303
    yield client
    if app.state.dashboard.demo is not None:
        app.state.dashboard.demo.close()


@pytest.fixture
def mail():
    with LocalSmtp(password=PASSWORD) as smtp, LocalImap(PASSWORD) as imap:
        yield smtp, imap


def post(client, url, **fields):
    return client.post(url, data={"csrf": client.app.state.dashboard.csrf, **fields})


def server_fields(smtp, imap, password=PASSWORD):
    """The "Something else" choice, pointed at the local servers (plain text is allowed only on
    this computer's own address)."""
    return {
        "address": "sam@example.org",
        "provider": "other",
        "password": password,
        "smtp_host": "127.0.0.1",
        "smtp_port": str(smtp.port),
        "smtp_security": "none",
        "imap_host": "127.0.0.1",
        "imap_port": str(imap.port),
        "imap_security": "none",
    }


def through_details(client, **who):
    assert (
        post(client, "/setup/who", **({"for": "me"} | who)).headers["location"] == "/setup/details"
    )
    response = post(
        client,
        "/setup/details",
        name="Sam Sample",
        other_names="Samantha Sample",
        emails="sam@example.org\nsam.old@example.org",
        addresses="2 Test Street, Leeds, LS1 1AA",
    )
    assert response.headers["location"] == "/setup/email"


def test_the_wizard_makes_a_profile_and_drafts_letters_without_sending_any(client, store, mail):
    smtp, imap = mail
    assert client.get("/setup").status_code == 200
    through_details(client)

    response = post(client, "/setup/email", **server_fields(smtp, imap))
    assert response.headers["location"] == "/setup/recovery"
    assert len(store.list_ids()) == 1

    page = client.get("/setup/recovery").text
    code = page.split('class="recovery-code" value="')[1].split('"')[0]
    assert "Tick the box" in post(client, "/setup/recovery").text  # must say it's kept first
    assert post(client, "/setup/recovery", kept="yes").headers["location"] == "/setup/companies"
    assert client.get("/setup/recovery").headers["location"] == "/setup/companies"  # never again

    page = client.get("/setup/companies").text
    offered = [part.split('"')[0] for part in page.split('name="broker" value="')[1:]]
    assert len(offered) > 5
    keep = offered[1:]
    response = client.post(
        "/setup/companies",
        data={"csrf": client.app.state.dashboard.csrf, "broker": keep},
    )
    assert response.headers["location"] == "/setup/finish"
    assert "Write the letters" in client.get("/setup/finish").text

    assert post(client, "/setup/finish").headers["location"] == "/approve?start=1"
    with store.open() as profile:
        assert profile.person().display_name == "Sam Sample"
        assert profile.settings().skip_brokers == [offered[0]]
        drafted = {case.broker_id for case in drafts_waiting(profile)}
    assert drafted and offered[0] not in drafted
    assert smtp.delivered == []  # nothing goes out until it's approved
    assert "Waiting for your OK" in client.get("/approve").text

    # The code shown really does unlock the profile's key.
    profile_id = store.active_id()
    assert keys.unwrap_key(code, store.root / profile_id / "key.wrapped")


def test_a_wrong_password_saves_nothing_and_says_so_beside_the_field(client, store, mail):
    smtp, imap = mail
    through_details(client)
    response = post(client, "/setup/email", **server_fields(smtp, imap, password="wrong"))
    assert response.status_code == 200
    assert 'id="e-password"' in response.text and "app password" in response.text
    assert store.list_ids() == []


def test_setting_up_for_someone_else_needs_their_agreement(client, store, mail):
    page = post(client, "/setup/who", **{"for": "someone"}).text
    assert "Enter your own name" in page and "Choose how they agreed" in page
    assert "has agreed to it" in page

    smtp, imap = mail
    through_details(
        client,
        **{
            "for": "someone",
            "helper_name": "Alex Helper",
            "consent_method": "They told me in person",
            "agreed": "yes",
        },
    )
    assert "Whose email is it?" in client.get("/setup/email").text
    post(client, "/setup/email", whose="theirs", **server_fields(smtp, imap))
    with store.open() as profile:
        consent = profile.consents()[0]
    assert consent["given_by"] == "Sam Sample"
    assert "recorded by Alex Helper" in consent["method"]


def test_outlook_addresses_are_told_microsoft_sign_in_is_needed(client, store):
    through_details(client)
    response = post(
        client, "/setup/email", address="sam@outlook.com", provider="gmail", password="x"
    )
    assert "Microsoft sign-in" in response.text
    assert store.list_ids() == []


def test_unprotected_connections_are_refused_except_on_this_computer(client):
    through_details(client)
    fields = server_fields(type("S", (), {"port": 25}), type("I", (), {"port": 143}))
    fields |= {"smtp_host": "mail.example.org", "imap_host": "mail.example.org"}
    response = post(client, "/setup/email", **fields)
    # Both servers, each listed in the summary at the top and again beside its field.
    assert response.text.count("Choose a protected connection") == 4


def test_details_are_checked_before_moving_on(client):
    post(client, "/setup/who", **{"for": "me"})
    page = post(client, "/setup/details", name="", emails="not-an-address").text
    assert "Enter a full name" in page
    assert "doesn&#39;t look like an email address" in page


def test_setup_is_closed_during_the_demo(client):
    post(client, "/demo/start")
    response = client.get("/setup")
    assert response.status_code == 400
    assert "Leave the demo first" in response.text


def test_people_can_be_switched_and_deleted_only_after_typing_delete(client, store, mail):
    smtp, imap = mail
    for name in ("First Person", "Second Person"):
        client.get("/setup")
        post(client, "/setup/who", **{"for": "me"})
        post(client, "/setup/details", name=name, emails="p@example.org")
        post(client, "/setup/email", **server_fields(smtp, imap))
    first, second = store.list_ids()
    assert store.active_id() == second  # the newest is shown

    page = client.get("/people").text
    assert "First Person" in page and "Second Person" in page
    assert post(client, "/people/switch", profile=first).status_code == 303
    assert store.active_id() == first

    response = post(client, "/people/delete", profile=second, confirm="yes")
    assert "Nothing was deleted" in response.text
    assert post(client, "/people/delete", profile=second, confirm="DELETE").status_code == 303
    assert store.list_ids() == [first]


def test_welcome_and_settings_lead_to_setup(client):
    assert 'href="/setup"' in client.get("/").text
    assert 'href="/setup"' in client.get("/settings").text


def test_daily_checks_can_be_turned_off_and_moved(client, store, mail):
    smtp, imap = mail
    client.get("/setup")
    post(client, "/setup/who", **{"for": "me"})
    post(client, "/setup/details", name="Sam Sample", emails="sam@example.org")
    post(client, "/setup/email", **server_fields(smtp, imap))
    page = client.get("/settings").text
    assert "Running by itself" in page and "hasn't checked by itself yet" in page
    assert 'id="f-autostart"' in page and "Only the installed app" in page  # run from source

    assert post(client, "/settings/automation", hour="7").status_code == 303
    with store.open() as profile:
        assert profile.settings().auto_run is False  # the switch wasn't sent: it's off
        assert profile.settings().auto_run_hour == 7
    assert "Daily checks are off" in client.get("/").text

    post(client, "/settings/automation", auto_run="yes", hour="9")
    assert "checks by itself every day at 09:00" in client.get("/").text
    assert "Choose a time" in post(client, "/settings/automation", hour="25").text


def test_the_demo_doesnt_run_by_itself(client):
    post(client, "/demo/start")
    response = post(client, "/settings/automation", auto_run="yes", hour="9")
    assert response.status_code == 400 and "doesn&#39;t run by itself" in response.text


def test_setup_asks_where_they_live_and_uses_that_law(client, store, mail):
    smtp, imap = mail
    post(client, "/setup/who", **{"for": "me"})
    page = client.get("/setup/details").text
    assert '<option value="GB" selected>United Kingdom</option>' in page
    assert 'value="CH"' in page and 'value="US-CA"' in page

    bad = post(client, "/setup/details", name="Sam", emails="sam@example.org", country="ZZ")
    assert "Choose where they live from the list." in bad.text

    response = post(client, "/setup/details", name="Sam", emails="sam@example.org", country="CH")
    assert response.headers["location"] == "/setup/email"
    post(client, "/setup/email", **server_fields(smtp, imap))
    post(client, "/setup/recovery", kept="yes")
    with store.open() as profile:
        assert profile.person().country == "CH"

    companies = client.get("/setup/companies").text
    # Nothing on the list is clearly under Swiss law: say so and point at the wider list.
    assert "None of the companies on Stealth's list are clearly covered" in companies
    assert "people in Switzerland" in companies

    settings = client.get("/settings").text
    assert "Switzerland" in settings and "asked for, not set by law" in settings
    assert "haven't been used for real yet" in settings
    assert "Ready for the FDPIC" in settings and "ICO" not in settings


# Signing in with Google ------------------------------------------------------------------------


@pytest.fixture
def google(monkeypatch):
    """Google sign-in offered; the browser isn't opened, and Google's answer is faked."""
    from stealth.mail import gmail_api, google_oauth

    monkeypatch.setattr(google_oauth, "client", lambda: google_oauth.Client("id", "secret"))
    opened = []
    monkeypatch.setattr(google_oauth, "open_browser", opened.append)
    finished = []

    def finish(sign_in, callback, http=None):
        finished.append(callback)
        if callback.code is None:
            raise google_oauth.explain(callback)
        return "sam@example.org", "refresh-token"

    monkeypatch.setattr(gmail_api, "finish_sign_in", finish)
    return opened, finished


def _google_answers(client, **params):
    """Play the browser: come back from Google to the wizard's local listener."""
    import urllib.parse
    import urllib.request

    sign_in = client.app.state.setup_drafts["current"].google
    query = {"state": sign_in._listener.expected_state, **params}
    url = f"{sign_in.redirect_uri}/?{urllib.parse.urlencode(query)}"
    with urllib.request.urlopen(url, timeout=5) as page:
        page.read()


def test_the_email_step_offers_google_only_when_it_is_set_up(client, google, monkeypatch):
    through_details(client)
    assert 'name="password"' not in client.get("/setup/email").text
    page = post(client, "/setup/email/address", address="sam@gmail.com").text
    assert "Sign in with Google" in page and 'name="password"' not in page
    assert (
        "2-Step Verification"
        in post(client, "/setup/email/address", address="sam@gmail.com", mode="password").text
    )
    from stealth.mail import google_oauth

    monkeypatch.setattr(google_oauth, "client", lambda: None)
    page = post(client, "/setup/email/address", address="sam@gmail.com").text
    assert "Sign in with Google" not in page and "2-Step Verification" in page


def test_signing_in_with_google_makes_the_profile_without_an_app_password(client, store, google):
    opened, finished = google
    through_details(client)
    assert post(client, "/setup/email/google").headers["location"] == "/setup/email/google"
    assert opened and opened[0].startswith("https://accounts.google.com/")
    assert "Waiting for Google" in client.get("/setup/email/google").text  # not back yet

    _google_answers(client, code="the-code")
    assert client.get("/setup/email/google").headers["location"] == "/setup/recovery"
    assert finished[0].code == "the-code"
    with store.open() as profile:
        account = profile.mail_account()
        assert account.provider == "gmail-oauth"
        assert account.address == "sam@example.org"
        assert account.is_own_mailbox
        assert profile.secrets.get(profile.mail_secret_name) == "refresh-token"


def test_a_cancelled_google_sign_in_goes_back_to_the_email_step(client, store, google):
    through_details(client)
    post(client, "/setup/email/google")
    _google_answers(client, error="access_denied")
    page = client.get("/setup/email/google").text
    assert "Google sign-in was cancelled." in page
    assert store.list_ids() == []


def test_cancel_closes_the_waiting_sign_in(client, google):
    through_details(client)
    post(client, "/setup/email/google")
    assert post(client, "/setup/email/google/cancel").headers["location"] == "/setup/email"
    assert client.get("/setup/email/google").headers["location"] == "/setup/email"


def test_settings_can_switch_an_app_password_profile_to_google(client, store, mail, google):
    smtp, imap = mail
    through_details(client)
    post(client, "/setup/email", **server_fields(smtp, imap))
    assert "Change or reconnect" in client.get("/settings").text

    assert post(client, "/settings/google").headers["location"] == "/settings/google"
    assert "Waiting for Google" in client.get("/settings/google").text
    sign_in = client.app.state.google_reconnecting["current"]
    import urllib.parse
    import urllib.request

    query = urllib.parse.urlencode({"code": "c", "state": sign_in._listener.expected_state})
    with urllib.request.urlopen(f"{sign_in.redirect_uri}/?{query}", timeout=5) as page:
        page.read()
    assert (
        client.get("/settings/google").headers["location"] == "/settings/mailbox?action=reconnected"
    )
    with store.open() as profile:
        assert profile.mail_account().provider == "gmail-oauth"
        assert profile.secrets.get(profile.mail_secret_name) == "refresh-token"
    page = client.get("/settings").text
    assert "Signing in with Google" in page
    assert "Change or reconnect" in page


# Restoring from a backup ---------------------------------------------------------------------


def test_restoring_a_backup_from_setup_puts_the_profile_back(
    client, store, google, tmp_path, monkeypatch
):
    from stealth import backup
    from stealth.core.secrets import MemoryStore
    from stealth.profiles.models import Person, google_account
    from stealth.profiles.store import ProfileStore
    from stealth_app import setup_wizard
    from tests.test_backup import FakeDrive

    # The old computer, which made a backup before it was lost.
    old = ProfileStore(MemoryStore(), home=tmp_path / "old-computer")
    old_id, code = old.create()
    drive = FakeDrive()
    with old.open(old_id) as profile:
        profile.save_person(Person(display_name="Sam Sample", names=["Sam Sample"]))
        profile.save_mail_account(google_account("sam@example.org", is_own_mailbox=True), "old")
        backup.back_up(profile, drive)
    monkeypatch.setattr(setup_wizard, "Drive", lambda _session: drive)

    assert "Restore from a backup" in client.get("/setup").text
    post(client, "/setup/restore/google")
    _google_answers(client, code="the-code")
    assert client.get("/setup/restore/google").headers["location"] == "/setup/restore"
    page = client.get("/setup/restore").text
    assert f"Profile {old_id}" in page

    [file_id] = drive.stored
    wrong = post(client, "/setup/restore", backup=file_id, code="AAAAA-AAAAA-AAAAA-AAAAA-AAAAA")
    assert "match this profile" in wrong.text
    assert store.list_ids() == []

    done = post(client, "/setup/restore", backup=file_id, code=code)
    assert done.headers["location"] == "/"
    with store.open() as profile:
        assert profile.id == old_id
        assert profile.person().display_name == "Sam Sample"
        assert profile.secrets.get(profile.mail_secret_name) == "refresh-token"  # the new sign-in


@pytest.mark.parametrize(
    "domain", ["icloud.com", "mac.com", "me.com", "yahoo.co.uk", "example.test", "live.fr"]
)
def test_mailbox_options(client, domain):
    through_details(client)
    page = post(client, "/setup/email/address", address="sam@" + domain).text
    assert ('name="password"' in page) == (domain != "live.fr")
    assert ("Use a different address" in page) == (domain == "live.fr")
    assert "2-Step Verification" not in page
    assert ("App-Specific Passwords" in page) == (domain in {"icloud.com", "mac.com", "me.com"})
    assert ("Generate app password" in page) == (domain == "yahoo.co.uk")
    assert ('name="smtp_host"' in page) == (domain == "example.test")


def test_wrong_provider(client, store):
    through_details(client)
    for address in ["sam@me.com", "sam@hotmail.fr"]:
        page = post(
            client, "/setup/email", address=address, provider="gmail", password="private-value"
        ).text
        assert "private-value" not in page
    assert not store.list_ids()


def test_mailbox_in_demo(client):
    post(client, "/demo/start")
    assert client.get("/settings/mailbox").status_code == 400
    assert post(client, "/settings/mailbox").status_code == 400


def test_mailbox_changes(client, store, mail):
    through_details(client)
    fields = server_fields(*mail)
    post(client, "/setup/email", **fields)
    post(client, "/setup/recovery", kept="yes")
    post(client, "/setup/companies")
    post(client, "/setup/finish")
    url = "/settings/mailbox"
    assert "Reconnect this mailbox" in client.get(url).text
    assert "Server settings" in client.get(url + "?action=reconnect").text

    def snapshot():
        with store.open() as profile:
            return (
                profile.settings(),
                list(map(tuple, profile.conn.execute("SELECT * FROM cases"))),
                list(map(tuple, profile.conn.execute("SELECT * FROM message"))),
                profile.person(),
                profile.mail_account(),
                profile.secrets.get(profile.mail_secret_name),
            )

    before = snapshot()
    assert before[1]
    assert post(client, url, **fields).status_code == 303
    assert snapshot() == before
    fields["address"] = "new@example.test"
    note = "Your history stays as it is."
    assert note in post(client, url + "/address", address=fields["address"]).text
    failed = post(client, url, **(fields | {"password": "private-value"}))
    assert "private-value" not in failed.text and note in failed.text
    assert snapshot() == before
    response = post(client, url, **fields)
    assert note in client.get(response.headers["location"]).text
    after = snapshot()
    assert after[:3] == before[:3]
    assert after[3].emails == [*before[3].emails, fields["address"]]
    assert after[4].address == fields["address"]


def finished(client, mail, **extra):
    fields = server_fields(*mail)
    post(client, "/setup/email", **fields, **extra)
    post(client, "/setup/recovery", kept="yes")
    post(client, "/setup/companies")
    post(client, "/setup/finish")
    return fields


def test_a_helpers_new_mailbox_never_joins_the_persons_details(client, store, mail):
    through_details(
        client,
        **{
            "for": "someone",
            "helper_name": "Alex Helper",
            "consent_method": "They told me in person",
            "agreed": "yes",
        },
    )
    fields = finished(client, mail, whose="mine")
    with store.open() as profile:
        assert not profile.mail_account().is_own_mailbox
        before = profile.person().emails
    fields["address"] = "helper.new@example.test"
    assert post(client, "/settings/mailbox", **fields).status_code == 303
    with store.open() as profile:
        assert profile.mail_account().address == "helper.new@example.test"
        assert profile.person().emails == before


def test_a_refused_password_store_puts_the_old_mailbox_back(client, store, mail, monkeypatch):
    through_details(client)
    fields = finished(client, mail)
    with store.open() as profile:
        before = (profile.mail_account(), profile.secrets.get(profile.mail_secret_name))
        secrets = type(profile.secrets)

    def refuse(self, name, value):
        raise OSError("the password store is locked")

    monkeypatch.setattr(secrets, "set", refuse)
    fields["address"] = "new@example.test"
    assert post(client, "/settings/mailbox", **fields).status_code >= 400
    monkeypatch.undo()
    with store.open() as profile:
        assert (profile.mail_account(), profile.secrets.get(profile.mail_secret_name)) == before


def test_setup_keeps_one_spelling_of_an_address(client):
    post(client, "/setup/who", **{"for": "me"})
    done = client.post(
        "/setup/details",
        data={
            "csrf": client.app.state.dashboard.csrf,
            "name": "Sam Sample",
            "country": "GB",
            "email": ["Sam@Example.test", "sam@example.test", "other@example.test"],
        },
    )
    assert done.status_code == 303
    person = client.app.state.setup_drafts["current"].person
    assert person.emails == ["Sam@Example.test", "other@example.test"]


def test_extra_sender(client, store, mail, monkeypatch):
    from stealth import senders
    from stealth.core.errors import StealthError
    from stealth_app import details

    through_details(client)
    finished(client, mail)
    address = "sample@icloud.com"
    post(client, "/details/add", kind="email", value=address)
    url = "/details/sender"
    assert client.post(url, data={"address": address}).status_code == 403
    page = post(client, url, address=address)
    assert address not in str(page.url)
    assert "App-Specific Passwords" in page.text

    def check(account, secret):
        with store.open() as profile:
            assert not senders.connected(profile)
        if secret != PASSWORD:
            raise StealthError(secret)

    monkeypatch.setattr(details, "check_connection", check)
    fields = {"address": address, "provider": "icloud"}
    result = post(client, url, **fields, password="synthetic-wrong")
    assert "synthetic-wrong" not in result.text and "couldn" in result.text
    result = post(client, url, **fields, password=PASSWORD)
    assert result.headers["location"] == "/details"
    assert "Connected: Stealth can send from this address" in client.get("/details").text
    post(client, url, address=address, action="disconnect")
    with store.open() as profile:
        assert not senders.connected(profile)
        assert profile.secrets.get(senders.secret_name(profile, address)) is None
