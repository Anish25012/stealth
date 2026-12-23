import sys
from pathlib import Path

import pytest
import sqlcipher3

from stealth import backup
from stealth.core import paths
from stealth.core.errors import DatabaseKeyError, ProfileError
from stealth.db import connection, events
from stealth.profiles import keys
from stealth.profiles.models import MailAccount, Person
from stealth.profiles.store import ProfileStore


def test_database_file_is_encrypted_on_disk(store: ProfileStore, person: Person):
    pid, _ = store.create()
    with store.open(pid) as p:
        p.save_person(person)
    raw = (store.root / pid / "stealth.db").read_bytes()
    assert b"SQLite format 3" not in raw
    assert b"test.person@example.org" not in raw


def test_wrong_key_is_reported_in_plain_english(tmp_path):
    path = tmp_path / "x.db"
    connection.open_db(path, b"a" * 32).execute("CREATE TABLE t (a)").connection.close()
    with pytest.raises(DatabaseKeyError) as err:
        connection.open_db(path, b"b" * 32)
    assert "unlock" in err.value.message


def test_short_key_rejected(tmp_path):
    with pytest.raises(ValueError):
        connection.open_db(tmp_path / "x.db", b"short")


def test_migrations_are_idempotent_and_set_version(store: ProfileStore):
    pid, _ = store.create()
    with store.open(pid) as p:
        latest = connection.available_migrations()[-1][0]
        assert connection.migrate(p.conn) == latest
        assert p.conn.execute("PRAGMA user_version").fetchone()[0] == latest


def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    conn = connection.open_db(tmp_path / "x.db", b"a" * 32)
    monkeypatch.setattr(
        connection,
        "available_migrations",
        lambda: [(1, "bad.sql", "CREATE TABLE ok (a); CREATE TABLE ok (a);")],
    )
    with pytest.raises(sqlcipher3.Error):
        connection.migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0


def test_event_log_rejects_update_and_delete(profile):
    events.append(profile.conn, "something", detail="x")
    for sql in ("UPDATE event SET type = 'edited'", "DELETE FROM event"):
        with pytest.raises(sqlcipher3.IntegrityError, match="append-only"):
            profile.conn.execute(sql)


def test_event_chain_verifies_and_detects_tampering(profile):
    for i in range(5):
        events.append(profile.conn, "step", n=i)
    assert events.verify_chain(profile.conn)
    # A determined editor can drop the trigger. The chain must still catch them.
    profile.conn.execute("DROP TRIGGER event_no_update")
    profile.conn.execute("UPDATE event SET payload = '{\"n\": 99}' WHERE id = 3")
    assert not events.verify_chain(profile.conn)


def test_two_profiles_cannot_read_each_other(store: ProfileStore, person: Person):
    a, _ = store.create()
    b, _ = store.create()
    with store.open(a) as p:
        p.save_person(person)
    with store.open(b) as p:
        p.save_person(Person(display_name="Someone Else", emails=["else@example.org"]))
    key_b = keys.load_db_key(store.secrets, b)
    with pytest.raises(DatabaseKeyError):
        connection.open_db(store.root / a / "stealth.db", key_b)
    with store.open(b) as p:
        assert p.person().emails == ["else@example.org"]


def test_index_file_holds_no_personal_data(store: ProfileStore, person: Person):
    pid, _ = store.create()
    with store.open(pid) as p:
        p.save_person(person)
    assert "Test Person" not in store.index_path.read_text("utf-8")


def test_recovery_code_restores_a_lost_key(store: ProfileStore, person: Person):
    pid, code = store.create()
    with store.open(pid) as p:
        p.save_person(person)
    store.secrets.delete(keys.key_name(pid))
    with pytest.raises(DatabaseKeyError), store.open(pid):
        pass
    store.restore_key(pid, code.lower().replace("-", " "))  # forgiving of how it's typed
    with store.open(pid) as p:
        assert p.person().display_name == "Test Person"


def test_wrong_recovery_code_is_rejected(store: ProfileStore):
    pid, _ = store.create()
    with pytest.raises(DatabaseKeyError):
        store.restore_key(pid, keys.new_recovery_code())


def test_recovery_code_alphabet_is_unambiguous():
    code = keys.new_recovery_code()
    assert len(code) == 29
    assert not set(code) & set("ILOU")


