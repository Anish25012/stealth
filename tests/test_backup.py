"""Encrypted backups to Google Drive, and restoring them with the recovery code."""

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta

import pytest

from stealth import backup
from stealth.cases.state import all_cases, create_case
from stealth.core import clock
from stealth.core.errors import DatabaseKeyError, MailAuthError, ProfileError
from stealth.core.secrets import MemoryStore
from stealth.mail import google_oauth
from stealth.mail.gmail_api import GmailSession
from stealth.mail.google_drive import FILES, UPLOAD, Drive, StoredFile
from stealth.profiles.models import google_account
from stealth.profiles.store import ProfileStore

NOW = datetime(2026, 12, 6, 9, tzinfo=UTC)


class FakeDrive:
    """Stealth's Drive app folder, in memory."""

    def __init__(self):
        self.stored: dict[str, tuple[str, bytes, datetime]] = {}
        self.refuse = False

    def upload(self, name, data):
        if self.refuse:
            raise MailAuthError("Stealth isn't allowed to keep backups in your Google Drive.")
        file_id = f"f{len(self.stored)}"
        self.stored[file_id] = (name, data, clock.now())
        return file_id

    def files(self, prefix=""):
        found = [
            StoredFile(i, n, when, len(d))
            for i, (n, d, when) in self.stored.items()
            if n.startswith(prefix)
        ]
        return sorted(found, key=lambda f: f.created, reverse=True)

    def download(self, file_id):
        return self.stored[file_id][1]

    def delete(self, file_id):
        del self.stored[file_id]


@pytest.fixture
def google_profile(store, person):
    profile_id, code = store.create()
    with store.open(profile_id) as profile:
        profile.save_person(person)
        profile.save_mail_account(google_account("person@gmail.com", is_own_mailbox=True), "r")
        create_case(
            profile.conn,
            broker_id="acme",
            broker_name="Acme Ltd",
            broker_domain="acme.example",
            category="data-aggregator",
            method="email",
            contact="privacy@acme.example",
            tier="core",
            template="erasure",
            ref="STL-0000AAAA",
        )
        (profile.evidence / "acme").mkdir()
        (profile.evidence / "acme" / "letter.eml").write_bytes(b"Subject: hello\r\n\r\nbody")
        yield profile, code


def _new_computer(tmp_path):
    return ProfileStore(MemoryStore(), home=tmp_path / "new-computer")


def test_a_backup_is_encrypted_and_restores_everything(google_profile, tmp_path):
    profile, code = google_profile
    clock.set_time(NOW)
    drive = FakeDrive()
    backup.back_up(profile, drive)
    ((name, data, _),) = drive.stored.values()
    assert name.startswith(f"stealth-backup-{profile.id}-")
    # Nothing readable anywhere in the file, and the part after the header is not a zip file:
    # an unencrypted zip starts with this signature and holds each file's name as plain text.
    # (Two letters such as "PK" turn up by chance in random bytes, so they prove nothing.)
    _header, _header_bytes, sealed = backup._parse(data)
    assert len(sealed) > 1000
    assert not sealed.startswith(b"PK\x03\x04")
    for readable in (b"Acme", b"hello", b"letter.eml", b"Test Person"):
        assert readable not in data

    store = _new_computer(tmp_path)
    restored = backup.open_backup(store, data, code)
    assert restored == profile.id
    assert store.active_id() == profile.id
    with store.open(restored) as copy:
        assert [c.ref for c in all_cases(copy.conn)] == ["STL-0000AAAA"]
        assert (copy.evidence / "acme" / "letter.eml").read_bytes().startswith(b"Subject: hello")
        assert copy.person().display_name == "Test Person"
    assert profile.settings().last_backup == NOW.isoformat()


def test_the_wrong_recovery_code_opens_nothing(google_profile, tmp_path):
    profile, _code = google_profile
    drive = FakeDrive()
    backup.back_up(profile, drive)
    data = next(iter(drive.stored.values()))[1]
    store = _new_computer(tmp_path)
    with pytest.raises(DatabaseKeyError):
        backup.open_backup(store, data, "AAAAA-AAAAA-AAAAA-AAAAA-AAAAA")
    assert store.list_ids() == []
    assert not (store.root / profile.id).exists()


def test_a_tampered_backup_is_refused(google_profile, tmp_path):
    profile, code = google_profile
    drive = FakeDrive()
    backup.back_up(profile, drive)
    data = bytearray(next(iter(drive.stored.values()))[1])
    data[-5] ^= 0xFF
    with pytest.raises(ProfileError, match="damaged"):
        backup.open_backup(_new_computer(tmp_path), bytes(data), code)


def test_restoring_never_overwrites_a_profile_already_here(google_profile, store):
    profile, code = google_profile
    drive = FakeDrive()
    backup.back_up(profile, drive)
    data = next(iter(drive.stored.values()))[1]
    with pytest.raises(ProfileError, match="already on this computer"):
        backup.open_backup(store, data, code)


def test_a_backup_cant_write_outside_its_folder(google_profile, tmp_path):
    profile, code = google_profile
    data = backup.seal(profile)
    header, header_bytes, _sealed = backup._parse(data)
    # Build a hostile archive sealed with the right key, to prove the path check is what stops it.
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from stealth.profiles import keys

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("../escaped.txt", "x")
    db_key = keys.unwrap_text(code, str(header["wrapped"]))
    sealed = AESGCM(backup._backup_key(db_key)).encrypt(
        bytes.fromhex(str(header["nonce"])), buffer.getvalue(), header_bytes
    )
    hostile = backup.MAGIC + len(header_bytes).to_bytes(4, "big") + header_bytes + sealed
    store = _new_computer(tmp_path)
    with pytest.raises(ProfileError, match="damaged") as refused:
        backup.open_backup(store, hostile, code)
    assert "outside" in (refused.value.hint or "")
    assert not (store.root / "escaped.txt").exists()
    assert not (store.root / profile.id).exists()


def test_only_the_newest_five_are_kept(google_profile):
    profile, _code = google_profile
    drive = FakeDrive()
    for day in range(7):
        clock.set_time(NOW + timedelta(days=7 * day))
        backup.back_up(profile, drive)
    assert len(drive.stored) == backup.KEEP
    newest = backup.newest_per_profile(drive)
    assert [f.profile_id for f in newest] == [profile.id]
    assert newest[0].file.created == NOW + timedelta(days=42)


def test_backups_are_weekly_and_retried_daily_after_a_failure(google_profile):
    profile, _code = google_profile
    clock.set_time(NOW)
    assert backup.due(profile, NOW)
    backup.back_up(profile, FakeDrive())
    assert not backup.due(profile, NOW + timedelta(days=6))
    assert backup.due(profile, NOW + timedelta(days=7))

    clock.set_time(NOW + timedelta(days=7))
    broken = FakeDrive()
    broken.refuse = True
    with pytest.raises(MailAuthError):
        backup.back_up(profile, broken)
    assert "isn't allowed" in profile.settings().last_backup_result
    assert not backup.due(profile, NOW + timedelta(days=7, hours=12))
    assert backup.due(profile, NOW + timedelta(days=8))


