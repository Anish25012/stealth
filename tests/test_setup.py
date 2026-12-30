"""The setup screens, driven page by page against real local mail servers."""

import html

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from stealth.cases.engine import drafts_waiting
from stealth.devmail.servers import LocalImap, LocalSmtp
from stealth.profiles import keys
from stealth.profiles.models import Person
from stealth_app import tasks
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
    post(client, "/people/delete", profile=second, confirm="DELETE")  # pressed twice
    assert store.list_ids() == [first]


def test_the_sidebar_never_shows_one_persons_numbers_beside_anothers(
    client, store, mail, monkeypatch
):
    """People is about nobody in particular, so it shows the numbers of the person on show."""
    smtp, imap = mail
    for name in ("First Person", "Second Person"):
        client.get("/setup")
        post(client, "/setup/who", **{"for": "me"})
        post(client, "/setup/details", name=name, emails="p@example.org")
        post(client, "/setup/email", **server_fields(smtp, imap))
    first, second = store.list_ids()
    numbers = {second: 41}
    monkeypatch.setattr(tasks, "for_profile", lambda profile, **_: [profile.id])
    monkeypatch.setattr(tasks, "count", lambda found: numbers.get(found[0], 0))
    assert client.get("/").status_code == 200
    assert 'aria-label="41 waiting"' in client.get("/people").text  # theirs, while on show
    store.set_active(first)
    assert "41 waiting" not in client.get("/people").text
    store.set_active(second)
    assert post(client, "/people/delete", profile=second, confirm="DELETE").status_code == 303
    assert "41 waiting" not in client.get("/people").text


def test_a_forms_own_address_leads_to_the_first_page_not_to_a_line_of_code(client):
    """Going back to "That didn't work" asks for the address the form was sent to."""
    response = client.get("/people/delete")
    assert response.status_code == 303 and response.headers["location"] == "/"
    assert client.put("/people/delete").status_code == 405


def test_people_still_opens_when_a_profile_will_not(client, store, monkeypatch):
    """A delete that stopped half-way, or a lost key, used to take the whole page down, and
    with it the only Delete button."""
    whole, _ = store.create()
    with store.open(whole) as profile:
        profile.save_person(
            Person(display_name="Whole Person", names=["Whole Person"], emails=["w@example.org"])
        )
    lost, _ = store.create()
    store.secrets.delete(keys.key_name(lost))  # its key has gone from the password store
    half, _ = store.create()
    real = store.secrets.delete

    def power_cut(name: str) -> None:
        raise RuntimeError("the computer went off")

    monkeypatch.setattr(store.secrets, "delete", power_cut)
    with pytest.raises(RuntimeError):
        store.delete(half)  # set aside, then stopped: still listed, its folder gone
    monkeypatch.setattr(store.secrets, "delete", real)
    store.set_active(whole)

    response = client.get("/people")
    assert response.status_code == 200
    page = response.text
    assert "Whole Person" in page
    assert "Stealth stopped while it was deleting this person" in page
    assert "password store" in page  # why the other one won't open
    for broken in (lost, half):
        assert f'data-open="delete-{broken}"' in page  # each can be deleted...
        assert page.count(f'name="profile" value="{broken}"') == 1  # ...but not switched to

    for broken in (lost, half):
        assert post(client, "/people/delete", profile=broken, confirm="DELETE").status_code == 303
    assert store.list_ids() == [whole]
    assert [p.name for p in store.root.iterdir()] == [whole]


def _stopped_half_way(store, profile_id, monkeypatch):
    """A delete of this profile that set its folder aside and then stopped."""

    def power_cut(name: str) -> None:
        raise RuntimeError("the computer went off")

    with monkeypatch.context() as patch:
        patch.setattr(store.secrets, "delete", power_cut)
        with pytest.raises(RuntimeError):
            store.delete(profile_id)
    assert store.half_deleted(profile_id)