def test_delete_removes_folder_and_keys(store: ProfileStore):
    a, _ = store.create()
    b, _ = store.create()
    store.delete(a)
    assert not (store.root / a).exists()
    assert store.secrets.get(keys.key_name(a)) is None
    assert store.active_id() == b
    store.delete(b)
    with pytest.raises(ProfileError):
        store.active_id()


# Deleting is all or nothing --------------------------------------------------------------------


def _files(folder: Path) -> list[str]:
    return sorted(str(path.relative_to(folder)) for path in folder.rglob("*"))


def _still_whole(store: ProfileStore, profile_id: str, code: str, files: list[str]) -> None:
    assert _files(store.root / profile_id) == files
    assert profile_id in store.list_ids()
    store.secrets.delete(keys.key_name(profile_id))
    store.restore_key(profile_id, code)  # the recovery code still opens it
    with store.open(profile_id) as profile:
        assert profile.settings() is not None


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to delete an open file")
def test_a_profile_with_a_file_in_use_is_not_half_deleted(store: ProfileStore):
    """Windows won't delete a file another program has open. Deleting used to stop half-way:
    the recovery file gone, the database left, the profile still listed and its keys kept."""
    profile_id, code = store.create()
    folder = store.root / profile_id
    files = _files(folder)
    with (folder / "stealth.db").open("rb"), pytest.raises(ProfileError, match="in use"):
        store.delete(profile_id)
    _still_whole(store, profile_id, code, files)

    store.delete(profile_id)  # and once nothing is using it, it goes
    assert not folder.exists()
    assert profile_id not in store.list_ids()


def test_a_profile_that_cannot_be_moved_aside_is_left_whole(store: ProfileStore, monkeypatch):
    """The same on any computer: if the folder can't be taken away in one go, nothing goes."""
    profile_id, code = store.create()
    files = _files(store.root / profile_id)

    def refuse(self: Path, target: Path) -> Path:
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(Path, "rename", refuse)
    with pytest.raises(ProfileError, match="in use"):
        store.delete(profile_id)
    monkeypatch.undo()
    _still_whole(store, profile_id, code, files)


def test_a_profile_whose_folder_has_gone_can_still_be_deleted(store: ProfileStore):
    """Someone tidied the folder away by hand: the profile mustn't stay in the list for ever."""
    profile_id, _ = store.create()
    assert paths.remove_folder(store.root / profile_id)
    store.delete(profile_id)
    assert profile_id not in store.list_ids()
    assert store.secrets.get(keys.key_name(profile_id)) is None


def test_a_delete_that_stopped_half_way_is_finished_by_the_next_one(
    store: ProfileStore, monkeypatch
):
    profile_id, _ = store.create()
    real = store.secrets.delete

    def power_cut(name: str) -> None:
        raise RuntimeError("the computer went off")

    monkeypatch.setattr(store.secrets, "delete", power_cut)
    with pytest.raises(RuntimeError):
        store.delete(profile_id)
    monkeypatch.setattr(store.secrets, "delete", real)
    files = _files(store.root / f".deleting-{profile_id}")
    ProfileStore(store.secrets, home=store.home)  # starting Stealth again touches nothing...
    assert _files(store.root / f".deleting-{profile_id}") == files  # ...of a profile still listed

    store.delete(profile_id)
    assert profile_id not in store.list_ids()
    assert store.secrets.get(keys.key_name(profile_id)) is None
    assert list(store.root.iterdir()) == []


def test_files_that_would_not_go_are_deleted_the_next_time_stealth_starts(
    store: ProfileStore, monkeypatch
):
    """After the point of no return a file can still be held for a moment (a virus scanner,
    say). The person is told, and what's left goes the next time Stealth starts."""
    profile_id, _ = store.create()
    monkeypatch.setattr(paths, "remove_folder", lambda folder: False)
    with pytest.raises(ProfileError, match="couldn't be deleted"):
        store.delete(profile_id)
    monkeypatch.undo()
    assert profile_id not in store.list_ids()  # it is gone as far as Stealth is concerned
    assert store.secrets.get(keys.key_name(profile_id)) is None
    assert list(store.root.iterdir()) != []  # but its files are still on the disk

    ProfileStore(store.secrets, home=store.home)
    assert list(store.root.iterdir()) == []


def test_starting_stealth_leaves_every_listed_profile_alone(store: ProfileStore):
    profile_id, code = store.create()
    files = _files(store.root / profile_id)
    ProfileStore(store.secrets, home=store.home)
    _still_whole(store, profile_id, code, files)