def test_no_backups_without_google_sign_in_or_when_turned_off(profile, google_profile):
    assert not backup.due(profile, NOW)  # app-password mail: no Drive
    google, _code = google_profile
    google.save_settings(backup_drive=False)
    assert not backup.due(google, NOW)


# The Drive client, against a pretend Google ------------------------------------------------


class FakeDriveApi:
    def __init__(self, status=200):
        self.status = status
        self.requests = []
        self.files = {}

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, headers, body))
        if self.status != 200:
            return self.status, {}, b'{"error": {"message": "insufficient scopes"}}'
        if method == "POST" and url.startswith(UPLOAD):
            meta = json.loads(body)
            assert meta["parents"] == ["appDataFolder"]
            self.pending = meta["name"]
            return 200, {"location": f"{UPLOAD}?upload_id=abc"}, b""
        if method == "PUT":
            self.files["id1"] = (self.pending, body)
            return 200, {}, b'{"id": "id1"}'
        if method == "GET" and url.startswith(f"{FILES}?"):
            listing = [
                {"id": i, "name": n, "createdTime": "2026-12-06T09:00:00Z", "size": str(len(d))}
                for i, (n, d) in self.files.items()
            ]
            return 200, {}, json.dumps({"files": listing}).encode()
        if method == "GET" and url.endswith("alt=media"):
            return 200, {}, self.files["id1"][1]
        return 404, {}, b"{}"


def _session():
    def token(method, url, headers, body):
        assert url == google_oauth.TOKEN_URL
        return 200, b'{"access_token": "a"}'

    return GmailSession(google_oauth.Client("id", "s"), "refresh", token)


def test_drive_uploads_to_its_app_folder_only_and_reads_back():
    api = FakeDriveApi()
    drive = Drive(_session(), api)
    assert drive.upload("stealth-backup-abc-x.bin", b"sealed") == "id1"
    assert [f.name for f in drive.files("stealth-backup-")] == ["stealth-backup-abc-x.bin"]
    assert drive.download("id1") == b"sealed"
    listing = next(r[1] for r in api.requests if r[0] == "GET" and "spaces=" in r[1])
    assert "spaces=appDataFolder" in listing
    assert all(r[2]["Authorization"] == "Bearer a" for r in api.requests)


def test_drive_without_permission_says_sign_in_again():
    drive = Drive(_session(), FakeDriveApi(status=403))
    with pytest.raises(MailAuthError, match="isn't allowed to keep backups"):
        drive.files()


# A new recovery code -------------------------------------------------------------------------


def test_a_new_recovery_code_retires_the_old_one_everywhere(google_profile, store, tmp_path):
    from stealth.profiles import keys

    profile, old_code = google_profile
    drive = FakeDrive()
    backup.back_up(profile, drive)
    old_backup = next(iter(drive.stored.values()))[1]
    old_key = keys.load_db_key(store.secrets, profile.id)

    with pytest.raises(ProfileError, match="using this profile"):
        store.rotate_recovery(profile.id)  # still open here: refused, and nothing changed
    assert keys.unwrap_key(old_code, profile.folder / "key.wrapped") == old_key
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None

    profile.conn.close()
    new_code = store.rotate_recovery(profile.id)
    assert new_code != old_code
    wrapped = profile.folder / "key.wrapped"
    with pytest.raises(DatabaseKeyError):
        keys.unwrap_key(old_code, wrapped)  # the old code no longer opens this computer's file
    assert keys.unwrap_key(new_code, wrapped) == keys.load_db_key(store.secrets, profile.id)
    assert keys.load_db_key(store.secrets, profile.id) != old_key
    assert not (profile.folder / "key.wrapped.new").exists()

    with store.open(profile.id) as reopened:  # the keychain has the new key; nothing is lost
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
        deleted = backup.replace_all(reopened, drive)
    assert deleted == 1
    [(_name, new_backup, _when)] = drive.stored.values()
    assert new_backup != old_backup

    # The old code opens nothing new: not the fresh backup, nor the database with its old key.
    with pytest.raises(DatabaseKeyError):
        backup.open_backup(_new_computer(tmp_path), new_backup, old_code)
    from stealth.db.connection import open_db

    with pytest.raises(DatabaseKeyError):
        open_db(profile.folder / "stealth.db", old_key)
    assert backup.open_backup(_new_computer(tmp_path), new_backup, new_code) == profile.id


def test_an_interrupted_new_code_is_undone_next_time(google_profile, store, monkeypatch):
    from stealth.profiles import keys

    profile, _code = google_profile
    real_save = keys.save_db_key

    def crash(*args):
        raise RuntimeError("power cut")

    monkeypatch.setattr(keys, "save_db_key", crash)
    profile.conn.close()
    with pytest.raises(RuntimeError):
        store.rotate_recovery(profile.id)  # the database took the new key; the keychain didn't
    monkeypatch.setattr(keys, "save_db_key", real_save)

    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None


@pytest.mark.parametrize("step", ["save_db_key", "replace"])
def test_after_an_interrupted_new_code_the_old_code_still_recovers_everything(
    google_profile, store, monkeypatch, tmp_path, step
):
    """The new code is only shown at the very end. If Stealth stops before that, the code the
    person holds must keep working: for this computer's recovery file and for the next backup.
    Otherwise no code they know opens anything, and a lost computer loses the lot."""
    from pathlib import Path

    from stealth.profiles import keys

    profile, old_code = google_profile
    profile.conn.close()

    def crash(*args, **kwargs):
        raise RuntimeError("power cut")

    if step == "save_db_key":  # the database has the new key; the keychain doesn't yet
        monkeypatch.setattr(keys, "save_db_key", crash)
    else:  # the keychain has it too; the recovery file hasn't been swapped yet
        monkeypatch.setattr(Path, "replace", crash)
    with pytest.raises(RuntimeError):
        store.rotate_recovery(profile.id)
    monkeypatch.undo()

    drive = FakeDrive()
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
        current = keys.load_db_key(store.secrets, profile.id)
        assert keys.unwrap_key(old_code, profile.folder / "key.wrapped") == current
        backup.back_up(reopened, drive)
    assert not (profile.folder / "key.wrapped.new").exists()
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None
    ((_name, data, _when),) = drive.stored.values()
    assert backup.open_backup(_new_computer(tmp_path), data, old_code) == profile.id


