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
    assert b"Acme" not in data and b"hello" not in data and b"PK" not in data[60:200]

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