def test_starting_stealth_clears_one_profiles_leftovers_and_leaves_the_others_whole(
    store: ProfileStore,
):
    kept, code = store.create()
    files = _files(store.root / kept)
    gone = store.root / ".deleting-0123456789ab"
    gone.mkdir()
    (gone / "stealth.db").write_bytes(b"left behind")
    ProfileStore(store.secrets, home=store.home)
    assert not gone.exists()
    _still_whole(store, kept, code, files)


# Files an earlier delete left behind, beside the same profile put back from a backup ------------


def _delete_leaving_files(store: ProfileStore, profile_id: str, monkeypatch) -> Path:
    """Delete a profile while something (a virus scanner, say) holds its files."""
    monkeypatch.setattr(paths, "remove_folder", lambda folder: False)
    with pytest.raises(ProfileError, match="couldn't be deleted"):
        store.delete(profile_id)
    monkeypatch.undo()
    left = store.root / f".deleting-{profile_id}"
    assert left.is_dir()
    return left


def _with_a_backup(store: ProfileStore, person: Person) -> tuple[str, str, bytes]:
    profile_id, code = store.create()
    with store.open(profile_id) as profile:
        profile.save_person(person)
        return profile_id, code, backup.seal(profile)


def test_putting_a_backup_back_clears_what_an_earlier_delete_left(
    store: ProfileStore, person: Person, monkeypatch
):
    profile_id, code, data = _with_a_backup(store, person)
    left = _delete_leaving_files(store, profile_id, monkeypatch)
    assert backup.open_backup(store, data, code) == profile_id
    assert not left.exists()
    with store.open(profile_id) as profile:
        assert profile.person().display_name == person.display_name


def test_a_profile_put_back_beside_leftovers_can_be_deleted(
    store: ProfileStore, person: Person, monkeypatch
):
    """The leftovers used to stay for ever, and every later delete failed renaming onto them,
    saying a file was in use when none was."""
    profile_id, code, data = _with_a_backup(store, person)
    left = _delete_leaving_files(store, profile_id, monkeypatch)
    # The backup is put back while the leftovers can't be cleared (still held).
    monkeypatch.setattr(paths, "remove_folder", lambda folder: False)
    backup.open_backup(store, data, code)
    monkeypatch.undo()
    assert left.is_dir() and (store.root / profile_id).is_dir()

    store.delete(profile_id)
    assert profile_id not in store.list_ids()
    assert list(store.root.iterdir()) == []


def test_starting_stealth_clears_leftovers_beside_a_profile_put_back(
    store: ProfileStore, person: Person, monkeypatch
):
    profile_id, code, data = _with_a_backup(store, person)
    left = _delete_leaving_files(store, profile_id, monkeypatch)
    monkeypatch.setattr(paths, "remove_folder", lambda folder: False)
    backup.open_backup(store, data, code)
    monkeypatch.undo()
    files = _files(store.root / profile_id)

    ProfileStore(store.secrets, home=store.home)
    assert not left.exists()
    _still_whole(store, profile_id, code, files)


def test_leftovers_that_still_wont_go_are_named_and_the_profile_is_left_whole(
    store: ProfileStore, person: Person, monkeypatch
):
    profile_id, code, data = _with_a_backup(store, person)
    left = _delete_leaving_files(store, profile_id, monkeypatch)
    monkeypatch.setattr(paths, "remove_folder", lambda folder: False)
    backup.open_backup(store, data, code)
    files = _files(store.root / profile_id)
    with pytest.raises(ProfileError, match="Nothing was deleted") as caught:
        store.delete(profile_id)
    monkeypatch.undo()
    assert "earlier" in caught.value.message
    assert str(left) in (caught.value.hint or "")
    _still_whole(store, profile_id, code, files)


# A delete that stops at any step --------------------------------------------------------------


def _secret_deletes_in_a_delete(store: ProfileStore) -> int:
    """How many things a delete removes from the password store."""
    profile_id, _ = store.create()
    real, calls = store.secrets.delete, []

    def counting(name: str) -> None:
        calls.append(name)
        real(name)

    store.secrets.delete = counting  # type: ignore[method-assign]
    try:
        store.delete(profile_id)
    finally:
        store.secrets.delete = real  # type: ignore[method-assign]
    return len(calls)