def test_a_change_that_stops_before_the_database_is_touched_leaves_no_trace(
    google_profile, store, monkeypatch
):
    from stealth.profiles import keys
    from stealth.profiles import store as store_module

    profile, old_code = google_profile
    profile.conn.close()
    key = keys.load_db_key(store.secrets, profile.id)

    def crash(*args, **kwargs):
        raise RuntimeError("power cut")

    monkeypatch.setattr(store_module, "_rekey", crash)
    with pytest.raises(RuntimeError):
        store.rotate_recovery(profile.id)
    monkeypatch.undo()
    assert (profile.folder / "key.wrapped.new").exists()  # what the crash left behind

    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    assert keys.load_db_key(store.secrets, profile.id) == key
    assert keys.unwrap_key(old_code, profile.folder / "key.wrapped") == key
    assert not (profile.folder / "key.wrapped.new").exists()
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None
    assert store.secrets.get(keys.previous_key_name(profile.id)) is None


def test_a_new_code_can_be_made_after_one_that_stopped(
    google_profile, store, monkeypatch, tmp_path
):
    from stealth.profiles import keys

    profile, old_code = google_profile
    profile.conn.close()
    monkeypatch.setattr(keys, "save_db_key", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        store.rotate_recovery(profile.id)
    monkeypatch.undo()

    new_code = store.rotate_recovery(profile.id)  # straight away, without opening in between
    current = keys.load_db_key(store.secrets, profile.id)
    assert keys.unwrap_key(new_code, profile.folder / "key.wrapped") == current
    with pytest.raises(DatabaseKeyError):
        keys.unwrap_key(old_code, profile.folder / "key.wrapped")
    drive = FakeDrive()
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
        backup.back_up(reopened, drive)
    ((_name, data, _when),) = drive.stored.values()
    assert backup.open_backup(_new_computer(tmp_path), data, new_code) == profile.id
    assert store.secrets.get(keys.previous_key_name(profile.id)) is None  # the old key is gone


def test_a_half_way_state_left_by_an_earlier_version_still_opens(google_profile, store):
    """Earlier versions kept no way back. Their half-way state (the database under the new key,
    which waits in the keychain) must still open."""
    from stealth.db.connection import open_db
    from stealth.profiles import keys
    from stealth.profiles import store as store_module

    profile, _code = google_profile
    profile.conn.close()
    new_key = keys.new_db_key()
    conn = open_db(profile.folder / "stealth.db", keys.load_db_key(store.secrets, profile.id))
    store_module._rekey(conn, new_key)
    conn.close()
    store.secrets.set(keys.pending_key_name(profile.id), new_key.hex())

    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    assert keys.load_db_key(store.secrets, profile.id) == new_key


def _left_by_0_4_0(store, profile, stopped):
    """What Stealth 0.3.3 to 0.4.0 left when a change of code stopped: the new recovery file
    waiting, the new key noted as "pending", and no note of the old key (they kept none).
    Returns the new key."""
    from stealth.db.connection import open_db
    from stealth.profiles import keys
    from stealth.profiles import store as store_module

    new_key = keys.new_db_key()
    keys.wrap_key(new_key, keys.new_recovery_code(), profile.folder / "key.wrapped.new")
    store.secrets.set(keys.pending_key_name(profile.id), new_key.hex())
    if stopped == "before the database changed":
        return new_key
    conn = open_db(profile.folder / "stealth.db", keys.load_db_key(store.secrets, profile.id))
    store_module._rekey(conn, new_key)
    conn.close()
    if stopped == "after the new key was saved":
        keys.save_db_key(store.secrets, profile.id, new_key)
    return new_key


@pytest.mark.parametrize("stopped", ["before the database changed", "before the new key was saved"])
def test_a_change_an_earlier_version_left_half_way_is_undone_and_the_old_code_still_works(
    google_profile, store, stopped
):
    """The fault this all started with, as 0.4.0 really leaves it. The main key is still the
    old one, so there is a way back after all: the database returns to it, and the code the
    person holds (the new one was never shown) opens everything again."""
    from stealth.profiles import keys

    profile, code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    _left_by_0_4_0(store, profile, stopped)

    for _ in range(2):
        with store.open(profile.id) as reopened:
            assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    assert keys.load_db_key(store.secrets, profile.id) == old_key
    assert not (profile.folder / "key.wrapped.new").exists()
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None
    assert store.secrets.get(keys.previous_key_name(profile.id)) is None
    store.secrets.delete(keys.key_name(profile.id))  # the computer is lost: only the code is left
    store.restore_key(profile.id, code)
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_a_change_an_earlier_version_left_after_saving_its_key_opens_and_can_be_made_again(
    google_profile, store
):
    """Here the old key is gone and the new code was never shown: nothing can put that right
    by itself. The profile still opens, and asking for a new code gives one that works."""
    from stealth.profiles import keys

    profile, _code = google_profile
    profile.conn.close()
    _left_by_0_4_0(store, profile, "after the new key was saved")

    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    new_code = store.rotate_recovery(profile.id)
    store.secrets.delete(keys.key_name(profile.id))
    store.restore_key(profile.id, new_code)
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    assert not (profile.folder / "key.wrapped.new").exists()
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None
    assert store.secrets.get(keys.previous_key_name(profile.id)) is None


def test_the_code_on_paper_still_recovers_a_change_an_earlier_version_left_after_saving_its_key(
    google_profile, store
):
    """The same leftover, and the person reaches for the code they hold instead. It gives back
    the old key while the database is under the new one, which only the spare "pending" key
    still knows: so opening must not have tidied that key away. With it, the database goes
    back under the old key, and the code on paper recovers it from then on."""
    from stealth.profiles import keys

    profile, code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    _left_by_0_4_0(store, profile, "after the new key was saved")

    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    store.restore_key(profile.id, code)
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    assert keys.load_db_key(store.secrets, profile.id) == old_key
    store.secrets.delete(keys.key_name(profile.id))  # the computer's password store is lost
    store.restore_key(profile.id, code)
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    assert not (profile.folder / "key.wrapped.new").exists()
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None


def _only_the_new_key_is_left(store, profile):
    """An earlier version's change of code stopped after it saved its new key, and that version
    was opened again afterwards: it tidied the spare key away. The database opens, under a key
    that is in one place only, and the code on paper belongs to the key before it."""
    from stealth.profiles import keys

    new_key = _left_by_0_4_0(store, profile, "after the new key was saved")
    store.secrets.delete(keys.pending_key_name(profile.id))
    return new_key


def test_the_code_on_paper_never_replaces_the_only_key_that_works(google_profile, store):
    """`stealth recover` used to put the code's key in the password store whatever was there.
    Here that threw away the only key that opens the database, for one that opens nothing."""
    from stealth.core.errors import ProfileError
    from stealth.profiles import keys

    profile, code = google_profile
    profile.conn.close()
    new_key = _only_the_new_key_is_left(store, profile)
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]

    with pytest.raises(ProfileError) as refused:
        store.restore_key(profile.id, code)
    assert "already opens on this computer" in refused.value.message
    assert "Nothing was changed" in refused.value.message
    assert "stealth recovery rotate" in refused.value.hint
    assert keys.load_db_key(store.secrets, profile.id) == new_key
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    # And the way out it names works: a new code, which recovers everything.
    new_code = store.rotate_recovery(profile.id)
    store.secrets.delete(keys.key_name(profile.id))
    store.restore_key(profile.id, new_code)
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_a_spare_copy_of_the_key_alone_is_no_way_back(google_profile, store):
    """The one case let through needs the earlier version's waiting recovery file as well as
    its spare key: only the two together start the way back to the code's key."""
    from stealth.core.errors import ProfileError
    from stealth.profiles import keys

    profile, code = google_profile
    profile.conn.close()
    new_key = _left_by_0_4_0(store, profile, "after the new key was saved")
    (profile.folder / "key.wrapped.new").unlink()
    with pytest.raises(ProfileError):
        store.restore_key(profile.id, code)
    assert keys.load_db_key(store.secrets, profile.id) == new_key
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_a_code_that_cannot_be_checked_replaces_no_key(google_profile, store, monkeypatch):
    """Something else is holding the database, so neither key can be tried on it. The key
    already in the password store may be the one that works: it stays."""
    from stealth.core.errors import ProfileError
    from stealth.profiles import keys
    from stealth.profiles import store as store_module

    profile, code = google_profile
    profile.conn.close()
    new_key = _only_the_new_key_is_left(store, profile)
    monkeypatch.setattr(store_module, "_opens", lambda database, key: False)
    with pytest.raises(ProfileError) as refused:
        store.restore_key(profile.id, code)
    assert "couldn't check" in refused.value.message
    assert "Close anything else that's using Stealth" in refused.value.hint
    assert keys.load_db_key(store.secrets, profile.id) == new_key