def test_the_way_to_people_is_offered_when_the_person_showing_will_not_open(
    client, store, monkeypatch
):
    """Somebody with one profile, whose delete stopped half-way: every page failed, the only
    link to People is on Settings (which failed too), and the window has no address bar."""
    only, _ = store.create()
    _stopped_half_way(store, only, monkeypatch)
    for path in ("/", "/settings", "/activity"):
        page = client.get(path)
        assert page.status_code == 400
        assert 'href="/people"' in page.text
        assert "Stealth stopped while it was deleting this person" in page.text
        assert "No profile with id" not in page.text
    assert client.get("/people").status_code == 200
    assert post(client, "/people/delete", profile=only, confirm="DELETE").status_code == 303
    assert store.list_ids() == []
    assert client.get("/", follow_redirects=False).status_code in (200, 303)


def test_the_way_to_people_is_offered_when_the_key_is_lost(client, store):
    only, _ = store.create()
    store.secrets.delete(keys.key_name(only))
    page = client.get("/")
    assert page.status_code == 400
    assert 'href="/people"' in page.text


def test_people_says_what_is_lost_by_deleting_someone_whose_key_is_missing(client, store):
    """Their information is still on the computer and the recovery code opens it. Delete is the
    only button beside them, so the page must not read as if deleting were the way out, and two
    of them must not look the same."""
    first, _ = store.create()
    second, _ = store.create()
    for lost in (first, second):
        store.secrets.delete(keys.key_name(lost))
    page = html.unescape(client.get("/people").text)
    for lost in (first, second):
        assert f"Profile {lost}" in page
    assert page.count("still on this computer") >= 2
    assert "Restore it with the recovery code" not in page  # this window has nowhere to do it
    assert "stealth recover" not in page  # ...and the installed app has no command line
    assert page.count("this window can't do that yet") == 2
    assert page.count("don't delete them if you want to keep it") == 2
    assert page.count("the recovery code can't bring it back") == 2  # in each one's Delete sheet


def test_people_never_promises_that_the_recovery_code_will_work(client, store):
    """A database damaged at its start, or held by another program, reads as "couldn't unlock"
    too, and the code does nothing for either. The row may say the code can help if the key
    was lost; it must not say that it will."""
    whole, _ = store.create()
    damaged, _ = store.create()
    store.set_active(whole)
    database = store.root / damaged / "stealth.db"
    database.write_bytes(b"x" * 4096 + database.read_bytes()[4096:])
    page = html.unescape(client.get("/people").text)
    assert f"Profile {damaged}" in page
    assert "If its key was lost, the recovery code from setup can unlock it" in page
    assert "Close anything else that's using Stealth" in page
    assert "unlocks it" not in page


def test_people_only_says_information_is_still_here_when_it_is(client, store, monkeypatch):
    whole, _ = store.create()
    with store.open(whole) as profile:
        profile.save_person(
            Person(display_name="Whole Person", names=["Whole Person"], emails=["w@example.org"])
        )
    store.set_active(whole)
    no_folder, _ = store.create()
    import shutil

    shutil.rmtree(store.root / no_folder)
    never_set_up, _ = store.create()  # setup stopped before any details were saved
    half, _ = store.create()
    _stopped_half_way(store, half, monkeypatch)
    page = " ".join(html.unescape(client.get("/people").text).split())  # as read, not as wrapped
    assert "still on this computer" not in page
    assert "bring it back" not in page and "bring them back" not in page  # no Delete warning
    assert "This profile has no personal details yet" in page
    assert f"Profile {no_folder}. This person's files are missing from this computer." in page
    assert "Stealth stopped while it was deleting this person" in page
    for broken in (no_folder, never_set_up, half):
        assert f'data-open="delete-{broken}"' in page