def _nothing_left(store: ProfileStore, profile_id: str) -> None:
    assert profile_id not in store.list_ids()
    assert [name for name in store.secrets._values if profile_id in name] == []  # type: ignore[attr-defined]
    assert list(store.root.iterdir()) == []


def test_a_delete_stopped_at_any_password_store_step_is_finished_by_the_next_one(
    store: ProfileStore, monkeypatch
):
    steps = _secret_deletes_in_a_delete(store)
    assert steps >= 4
    for stop_at in range(steps):
        profile_id, _ = store.create()
        store.secrets.set(f"mail-password:{profile_id}", "pw")
        store.secrets.set(f"hibp-api-key:{profile_id}", "key")
        real, seen = store.secrets.delete, []

        def power_cut(name: str, real=real, seen=seen, stop_at=stop_at) -> None:
            if len(seen) == stop_at:
                raise RuntimeError("the computer went off")
            seen.append(name)
            real(name)

        monkeypatch.setattr(store.secrets, "delete", power_cut)
        with pytest.raises(RuntimeError):
            store.delete(profile_id)
        monkeypatch.setattr(store.secrets, "delete", real)
        assert profile_id in store.list_ids()  # still listed, so the person can finish it

        ProfileStore(store.secrets, home=store.home)  # starting again guesses nothing
        assert (store.root / f".deleting-{profile_id}").is_dir()
        store.delete(profile_id)
        _nothing_left(store, profile_id)


def test_a_delete_stopped_while_writing_the_list_is_finished_by_the_next_one(
    store: ProfileStore, monkeypatch
):
    profile_id, _ = store.create()
    store.secrets.set(f"mail-password:{profile_id}", "pw")

    def power_cut(index: dict[str, object]) -> None:
        raise RuntimeError("the computer went off")

    monkeypatch.setattr(store, "_write_index", power_cut)
    with pytest.raises(RuntimeError):
        store.delete(profile_id)
    monkeypatch.undo()
    assert profile_id in store.list_ids()

    ProfileStore(store.secrets, home=store.home)
    assert (store.root / f".deleting-{profile_id}").is_dir()
    store.delete(profile_id)
    _nothing_left(store, profile_id)


# The list of profiles can't be read -----------------------------------------------------------


def test_starting_stealth_deletes_nothing_when_the_list_of_profiles_is_missing(
    store: ProfileStore,
):
    """No list isn't the same as an empty list: a folder is never removed on a guess."""
    profile_id, _ = store.create()
    aside = store.root / f".deleting-{profile_id}"
    (store.root / profile_id).rename(aside)
    files = _files(aside)
    store.index_path.unlink()
    ProfileStore(store.secrets, home=store.home)
    assert _files(aside) == files


@pytest.mark.parametrize(
    "text", ["[]", '{"active": null}', '{"profiles": 3, "active": null}', '"profiles"', "{oops"]
)
def test_starting_stealth_copes_with_a_list_of_profiles_it_cannot_read(
    store: ProfileStore, text: str
):
    profile_id, _ = store.create()
    aside = store.root / f".deleting-{profile_id}"
    (store.root / profile_id).rename(aside)
    files = _files(aside)
    store.index_path.write_text(text, encoding="utf-8")
    ProfileStore(store.secrets, home=store.home)  # doesn't fail, and deletes nothing
    assert _files(aside) == files


# Saying what really happened ------------------------------------------------------------------


def test_finishing_a_delete_never_puts_the_folder_back_first(store: ProfileStore, monkeypatch):
    """The first delete removed the key and stopped. The second used to move the folder back
    under its own name to read it, then aside again: stopped there (a scanner had a file open)
    it said "Nothing was deleted", with the key already gone, and the profile no longer read as
    half deleted. Now it is read where it lies."""
    profile_id, _ = store.create()
    real = store.secrets.delete

    def stop_after_the_key(name: str) -> None:
        real(name)
        if name == keys.key_name(profile_id):
            raise RuntimeError("the computer went off")

    with monkeypatch.context() as patch:
        patch.setattr(store.secrets, "delete", stop_after_the_key)
        with pytest.raises(RuntimeError):
            store.delete(profile_id)
    assert store.half_deleted(profile_id)

    def in_use(self: Path, target: Path) -> Path:
        raise PermissionError(5, "Access is denied")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", in_use)
        store.delete(profile_id)
    assert profile_id not in store.list_ids()
    assert list(store.root.iterdir()) == []