@pytest.mark.parametrize("gone", ["moved away", "empty"])
@pytest.mark.parametrize("spare", ["no spare key", "a spare key and a waiting recovery file"])
def test_a_missing_database_proves_no_key_right(google_profile, store, gone, spare, tmp_path):
    """Opening a database that isn't there makes a new, empty one under whatever key is tried,
    so "it opens" says nothing. The file is away for a while (moved, held by an antivirus, not
    copied back yet): the only key that opens the real one must not be thrown away meanwhile."""
    from stealth.core.errors import ProfileError
    from stealth.profiles import keys

    profile, code = google_profile
    profile.conn.close()
    if spare == "no spare key":
        new_key = _only_the_new_key_is_left(store, profile)
    else:
        new_key = _left_by_0_4_0(store, profile, "after the new key was saved")
    database, kept = profile.folder / "stealth.db", tmp_path / "kept.db"
    database.replace(kept)
    if gone == "empty":
        database.touch()

    with pytest.raises(ProfileError) as refused:
        store.restore_key(profile.id, code)
    assert "isn't in its folder" in refused.value.message
    assert "Nothing was changed" in refused.value.message
    assert "stealth.db" in refused.value.hint
    assert keys.load_db_key(store.secrets, profile.id) == new_key
    assert database.exists() == (gone == "empty")
    assert not database.exists() or database.stat().st_size == 0  # no new database was made

    kept.replace(database)
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def _secrets_of(store, profile):
    from stealth.profiles import keys

    names = (keys.key_name, keys.pending_key_name, keys.previous_key_name)
    return [store.secrets.get(name(profile.id)) for name in names]


def _left_by(store, profile, state):
    if state == "nothing left half-way":
        return
    if state == "this version's change, stopped":
        from stealth.profiles import keys

        new_key = _left_by_0_4_0(store, profile, "after the new key was saved")
        old = store.secrets.get(keys.key_name(profile.id))
        store.secrets.set(keys.previous_key_name(profile.id), old)
        return new_key
    return _left_by_0_4_0(store, profile, state)


@pytest.mark.parametrize("gone", ["moved away", "empty"])
@pytest.mark.parametrize(
    "state",
    [
        "nothing left half-way",
        "before the database changed",
        "before the new key was saved",
        "after the new key was saved",
        "this version's change, stopped",
    ],
)
def test_opening_a_profile_whose_database_is_away_makes_nothing_and_loses_no_key(
    google_profile, store, gone, state, tmp_path
):
    """The database file is away for a while: moved, held by an antivirus, not copied back
    yet. Opening the profile used to make a new, empty one in its place. Any key "opens" that,
    so where a change of recovery code had stopped half-way, the undo took the empty file as
    proof, kept the wrong key and tidied the spare one away: the only key that opened the real
    database. Now nothing is made and nothing is touched, however often it is tried."""
    from stealth.core.errors import ProfileError

    profile, _code = google_profile
    profile.conn.close()
    _left_by(store, profile, state)
    waiting = (profile.folder / "key.wrapped.new").exists()
    database, kept = profile.folder / "stealth.db", tmp_path / "kept.db"
    database.replace(kept)
    if gone == "empty":
        database.touch()
    before = _secrets_of(store, profile)

    for _ in range(2):
        with pytest.raises(ProfileError) as refused, store.open(profile.id):
            pass
        assert "isn't in its folder" in refused.value.message
        assert "Nothing was changed" in refused.value.message
        assert "stealth.db" in refused.value.hint
        assert _secrets_of(store, profile) == before
        assert (profile.folder / "key.wrapped.new").exists() == waiting
        assert database.exists() == (gone == "empty")
        assert not database.exists() or database.stat().st_size == 0  # no new database
        assert not list(profile.folder.glob("stealth.db-*"))

    kept.replace(database)
    for _ in range(2):
        with store.open(profile.id) as reopened:
            assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_a_backup_folder_without_its_database_is_not_listed(store, tmp_path):
    """Putting a profile back from a backup opens its database first. A folder that has none
    used to get a new, empty one, and was listed as a person."""
    from stealth.core.errors import ProfileError
    from stealth.profiles import keys

    (store.root / "abcdef123456").mkdir(parents=True)
    with pytest.raises(ProfileError, match="isn't in its folder"):
        store.adopt("abcdef123456", keys.new_db_key())
    assert "abcdef123456" not in store.list_ids()
    assert not (store.root / "abcdef123456" / "stealth.db").exists()


def test_the_way_out_given_for_a_lost_database_starts_with_deleting(
    google_profile, store, tmp_path
):
    """The hint used to say "restore from a backup", which is refused while the person is
    still listed. It says to delete them first."""
    from stealth.core.errors import ProfileError

    profile, _code = google_profile
    profile.conn.close()
    (profile.folder / "stealth.db").replace(tmp_path / "kept.db")
    with pytest.raises(ProfileError) as refused, store.open(profile.id):
        pass
    # Only with a backup to restore from: deleting takes the letters and the recovery file too.
    assert (
        "If the file is lost for good and you have a backup, delete this person under People, "
        "then restore them from the backup." in refused.value.hint
    )


def test_a_new_profile_still_gets_its_database(store):
    profile_id, _code = store.create()
    with store.open(profile_id) as profile:
        assert all_cases(profile.conn) == []