@pytest.mark.parametrize("database", ["missing", "empty"])
def test_people_warns_before_deleting_letters_that_outlived_the_database(client, store, database):
    """Letters and replies are kept as files of their own beside the database, readable without
    any key. With the database gone a new blank one is made, and the row used to say that this
    person had never been set up, with Delete beside it and no word of what it would destroy."""
    lost, _ = store.create()
    with store.open(lost) as profile:
        profile.save_person(Person(display_name="A Person", names=["A Person"], emails=[]))
    folder = store.root / lost
    (folder / "evidence" / "acme").mkdir(parents=True)
    (folder / "evidence" / "acme" / "reply.eml").write_bytes(b"Subject: made up\r\n\r\nHello.\r\n")
    for name in ("stealth.db-wal", "stealth.db-shm"):
        (folder / name).unlink(missing_ok=True)
    if database == "missing":
        (folder / "stealth.db").unlink()
    else:
        (folder / "stealth.db").write_bytes(b"")
    page = " ".join(html.unescape(client.get("/people").text).split())
    assert "no personal details yet" not in page
    assert page.count("letters and replies are still on this computer") == 2  # row and sheet
    assert "nothing can bring them back" in page
    assert "recovery code" not in page  # it has nothing to do with these
    assert f"If their stealth.db file was moved, put it back in {folder}." in page
    assert "information is still on this computer" not in page  # an empty file holds none


@pytest.mark.parametrize("database", ["missing", "empty"])
def test_people_says_to_put_a_missing_database_back_and_what_deleting_would_cost(
    client, store, database
):
    """The database file is away and there are no letters to speak of. It isn't opened (a new,
    empty one used to be made in its place), and the row says what to do. Delete is the only
    button beside it, and deleting takes the key the file would need if it came back."""
    away, _ = store.create()
    with store.open(away) as profile:
        profile.save_person(Person(display_name="A Person", names=["A Person"], emails=[]))
    folder = store.root / away
    for name in ("stealth.db-wal", "stealth.db-shm"):
        (folder / name).unlink(missing_ok=True)
    (folder / "stealth.db").unlink()
    if database == "empty":
        (folder / "stealth.db").write_bytes(b"")
    page = " ".join(html.unescape(client.get("/people").text).split())
    assert "no personal details yet" not in page
    assert "This person's information isn't in its folder, so Stealth can't open it." in page
    assert f"put it back in {folder}" in page
    assert "Don't delete them unless the file is lost for good" in page
    assert "it can never be opened again once they are deleted" in page  # the Delete sheet
    assert "is still on this computer" not in page
    assert "recovery code" not in page
    assert not (folder / "stealth.db").exists() or (folder / "stealth.db").stat().st_size == 0
    assert f'data-open="delete-{away}"' in page  # and it can still be deleted


def _lose_the_database_but_keep_a_letter(store):
    lost, _ = store.create()
    with store.open(lost) as profile:
        profile.save_person(Person(display_name="A Person", names=["A Person"], emails=[]))
    folder = store.root / lost
    (folder / "evidence" / "acme").mkdir(parents=True)
    (folder / "evidence" / "acme" / "reply.eml").write_bytes(b"Subject: made up\r\n\r\nHello.\r\n")
    for name in ("stealth.db", "stealth.db-wal", "stealth.db-shm"):
        (folder / name).unlink(missing_ok=True)
    return lost


def test_letters_that_cannot_be_looked_at_are_taken_to_be_there(client, store, monkeypatch):
    """When Windows won't let Stealth look inside the folder of letters, nobody can say it is
    empty. Looking the easy way reports an unreadable folder as an empty one."""
    import os

    lost = _lose_the_database_but_keep_a_letter(store)
    really_scan = os.scandir

    def refused(path="."):
        if "evidence" in str(path):
            raise PermissionError(13, "Access is denied", str(path))
        return really_scan(path)

    monkeypatch.setattr(os, "scandir", refused)
    page = " ".join(html.unescape(client.get("/people").text).split())
    assert f"Profile {lost}" in page
    assert "no personal details yet" not in page
    assert page.count("letters and replies are still on this computer") == 2
    assert "nothing can bring them back" in page