@pytest.mark.parametrize(
    "damaged",
    [
        "not json",
        '{"a": 1}',
        '["db-key"]',
        '["../other"]',
        '["' + "g" * 63 + ':"]',
        "[5, null]",
        "5",
        "null",
    ],
)
def test_a_damaged_list_of_mailbox_passwords_points_a_delete_at_nothing_else(
    store: ProfileStore, damaged: str
):
    """The list is only ever a list of this profile's own mailbox passwords, whatever is in it."""
    from stealth.profiles.store import listed_mailbox_secrets, mailbox_list_name

    profile_id, _ = store.create()
    other, _ = store.create()
    store.secrets.set(mailbox_list_name(profile_id), damaged)
    assert listed_mailbox_secrets(store.secrets, profile_id) == []
    before = {name for name in store.secrets._values if other in name}
    store.delete(profile_id)
    assert {name for name in store.secrets._values if other in name} == before
    assert [name for name in store.secrets._values if profile_id in name] == []


def test_a_delete_that_fails_for_another_reason_doesnt_blame_a_file_in_use(
    store: ProfileStore, monkeypatch
):
    profile_id, code = store.create()
    files = _files(store.root / profile_id)

    def refuse(self: Path, target: Path) -> Path:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "rename", refuse)
    with pytest.raises(ProfileError, match="Nothing was deleted") as caught:
        store.delete(profile_id)
    monkeypatch.undo()
    assert "in use" not in caught.value.message
    assert "No space left on device" in (caught.value.hint or "")
    _still_whole(store, profile_id, code, files)


# A key in the password store that isn't a key -------------------------------------------------


@pytest.mark.parametrize("stored", ["not a key", "abcd", ""])
def test_a_garbled_key_in_the_password_store_is_reported_as_a_key_that_doesnt_work(
    store: ProfileStore, stored: str
):
    profile_id, code = store.create()
    store.secrets.set(keys.key_name(profile_id), stored)
    with pytest.raises(DatabaseKeyError), store.open(profile_id):
        pass
    store.restore_key(profile_id, code)  # and the recovery code puts it right
    with store.open(profile_id) as profile:
        assert profile.settings() is not None


@pytest.mark.parametrize("stored", ["not a key", "abcd"])
def test_a_profile_with_a_garbled_key_can_still_be_deleted(store: ProfileStore, stored: str):
    profile_id, _ = store.create()
    store.secrets.set(keys.key_name(profile_id), stored)
    store.delete(profile_id)
    _nothing_left(store, profile_id)


def test_unknown_profile_errors(store: ProfileStore):
    with pytest.raises(ProfileError), store.open("missing"):
        pass
    with pytest.raises(ProfileError):
        store.set_active("missing")
    with pytest.raises(ProfileError):
        store.delete("missing")


def test_person_roundtrip_and_dob_off_by_default(profile, person):
    assert profile.person() == person
    assert profile.person().dob_opt_in is False


def test_person_required_before_use(store: ProfileStore):
    pid, _ = store.create()
    with store.open(pid) as p, pytest.raises(ProfileError):
        p.person()


def test_settings_defaults_and_overrides(profile):
    assert profile.settings().daily_send_limit == 40
    assert profile.settings().resend_days_people_search == 60
    assert profile.settings().resend_days_other == 90
    profile.save_settings(daily_send_limit=10, skip_brokers=["x"])
    assert profile.settings().daily_send_limit == 10
    assert profile.settings().skip_brokers == ["x"]
    with pytest.raises(ProfileError):
        profile.save_settings(nonsense=1)


def test_mail_password_goes_to_keychain_not_database(store: ProfileStore):
    pid, _ = store.create()
    with store.open(pid) as p:
        p.save_mail_account(MailAccount("smtp", "a@example.org"), password="hunter2")
        assert store.secrets.get(p.mail_secret_name) == "hunter2"
        columns = [r[1] for r in p.conn.execute("PRAGMA table_info(mail_account)")]
        assert not any("password" in c for c in columns)
        assert p.mail_account().address == "a@example.org"


def test_consent_is_recorded_and_audited(profile):
    profile.record_consent("Parent", given_by="Parent", method="in person")
    assert profile.consents()[0]["subject_name"] == "Parent"
    assert profile.conn.execute("SELECT type FROM event").fetchone()[0] == "consent_recorded"