def test_a_profile_whose_database_is_away_can_still_be_deleted(google_profile, store, tmp_path):
    profile, _code = google_profile
    profile.conn.close()
    (profile.folder / "stealth.db").replace(tmp_path / "kept.db")
    store.delete(profile.id)
    assert profile.id not in store.list_ids() and not profile.folder.exists()


@pytest.mark.parametrize("held", ["no key", "the code's own key"])
def test_no_code_is_taken_while_the_database_is_away(google_profile, store, held, tmp_path):
    """Even with nothing to replace. Saying "Restored" would be untrue, the next opening would
    make an empty database, and where an earlier version's change had stopped half-way that
    opening would tidy away the spare key: the only copy of the one that opens the real file."""
    from stealth.core.errors import ProfileError
    from stealth.profiles import keys

    profile, code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    new_key = _left_by_0_4_0(store, profile, "before the new key was saved")
    if held == "no key":
        store.secrets.delete(keys.key_name(profile.id))
    database, kept = profile.folder / "stealth.db", tmp_path / "kept.db"
    database.replace(kept)

    with pytest.raises(ProfileError) as refused:
        store.restore_key(profile.id, code)
    assert "isn't in its folder" in refused.value.message
    assert not database.exists()
    assert store.secrets.get(keys.pending_key_name(profile.id)) == new_key.hex()
    assert store.secrets.get(keys.key_name(profile.id)) == (
        None if held == "no key" else old_key.hex()
    )

    kept.replace(database)
    store.restore_key(profile.id, code)
    for _ in range(2):
        with store.open(profile.id) as reopened:
            assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_the_way_to_a_new_code_names_the_profile(google_profile, store):
    """`stealth recovery rotate` alone acts on the profile in use, which may be another one:
    it would change a healthy profile's code and leave this one as it was."""
    from stealth.core.errors import ProfileError

    profile, code = google_profile
    profile.conn.close()
    _only_the_new_key_is_left(store, profile)
    with pytest.raises(ProfileError) as refused:
        store.restore_key(profile.id, code)
    assert f"stealth recovery rotate --profile-id {profile.id}`" in refused.value.hint


def test_something_that_is_no_key_at_all_is_replaced(google_profile, store):
    """The password store holds rubbish under the key's name. It opens nothing, so there is
    nothing to keep: the code's key goes in, and the spare key leads back from there."""
    from stealth.profiles import keys

    profile, code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    _left_by_0_4_0(store, profile, "after the new key was saved")
    store.secrets.set(keys.key_name(profile.id), "not a key")

    store.restore_key(profile.id, code)
    assert keys.load_db_key(store.secrets, profile.id) == old_key
    for _ in range(2):
        with store.open(profile.id) as reopened:
            assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_two_keys_that_both_fail_are_said_to_fail(google_profile, store):
    """Neither the key on this computer nor the code's key opens the database, and nothing is
    holding it: "try again" alone would never help, so the message says what it may mean."""
    from stealth.core.errors import ProfileError
    from stealth.profiles import keys

    profile, code = google_profile
    profile.conn.close()
    _only_the_new_key_is_left(store, profile)
    wrong = keys.new_db_key()
    store.secrets.set(keys.key_name(profile.id), wrong.hex())
    with pytest.raises(ProfileError) as refused:
        store.restore_key(profile.id, code)
    assert "couldn't check" in refused.value.message
    assert "neither that code nor the key on this computer opens" in refused.value.hint
    assert keys.load_db_key(store.secrets, profile.id) == wrong


def test_the_code_that_matches_is_always_taken(google_profile, store):
    """Nothing is wrong, and the person runs `stealth recover` anyway: no harm, no refusal."""
    from stealth.profiles import keys

    profile, code = google_profile
    profile.conn.close()
    key = keys.load_db_key(store.secrets, profile.id)
    store.restore_key(profile.id, code)
    assert keys.load_db_key(store.secrets, profile.id) == key
    store.secrets.set(keys.key_name(profile.id), keys.new_db_key().hex())  # a key that is wrong
    store.restore_key(profile.id, code)
    assert keys.load_db_key(store.secrets, profile.id) == key
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_a_key_is_not_put_back_while_the_code_is_being_changed(google_profile, store):
    from stealth.core.errors import ProfileError
    from stealth.profiles import keys
    from stealth.profiles import store as store_module

    profile, code = google_profile
    profile.conn.close()
    key = keys.load_db_key(store.secrets, profile.id)
    with store_module._recovery_lock(profile.folder) as mine:
        assert mine
        with pytest.raises(ProfileError) as refused:
            store.restore_key(profile.id, code)
    assert refused.value.message == store_module.CHANGING
    assert keys.load_db_key(store.secrets, profile.id) == key
    store.restore_key(profile.id, code)  # and once the change is over, it is


def test_deleting_a_profile_whose_new_code_stopped_leaves_no_key_behind(
    google_profile, store, monkeypatch
):
    from stealth.profiles import keys

    profile, _code = google_profile
    profile.conn.close()
    monkeypatch.setattr(keys, "save_db_key", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        store.rotate_recovery(profile.id)
    monkeypatch.undo()
    store.delete(profile.id)
    assert [name for name in store.secrets._values if profile.id in name] == []


def _rekey_that_cannot_write(monkeypatch, folder):
    """Make SQLCipher's re-encryption fail the quiet way: its rollback journal can't be made,
    because a folder stands where the file has to go. It still answers "ok"."""
    from stealth.profiles import store as store_module

    real = store_module._rekey
    in_the_way = folder / "stealth.db-journal"

    def rekey(conn, key):
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode = DELETE")
        in_the_way.mkdir()
        real(conn, key)

    monkeypatch.setattr(store_module, "_rekey", rekey)
    return in_the_way


def _as_before(store, profile, old_code, old_key):
    from stealth.profiles import keys

    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    assert keys.load_db_key(store.secrets, profile.id) == old_key
    assert keys.unwrap_key(old_code, profile.folder / "key.wrapped") == old_key
    assert not (profile.folder / "key.wrapped.new").exists()
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None
    assert store.secrets.get(keys.previous_key_name(profile.id)) is None


def test_a_change_of_key_that_does_not_take_changes_nothing(google_profile, store, monkeypatch):
    """SQLCipher can fail to re-encrypt the database and still say "ok". Stealth must notice
    before it throws the old key away: otherwise the database stays under a key nobody has any
    more, and no code opens it."""
    from stealth.profiles import keys
    from stealth.profiles import store as store_module

    profile, old_code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    monkeypatch.setattr(store_module, "_rekey", lambda conn, key: None)  # "ok", and nothing done

    with pytest.raises(ProfileError, match="Nothing has changed"):
        store.rotate_recovery(profile.id)
    monkeypatch.undo()

    assert store.secrets.get(keys.pending_key_name(profile.id)) is None  # tidy straight away
    assert not (profile.folder / "key.wrapped.new").exists()
    _as_before(store, profile, old_code, old_key)
    new_code = store.rotate_recovery(profile.id)  # and the next try works
    assert keys.unwrap_key(new_code, profile.folder / "key.wrapped") != old_key
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_a_change_of_key_sqlcipher_could_not_write_loses_nothing(
    google_profile, store, monkeypatch
):
    """The real thing: SQLCipher's journal can't be made, and it says "ok" all the same."""
    from stealth.core.errors import StealthError
    from stealth.profiles import keys

    profile, old_code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    in_the_way = _rekey_that_cannot_write(monkeypatch, profile.folder)

    with pytest.raises(StealthError):
        store.rotate_recovery(profile.id)  # no new code is handed out
    monkeypatch.undo()
    in_the_way.rmdir()

    _as_before(store, profile, old_code, old_key)


def test_an_undo_that_does_not_take_keeps_every_key_until_it_does(
    google_profile, store, monkeypatch
):
    """The same quiet failure while going back to the old key: the database is still under the
    new one, so the new key must not be thrown away."""
    from stealth.profiles import keys

    profile, old_code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)

    def crash(*args):
        raise RuntimeError("power cut")

    monkeypatch.setattr(keys, "save_db_key", crash)
    with pytest.raises(RuntimeError):
        store.rotate_recovery(profile.id)  # the database took the new key; then Stealth stopped
    monkeypatch.undo()

    in_the_way = _rekey_that_cannot_write(monkeypatch, profile.folder)
    with pytest.raises(ProfileError, match="Nothing is lost"), store.open(profile.id):
        pass
    monkeypatch.undo()
    in_the_way.rmdir()
    assert store.secrets.get(keys.pending_key_name(profile.id)) is not None  # still opens it
    assert (profile.folder / "key.wrapped.new").exists()

    with store.open(profile.id) as reopened:  # the way is clear: the undo goes through
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    assert keys.load_db_key(store.secrets, profile.id) == old_key
    assert keys.unwrap_key(old_code, profile.folder / "key.wrapped") == old_key
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None
    assert store.secrets.get(keys.previous_key_name(profile.id)) is None