def test_people_says_both_that_the_key_is_lost_and_that_letters_are_left(client, store):
    lost = _lose_the_database_but_keep_a_letter(store)
    store.secrets.delete(keys.key_name(lost))
    page = " ".join(html.unescape(client.get("/people").text).split())
    assert "This profile's key isn't in your computer's password store." in page
    assert "letters and replies are still on this computer. Don't delete them if you want" in page
    # There is no database left for the recovery code to unlock, here or on the error page.
    assert "recovery code" not in page
    assert "recovery code" not in html.unescape(client.get("/").text)


def test_an_empty_folder_of_letters_is_not_letters(client, store):
    never_set_up, _ = store.create()
    (store.root / never_set_up / "evidence" / "acme").mkdir(parents=True)
    page = " ".join(html.unescape(client.get("/people").text).split())
    assert "This profile has no personal details yet" in page
    assert "letters and replies" not in page


def test_people_says_not_to_delete_whatever_stops_a_profile_opening(client, store, monkeypatch):
    """Delete is the only button beside a profile that won't open. Whenever its information is
    still there, the row says so and says not to delete it, not only when a key is lost."""
    import sqlcipher3

    from stealth.profiles import store as profiles

    whole, _ = store.create()
    with store.open(whole) as profile:
        profile.save_person(Person(display_name="Whole Person", names=["Whole Person"], emails=[]))
    broken, _ = store.create()
    with store.open(broken) as profile:
        profile.save_person(Person(display_name="B Person", names=["B Person"], emails=[]))
    store.set_active(whole)
    really_open = profiles.open_db

    def fail(path, key):
        if broken in str(path):
            raise sqlcipher3.DatabaseError("database disk image is malformed")
        return really_open(path, key)

    monkeypatch.setattr(profiles, "open_db", fail)
    page = " ".join(html.unescape(client.get("/people").text).split())
    assert (
        f"Profile {broken}. Stealth can't open this person's information. Their information is "
        "still on this computer. Don't delete them if you want to keep it."
    ) in page


@pytest.mark.parametrize(
    "error", ["database is locked", "database or disk is full", "disk I/O error"]
)
def test_a_database_that_is_busy_or_out_of_room_is_not_called_damaged(
    client, store, monkeypatch, error
):
    """These are the database saying "not now", and they keep happening while the cause lasts
    (a full disk, another program). Told "it may be damaged", someone might give up on a
    profile that is whole."""
    import sqlcipher3

    from stealth_app import dashboard

    only, _ = store.create()
    with store.open(only) as profile:
        profile.save_person(Person(display_name="A Person", names=["A Person"], emails=[]))

    def busy(*args, **kwargs):
        raise sqlcipher3.OperationalError(error)

    monkeypatch.setattr(dashboard.tasks, "for_profile", busy)
    page = html.unescape(client.get("/").text)
    assert "damaged" not in page
    assert "Your data is safe" not in page  # Stealth doesn't know that either
    assert "Nothing was sent" not in page  # nor that
    if error == "database is locked":  # something else is writing: "one moment", not an error
        assert "Try again" in page and "went wrong" not in page and "circle-alert" not in page
        return
    assert "couldn't read or save this person's information just now" in page
    assert "free space" in page and "Close anything else that's using Stealth" in page


def test_people_does_not_offer_the_recovery_code_when_its_file_has_gone(client, store):
    """With the key lost AND the recovery file missing, the code can unlock nothing."""
    lost, _ = store.create()
    with store.open(lost) as profile:
        profile.save_person(Person(display_name="A Person", names=["A Person"], emails=[]))
    store.secrets.delete(keys.key_name(lost))
    (store.root / lost / "key.wrapped").unlink()
    for path in ("/people", "/"):
        page = " ".join(html.unescape(client.get(path).text).split())
        assert "the recovery code from setup can unlock it" not in page, path
        assert "Restore it with the recovery code" not in page, path
        assert "Close anything else that's using Stealth" in page, path
    page = " ".join(html.unescape(client.get("/people").text).split())
    assert "still on this computer" in page
    assert "don't delete them if you want to keep it" in page