def test_the_new_code_is_still_given_when_tidying_the_keychain_fails(
    google_profile, store, monkeypatch
):
    """Once the recovery file is swapped the old code is dead, so the new one must reach the
    person whatever happens next. Here the password store stops answering."""
    from stealth.core.errors import StealthError
    from stealth.profiles import keys

    profile, old_code = google_profile
    profile.conn.close()

    def locked(name):
        raise StealthError("Stealth couldn't reach your computer's password store.")

    monkeypatch.setattr(store.secrets, "delete", locked)
    new_code = store.rotate_recovery(profile.id)
    monkeypatch.undo()

    wrapped = profile.folder / "key.wrapped"
    assert keys.unwrap_key(new_code, wrapped) == keys.load_db_key(store.secrets, profile.id)
    with pytest.raises(DatabaseKeyError):
        keys.unwrap_key(old_code, wrapped)
    with store.open(profile.id) as reopened:  # and the next opening tidies up
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None
    assert store.secrets.get(keys.previous_key_name(profile.id)) is None


def test_opening_the_profile_elsewhere_never_undoes_a_change_that_is_still_running(
    google_profile, store, monkeypatch
):
    """The app reads the profile every few seconds. If that happens while `stealth recovery
    rotate` is half-way, it must wait its turn, not "undo" a change that hasn't stopped."""
    from stealth.profiles import keys
    from stealth.profiles import store as store_module

    profile, _old_code = google_profile
    profile.conn.close()
    elsewhere = ProfileStore(store.secrets, home=store.home)  # the app, say
    real = store_module._rekey
    seen = []

    def rekey(conn, key):
        for when in ("before", "after"):
            with (
                pytest.raises(ProfileError, match="recovery code right now") as refused,
                elsewhere.open(profile.id),
            ):
                pass
            seen.append((when, str(refused.value)))
            if when == "before":
                real(conn, key)

    monkeypatch.setattr(store_module, "_rekey", rekey)
    new_code = store.rotate_recovery(profile.id)
    monkeypatch.undo()

    assert [when for when, _ in seen] == ["before", "after"]
    wrapped = profile.folder / "key.wrapped"
    assert keys.unwrap_key(new_code, wrapped) == keys.load_db_key(store.secrets, profile.id)
    with elsewhere.open(profile.id) as reopened:  # once it has finished, the app carries on
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_two_changes_of_code_at_once_are_refused(google_profile, store, monkeypatch):
    from stealth.profiles import keys
    from stealth.profiles import store as store_module

    profile, _old_code = google_profile
    profile.conn.close()
    elsewhere = ProfileStore(store.secrets, home=store.home)
    real = store_module._rekey

    def rekey(conn, key):
        with pytest.raises(ProfileError, match="recovery code right now"):
            elsewhere.rotate_recovery(profile.id)
        real(conn, key)

    monkeypatch.setattr(store_module, "_rekey", rekey)
    new_code = store.rotate_recovery(profile.id)
    wrapped = profile.folder / "key.wrapped"
    assert keys.unwrap_key(new_code, wrapped) == keys.load_db_key(store.secrets, profile.id)