def test_the_recovery_code_is_not_offered_for_an_empty_database(client, store):
    """With the key lost and the database emptied, there is nothing for the code to unlock:
    People and the error page say the same."""
    lost, _ = store.create()
    with store.open(lost) as profile:
        profile.save_person(Person(display_name="A Person", names=["A Person"], emails=[]))
    store.secrets.delete(keys.key_name(lost))
    for name in ("stealth.db-wal", "stealth.db-shm"):
        (store.root / lost / name).unlink(missing_ok=True)
    (store.root / lost / "stealth.db").write_bytes(b"")
    for path in ("/people", "/"):
        page = " ".join(html.unescape(client.get(path).text).split())
        assert "the recovery code from setup can unlock it" not in page, path
        assert "Close anything else that's using Stealth" in page, path


def test_people_opens_when_the_password_store_fails_in_a_way_of_its_own(client, store, monkeypatch):
    """Windows' password store raises its own kind of error, which is none of the kinds Stealth
    knows. It used to take the whole page down, and with it the way to anyone else."""

    class CredentialError(Exception):
        pass

    whole, _ = store.create()
    with store.open(whole) as profile:
        profile.save_person(Person(display_name="Whole Person", names=["Whole Person"], emails=[]))
    broken, _ = store.create()
    store.set_active(whole)
    really_get = store.secrets.get

    def get(name):
        if broken in name:
            raise CredentialError(1312, "CredRead", "A specified logon session does not exist.")
        return really_get(name)

    monkeypatch.setattr(store.secrets, "get", get)
    page = client.get("/people")
    assert page.status_code == 200
    assert "Whole Person" in page.text
    assert f'data-open="delete-{broken}"' in page.text
    assert f"Profile {broken}. Stealth can't open this person's information." in html.unescape(
        page.text
    )


def test_a_profile_that_will_not_unlock_is_not_opened_a_second_time_for_the_error_page(
    client, store, monkeypatch
):
    """A database held by another program makes each try wait five seconds, and the error page's
    own look at the profile ran where it holds up every other page."""
    only, _ = store.create()
    store.secrets.delete(keys.key_name(only))
    tries = []
    really_open = store.open

    def counting(*args, **kwargs):
        tries.append(args)
        return really_open(*args, **kwargs)

    monkeypatch.setattr(store, "open", counting)
    page = client.get("/")
    assert page.status_code == 400 and 'href="/people"' in page.text
    assert len(tries) == 1


def test_a_damaged_database_is_never_called_safe(client, store, monkeypatch):
    import sqlcipher3

    from stealth_app import dashboard

    only, _ = store.create()
    with store.open(only) as profile:
        profile.save_person(Person(display_name="A Person", names=["A Person"], emails=[]))

    def damaged(*args, **kwargs):
        raise sqlcipher3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(dashboard.tasks, "for_profile", damaged)
    quiet = TestClient(client.app, base_url=BASE, raise_server_exceptions=False)
    quiet.cookies = client.cookies
    page = quiet.get("/")
    assert page.status_code == 500
    assert "Your data is safe" not in page.text
    assert "may be damaged" in page.text
    assert "Nothing was sent" not in page.text  # more than the page can know
    assert 'href="/people"' in page.text


def test_a_job_that_cannot_unlock_the_profile_points_at_nothing_the_window_cannot_do(client, store):
    from stealth.core.errors import DatabaseKeyError

    only, _ = store.create()
    with store.open(only) as profile:
        profile.save_person(Person(display_name="A Person", names=["A Person"], emails=[]))
    state = client.app.state.dashboard

    def work(job):
        raise DatabaseKeyError(
            "This profile's key isn't in your computer's password store.",
            hint="Restore it with the recovery code you saved during setup.",
        )

    job = state.jobs.start(state.workspace, "Checking", work)
    state.jobs.wait(job.id)
    page = html.unescape(client.get(f"/jobs/{job.id}").text)
    assert "This profile's key isn't in your computer's password store." in page
    assert "Restore it with the recovery code" not in page
    assert "this window can't do that yet" in page


def test_the_way_to_people_is_offered_whatever_stops_the_person_showing_from_opening(client, store):
    """Opening the database isn't all a page needs. A profile whose setup stopped before any
    details were saved, or with one damaged table, opens and then fails on every page."""
    store.create()  # no details saved
    for path in ("/", "/settings", "/help"):
        page = client.get(path)
        assert page.status_code == 400
        assert 'href="/people"' in page.text


def test_an_unexpected_error_offers_the_way_to_people(client, store, monkeypatch):
    """Stealth can't tell why it failed, and it may be the profile on show: every page would
    fail the same way, so the one page that doesn't need it is offered."""
    from stealth_app import dashboard

    only, _ = store.create()
    with store.open(only) as profile:
        profile.save_person(Person(display_name="A Person", names=["A Person"], emails=[]))

    def damaged(*args, **kwargs):
        raise RuntimeError("a table is damaged")

    monkeypatch.setattr(dashboard.tasks, "for_profile", damaged)
    page = client.get("/")
    assert page.status_code == 500
    assert 'href="/people"' in page.text


def test_an_ordinary_mistake_keeps_the_plain_way_back(client, store):
    """With the person on show opening fine, an error page is about something else: it offers
    the dashboard, and People isn't pushed at anyone."""
    only, _ = store.create()
    with store.open(only) as profile:
        profile.save_person(Person(display_name="A Person", names=["A Person"], emails=[]))
    page = post(client, "/people/delete", profile=only, confirm="nope")
    assert page.status_code == 400
    assert "Back to the dashboard" in page.text
    assert 'href="/people"' not in page.text


def test_the_error_page_never_points_at_something_the_window_cannot_do(client, store):
    only, _ = store.create()
    store.secrets.delete(keys.key_name(only))
    page = html.unescape(client.get("/").text)
    assert "Restore it with the recovery code" not in page
    assert "this window can't do that yet" in page
    assert 'href="/people"' in page


@pytest.mark.parametrize("failure", ["pending key", "password store", "database", "disk"])
def test_people_opens_however_a_profile_fails_to(client, store, monkeypatch, failure):
    whole, _ = store.create()
    broken, _ = store.create()
    store.set_active(whole)
    if failure == "pending key":
        store.secrets.delete(keys.key_name(broken))
        store.secrets.set(keys.pending_key_name(broken), "not a key")
    else:
        import sqlcipher3

        from stealth.profiles import store as profiles

        error = {
            "password store": UnicodeDecodeError("utf-16", b"\xff", 0, 1, "damaged"),
            "database": sqlcipher3.DatabaseError("file is not a database"),
            "disk": OSError(5, "Input/output error"),
        }[failure]
        really_open = profiles.open_db

        def fail(path, key):
            if broken in str(path):
                raise error
            return really_open(path, key)

        monkeypatch.setattr(profiles, "open_db", fail)
    page = client.get("/people")
    assert page.status_code == 200
    assert f'data-open="delete-{broken}"' in page.text
    assert f"Profile {broken}" in page.text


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
        profile.save_person(Person(display_name="Sam Since", names=["Sam Since"]))
    post(client, "/setup/restore", backup=file_id, code=code)  # pressed twice
    with store.open() as profile:  # what has changed since isn't put back
        assert profile.person().display_name == "Sam Since"
    assert store.list_ids() == [old_id]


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