def test_the_lock_is_held_across_programs_and_let_go_when_one_is_killed(tmp_path):
    """A change of code running in another program holds the lock; one that crashed doesn't.
    The operating system decides, so a stale lock file left behind means nothing."""
    import subprocess
    import sys
    import time

    from stealth.profiles.store import _recovery_lock

    hold = (
        "import sys, pathlib\n"
        "from stealth.profiles.store import _recovery_lock\n"
        "with _recovery_lock(pathlib.Path(sys.argv[1])) as mine:\n"
        "    print('held' if mine else 'refused', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    other = subprocess.Popen(
        [sys.executable, "-c", hold, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert other.stdout is not None and other.stdout.readline().strip() == "held"
        with _recovery_lock(tmp_path) as mine:
            assert not mine
    finally:
        other.kill()  # no chance to tidy up, as in a crash
        other.wait(timeout=30)
        for pipe in (other.stdin, other.stdout):
            if pipe is not None:
                pipe.close()
    assert (tmp_path / "recovery.lock").exists()  # the file is still there
    # In a virtual environment on Windows, Python is started by a small launcher: killing that
    # ends the real interpreter a moment later, and only then is the lock let go.
    waited = 0.0
    while True:
        with _recovery_lock(tmp_path) as mine:
            if mine or waited >= 20:
                assert mine
                break
        time.sleep(0.1)
        waited += 0.1


# What the second review of the change found -----------------------------------------------------


class _WindowsError(Exception):
    """What the Windows password store raises: its own error, not one of keyring's."""


def _keyring_in_memory(monkeypatch):
    """The real `KeyringStore`, over a password store kept in memory."""
    import keyring
    import keyring.errors

    values: dict[tuple[str, str], str] = {}

    def delete(service, name):
        if (service, name) not in values:
            raise keyring.errors.PasswordDeleteError(name)
        del values[(service, name)]

    monkeypatch.setattr(keyring, "get_password", lambda s, n: values.get((s, n)))
    monkeypatch.setattr(keyring, "set_password", lambda s, n, v: values.__setitem__((s, n), v))
    monkeypatch.setattr(keyring, "delete_password", delete)
    return values


def _broken(*args):
    raise _WindowsError(1312, "CredDelete", "A specified logon session does not exist.")


@pytest.mark.parametrize("call", ["get_password", "set_password", "delete_password"])
def test_any_failure_of_the_password_store_is_said_in_plain_english(monkeypatch, call):
    """On Windows the password store fails with its own kind of error. It used to pass straight
    through every safeguard written for "the password store isn't answering"."""
    import keyring

    from stealth.core.errors import StealthError
    from stealth.core.secrets import KeyringStore

    _keyring_in_memory(monkeypatch)
    monkeypatch.setattr(keyring, call, _broken)
    secrets = KeyringStore()
    with pytest.raises(StealthError, match="password store"):
        {
            "get_password": lambda: secrets.get("name"),
            "set_password": lambda: secrets.set("name", "value"),
            "delete_password": lambda: secrets.delete("name"),
        }[call]()


def test_the_new_code_is_given_whatever_goes_wrong_while_tidying(tmp_path, monkeypatch):
    """Once the recovery file is swapped the old code is dead. Whatever the password store
    does next, and however it says so, the new code must reach the person."""
    import keyring

    from stealth.core.secrets import KeyringStore
    from stealth.profiles import keys

    _keyring_in_memory(monkeypatch)
    store = ProfileStore(KeyringStore(), home=tmp_path / "home")
    profile_id, old_code = store.create()
    monkeypatch.setattr(keyring, "delete_password", _broken)
    monkeypatch.setattr(store.secrets, "delete", _broken)  # even an error nobody expected

    new_code = store.rotate_recovery(profile_id)

    wrapped = store.root / profile_id / "key.wrapped"
    assert keys.unwrap_key(new_code, wrapped) == keys.load_db_key(store.secrets, profile_id)
    with pytest.raises(DatabaseKeyError):
        keys.unwrap_key(old_code, wrapped)


def test_a_password_store_that_cannot_delete_never_stops_the_profile_opening(
    google_profile, store, monkeypatch
):
    """Tidying away the spare keys is only tidying. While the password store refuses to delete,
    the profile still opens (it used to fail every time), and the tidying happens once it can."""
    from stealth.core.errors import StealthError
    from stealth.profiles import keys

    profile, _old_code = google_profile
    profile.conn.close()

    def locked(name):
        raise StealthError("Stealth couldn't reach your computer's password store.")

    monkeypatch.setattr(store.secrets, "delete", locked)
    store.rotate_recovery(profile.id)
    with store.open(profile.id) as reopened:  # still refusing to delete
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    monkeypatch.undo()

    with store.open(profile.id):
        pass
    assert store.secrets.get(keys.pending_key_name(profile.id)) is None
    assert store.secrets.get(keys.previous_key_name(profile.id)) is None


@pytest.mark.parametrize("stops", ["the password store fails", "the disk is full", "killed"])
def test_spare_keys_left_by_one_change_never_send_the_next_one_back_too_far(
    tmp_path, monkeypatch, stops
):
    """A change of code finished, but the password store wouldn't delete, so the key from
    before it stayed as a spare. The next change stopped just after writing its new recovery
    file. Undoing that one used the stale spare: the database went back under a key from two
    codes ago, which the code the person holds doesn't open. Everything still worked on that
    computer, so nothing showed until the computer was lost."""
    from stealth.core.errors import StealthError
    from stealth.core.secrets import MemoryStore
    from stealth.profiles import keys

    store = ProfileStore(MemoryStore(), home=tmp_path / "home")
    profile_id, _first_code = store.create()

    def refuse(*args):
        raise StealthError("Stealth couldn't reach your computer's password store.")

    with monkeypatch.context() as patch:
        patch.setattr(store.secrets, "delete", refuse)
        held = store.rotate_recovery(profile_id)  # completes: this is the code the person holds
    key = keys.load_db_key(store.secrets, profile_id)
    really_wrap = keys.wrap_key

    def no_room(new_key, code, path):
        path.write_text("", encoding="utf-8")  # the file is made, and then nothing fits in it
        raise OSError(28, "No space left on device")

    def killed(new_key, code, path):
        really_wrap(new_key, code, path)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(store.secrets, "delete", refuse)
        if stops == "the password store fails":
            patch.setattr(store.secrets, "set", refuse)
        else:
            patch.setattr(keys, "wrap_key", no_room if stops == "the disk is full" else killed)
        with pytest.raises((StealthError, OSError, KeyboardInterrupt)):
            store.rotate_recovery(profile_id)

    with store.open(profile_id):
        pass
    assert keys.load_db_key(store.secrets, profile_id) == key
    store.secrets.delete(keys.key_name(profile_id))  # the computer is lost: only the code is left
    store.restore_key(profile_id, held)
    with store.open(profile_id) as profile:
        assert profile.settings() is not None
    assert store.secrets.get(keys.pending_key_name(profile_id)) is None
    assert store.secrets.get(keys.previous_key_name(profile_id)) is None
    assert not (store.root / profile_id / "key.wrapped.new").exists()


def test_spare_keys_that_cannot_be_tidied_never_hide_why_a_profile_will_not_open(
    tmp_path, monkeypatch
):
    """With a spare key left behind, a database that really wouldn't open was reported as "a
    change of code is running right now", for ever, and the way to restore it was never said."""
    from stealth.core.errors import StealthError
    from stealth.core.secrets import MemoryStore
    from stealth.profiles import keys

    store = ProfileStore(MemoryStore(), home=tmp_path / "home")
    profile_id, _ = store.create()

    def refuse(name):
        raise StealthError("Stealth couldn't reach your computer's password store.")

    monkeypatch.setattr(store.secrets, "delete", refuse)
    store.rotate_recovery(profile_id)
    spare = store.secrets.get(keys.pending_key_name(profile_id))
    keys.save_db_key(store.secrets, profile_id, keys.new_db_key())  # the wrong key, somehow
    for _ in range(2):
        with pytest.raises(DatabaseKeyError) as caught, store.open(profile_id):
            pass
        assert "recovery code" in (caught.value.hint or "")
    # ...and the spare is never taken for the key: that is only for an older version's leftovers
    assert store.secrets.get(keys.pending_key_name(profile_id)) == spare


@pytest.mark.parametrize("stuck", ["pending", "previous"])
def test_tidying_never_leaves_a_waiting_key_on_its_own(tmp_path, monkeypatch, stuck):
    """A "pending" key with no "previous" key beside it is what an older version left when it
    stopped half-way, and is taken for the real key if the database won't open. Tidying that
    stops part-way must never leave that picture."""
    from stealth.core.errors import StealthError
    from stealth.core.secrets import MemoryStore
    from stealth.profiles import keys

    store = ProfileStore(MemoryStore(), home=tmp_path / "home")
    profile_id, _ = store.create()
    names = {
        "pending": keys.pending_key_name(profile_id),
        "previous": keys.previous_key_name(profile_id),
    }
    really_delete = store.secrets.delete

    def refuse_one(name):
        if name == names[stuck]:
            raise StealthError("Stealth couldn't reach your computer's password store.")
        really_delete(name)

    monkeypatch.setattr(store.secrets, "delete", refuse_one)
    store.rotate_recovery(profile_id)
    left = {what for what, name in names.items() if store.secrets.get(name) is not None}
    assert left != {"pending"}
    assert stuck in left


def test_an_undo_is_done_even_if_the_spare_keys_cannot_be_tidied_away(
    google_profile, store, monkeypatch
):
    from stealth.core.errors import StealthError
    from stealth.profiles import keys

    profile, old_code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    monkeypatch.setattr(keys, "save_db_key", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        store.rotate_recovery(profile.id)  # the database took the new key; then Stealth stopped
    monkeypatch.undo()

    def locked(name):
        raise StealthError("Stealth couldn't reach your computer's password store.")

    monkeypatch.setattr(store.secrets, "delete", locked)
    with store.open(profile.id) as reopened:  # undone, though nothing could be tidied
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]
    monkeypatch.undo()
    _as_before(store, profile, old_code, old_key)


def test_a_check_that_cannot_be_made_throws_no_key_away(google_profile, store, monkeypatch):
    """The database really is under the new key, but something holds it at the moment Stealth
    checks, so neither key seems to open it. Concluding "the change didn't take" would throw
    away the only key that works. Every key is kept, and the next opening sorts it out."""
    import functools

    import sqlcipher3

    from stealth.db import connection
    from stealth.profiles import keys
    from stealth.profiles import store as store_module

    profile, old_code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    real, real_connect, holding = store_module._rekey, sqlcipher3.connect, []

    def rekey(conn, key):
        real(conn, key)
        other = real_connect(str(profile.folder / "stealth.db"), isolation_level=None)
        other.execute(f"""PRAGMA key = "x'{key.hex()}'" """)
        other.execute("BEGIN EXCLUSIVE")  # antivirus or a backup program, say
        holding.append(other)

    monkeypatch.setattr(store_module, "_rekey", rekey)
    # Don't wait the usual five seconds for the other program to let go.
    quick = functools.partial(real_connect, timeout=0.1)
    monkeypatch.setattr(connection.sqlcipher3, "connect", quick)
    with pytest.raises(ProfileError, match="Nothing is lost"):
        store.rotate_recovery(profile.id)
    monkeypatch.undo()
    assert store.secrets.get(keys.pending_key_name(profile.id)) is not None  # still opens it
    holding[0].execute("ROLLBACK")
    holding[0].close()

    _as_before(store, profile, old_code, old_key)


def test_a_new_recovery_file_left_all_alone_is_removed(google_profile, store):
    from stealth.profiles import keys

    profile, old_code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    (profile.folder / "key.wrapped.new").write_text("{}", encoding="utf-8")
    _as_before(store, profile, old_code, old_key)


def test_a_new_recovery_file_that_does_not_read_back_changes_nothing(
    google_profile, store, monkeypatch
):
    """The file is what makes the new code work. If what was written doesn't give the new key
    back, the change stops before anything else is touched."""
    from stealth.profiles import keys

    profile, old_code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    real = keys.wrap_key

    def damaged(db_key, code, path):
        real(keys.new_db_key(), code, path)  # a disk that gives back something else

    monkeypatch.setattr(keys, "wrap_key", damaged)
    with pytest.raises(ProfileError, match="Nothing has changed"):
        store.rotate_recovery(profile.id)
    monkeypatch.undo()
    assert not (profile.folder / "key.wrapped.new").exists()
    _as_before(store, profile, old_code, old_key)


def _half_way(store, profile):
    """As things stand in the middle of a change: the database under the new key, both spare
    keys in the password store, the new recovery file waiting."""
    from stealth.db.connection import open_db
    from stealth.profiles import keys
    from stealth.profiles import store as store_module

    old_key = keys.load_db_key(store.secrets, profile.id)
    new_key = keys.new_db_key()
    keys.wrap_key(new_key, keys.new_recovery_code(), profile.folder / "key.wrapped.new")
    store.secrets.set(keys.previous_key_name(profile.id), old_key.hex())
    store.secrets.set(keys.pending_key_name(profile.id), new_key.hex())
    conn = open_db(profile.folder / "stealth.db", old_key)
    store_module._rekey(conn, new_key)
    conn.close()
    return old_key, new_key


def test_an_opening_that_began_just_before_a_change_never_takes_its_keys(
    google_profile, store, monkeypatch
):
    """The app looked ("nothing half-way"), then a change of code began in another program,
    then the app's key didn't fit. It used to take the waiting key for its own and delete it
    from under the change that was still running."""
    from stealth.profiles import keys

    profile, _old_code = google_profile
    profile.conn.close()
    monkeypatch.setattr(store, "_undo_unfinished_rotation", lambda *a: None)  # looked earlier
    _old_key, new_key = _half_way(store, profile)

    with pytest.raises(ProfileError, match="recovery code right now"), store.open(profile.id):
        pass
    assert store.secrets.get(keys.pending_key_name(profile.id)) == new_key.hex()
    assert store.secrets.get(keys.previous_key_name(profile.id)) is not None
    monkeypatch.undo()
    with store.open(profile.id) as reopened:  # the next look finds it and puts things right
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_an_opening_that_read_the_key_just_before_a_change_finished_still_opens(
    google_profile, store, monkeypatch
):
    from stealth.profiles import keys

    profile, _old_code = google_profile
    profile.conn.close()
    old_key = keys.load_db_key(store.secrets, profile.id)
    store.rotate_recovery(profile.id)  # in another program, start to finish
    real, asked = keys.load_db_key, []

    def stale_once(secrets, profile_id):
        asked.append(profile_id)
        return old_key if len(asked) == 1 else real(secrets, profile_id)

    monkeypatch.setattr(keys, "load_db_key", stale_once)
    with store.open(profile.id) as reopened:
        assert [c.ref for c in all_cases(reopened.conn)] == ["STL-0000AAAA"]


def test_the_lock_file_is_no_part_of_a_backup_and_never_stops_one(google_profile, store):
    from stealth.profiles.store import _recovery_lock

    profile, _code = google_profile
    with _recovery_lock(profile.folder) as mine:  # held: on Windows the file can't be read
        assert mine
        packed = backup._zip_folder(profile.folder)
    with zipfile.ZipFile(io.BytesIO(packed)) as archive:
        assert "recovery.lock" not in archive.namelist()
        assert "stealth.db" in archive.namelist()
