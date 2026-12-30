"""Separate requests, with synthetic messages and no external services."""

from dataclasses import replace
from email.message import EmailMessage
from unittest.mock import Mock

import pytest

from stealth import cycle, emails, senders
from stealth.cases import engine, waiting
from stealth.cases.state import Status, all_cases, get_case
from stealth.inbox import reread
from stealth.inbox.processor import process_inbox
from stealth.mail.base import IncomingMail
from stealth.profiles.models import PROVIDERS, provider_account
from tests.helpers import email_broker, registry
from tests.test_details_by_category import Recorder

ADDRESS = "sample@icloud.com"
OTHER = "other@yahoo.com"
BROKERS = registry(email_broker())


def reply(case):
    msg = EmailMessage()
    msg["Message-ID"] = "<answer@acme.example>"
    msg["From"], msg["To"] = case.contact, ADDRESS  # one of the person's own
    msg["Subject"] = f"Re: [Ref {case.ref}]"
    msg.set_content(
        "We have not found any data associated with the email address you sent this message "
        "from. We have not processed your request for the other email addresses you included. "
        "We must verify identity. We can only process requests for the email address the "
        "request was sent from. For digital identifiers please use our form."
    )
    return IncomingMail(msg.as_bytes())


def inbox(*messages):
    box = Mock()
    box.fetch_since.return_value = list(messages)
    return box


@pytest.fixture
def account():
    return provider_account(PROVIDERS["icloud"], ADDRESS, is_own_mailbox=True)


@pytest.fixture
def case(profile):
    profile.save_person(
        replace(profile.person(), emails=[profile.mail_account().address, ADDRESS, OTHER])
    )
    engine.send_requests(profile, BROKERS, Recorder(), sleep=lambda _: None)
    return all_cases(profile.conn)[0]


def test_secret(profile, account, case, caplog):
    from tests.test_emails import tables

    name = senders.secret_name(profile, ADDRESS.upper())
    assert ADDRESS not in name
    marker = "synthetic-marker-381"
    senders.connect(profile, account, marker)
    assert profile.secrets.get(name) == marker
    assert marker not in str(tables(profile.conn)) + caplog.text
    assert senders.connected(profile) == [account]
    profile.save_person(replace(profile.person(), emails=[profile.mail_account().address]))
    emails.sync(profile)
    assert not senders.connected(profile)
    assert profile.secrets.get(name) is None


def test_tasks_and_letter(profile, case, account, monkeypatch):
    pytest.importorskip("fastapi")
    from stealth_app import tasks

    process_inbox(profile, inbox(reply(case)), BROKERS)
    reread.reread(profile, live=True)
    assert get_case(profile.conn, case.id).status == Status.REPLIED
    profile.save_settings(autopilot=True)
    senders.connect(profile, account, "synthetic")
    (item,) = senders.wanted(profile)
    assert item.connected == [ADDRESS] and item.missing == [OTHER]
    (task,) = tasks.build(profile)
    assert task.button == "Connect it" and task.group == tasks.DECISION and not task.post
    # To the address on Your details, by its place there.
    assert task.href == f"/details#email-{profile.person().emails.index(OTHER) + 1}"
    senders.connect(
        profile, provider_account(PROVIDERS["yahoo"], OTHER, is_own_mailbox=True), "synthetic"
    )
    assert not tasks.build(profile)
    monkeypatch.setattr(
        engine, "load_registry", lambda: registry(replace(email_broker(), region="GLOBAL"))
    )
    msg = senders.message_for(profile, case, account)
    assert msg["From"] == ADDRESS and case.ref in msg["Subject"]
    body = msg.get_content()
    assert ADDRESS in body and "same request as reference " + case.ref in body
    assert OTHER not in body and profile.mail_account().address not in body
    assert profile.person().display_name in body
    assert "Address:" not in body and "Phone:" not in body


def test_cycle(profile, case, account):
    senders.connect(profile, account, "synthetic")
    mail = Recorder()
    extra = inbox(reply(case))

    def run(main):
        return cycle.run_cycle(
            profile,
            BROKERS,
            Recorder(),
            main,
            sleep=lambda _: None,
            mail_for=lambda p, a: (mail, extra),
        )

    profile.save_settings(autopilot=False)
    run(inbox())
    assert get_case(profile.conn, case.id).status == Status.REPLIED
    assert not profile.conn.execute("SELECT * FROM sender_request").fetchall()
    profile.save_settings(autopilot=True, daily_send_limit=1)
    assert run(inbox(reply(case))).email_followups_waiting == 1
    assert not mail.sent
    profile.save_settings(daily_send_limit=5)
    run(inbox())
    run(inbox())
    assert len(mail.sent) == 1
    after = get_case(profile.conn, case.id)
    assert after.status == Status.SENT and after.deadline_on == case.deadline_on
    assert after.round == case.round
    for kind in ("reply", "sender_request"):
        assert (
            profile.conn.execute("SELECT COUNT(*) FROM message WHERE kind = ?", (kind,)).fetchone()[
                0
            ]
            == 1
        )


def test_interrupted(profile, case, account, monkeypatch):
    process_inbox(profile, inbox(reply(case)), BROKERS)
    senders.connect(profile, account, "synthetic")
    mail = Recorder()
    senders.skip(profile, [(case.id, OTHER)])
    assert senders.queue(profile, [(case.id, ADDRESS)], actor="you") == 1
    monkeypatch.setattr(engine, "save_message", Mock(side_effect=RuntimeError))
    tried = senders.send_queued(profile, lambda _: mail, lambda _: None)
    assert tried == ([], [], 0)  # it isn't a failure: it may have gone, and the person is asked
    assert senders.send_queued(profile, lambda _: mail, lambda _: None) == ([], [], 0)
    assert len(mail.sent) == 1
    assert (
        profile.conn.execute(
            "SELECT state FROM sender_request WHERE address = ?", (ADDRESS,)
        ).fetchone()[0]
        == "sending"
    )


@pytest.mark.parametrize("refused", [False, True])
def test_a_send_that_may_have_gone_is_not_retried(profile, case, account, refused):
    from stealth.core.errors import MailConnectionError, MailSendError

    process_inbox(profile, inbox(reply(case)), BROKERS)
    senders.connect(profile, account, "synthetic")
    mail = Mock(wants_bcc=False)
    mail.send.side_effect = (MailSendError if refused else MailConnectionError)("Not sent")
    pairs = [(case.id, ADDRESS.upper())]
    assert senders.queue(profile, pairs, actor="you") == 1
    assert senders.send_queued(profile, lambda _: mail, lambda _: None) == (
        [],
        [case.broker_name] * refused,  # one that may have gone isn't called a failure
        int(refused),  # a clear "no" means it didn't go, so it is still to go
    )
    assert not senders.queue(profile, pairs, actor="you")
    senders.send_queued(profile, lambda _: mail, lambda _: None)
    assert mail.send.call_count == 1 + refused


def test_broken_mailbox_never_stops_the_check(profile, case, account):
    from stealth.core.errors import MailAuthError

    senders.connect(profile, account, "synthetic")
    process_inbox(profile, inbox(reply(case)), BROKERS)

    def broken(_profile, _account):
        raise MailAuthError("no")

    report = cycle.run_cycle(
        profile, BROKERS, Recorder(), inbox(), sleep=lambda _: None, mail_for=broken
    )
    assert report.extra_mailboxes_failed == 1
    assert not profile.conn.execute("SELECT * FROM sender_request").fetchall()


def test_only_sent_from_never_reads_as_nothing_held(profile, case):
    process_inbox(profile, inbox(reply(case)), BROKERS)
    reread.reread(profile, live=True)
    assert get_case(profile.conn, case.id).status == Status.REPLIED


def test_deleting_a_profile_leaves_no_mailbox_password_behind(store, profile, account, case):
    """ "Permanently remove a profile, its evidence and its keys" includes the app passwords of
    the extra mailboxes, which live in the computer's password store."""
    senders.connect(profile, account, "app-password")
    assert profile.secrets.get(senders.secret_name(profile, ADDRESS)) == "app-password"
    profile.conn.close()
    store.delete(profile.id)
    left = [name for name in store.secrets._values if profile.id in name]
    assert left == []


def test_a_delete_that_stopped_half_way_still_removes_the_mailbox_password(
    store, profile, account, case, monkeypatch
):
    """The password is filed under the address, which only the database knows: the delete that
    finishes the job has to be able to read it."""
    senders.connect(profile, account, "app-password")
    profile.conn.close()
    real = store.secrets.delete

    def power_cut(name: str) -> None:
        raise RuntimeError("the computer went off")

    monkeypatch.setattr(store.secrets, "delete", power_cut)
    with pytest.raises(RuntimeError):
        store.delete(profile.id)
    monkeypatch.setattr(store.secrets, "delete", real)

    store.delete(profile.id)
    left = [name for name in store.secrets._values if profile.id in name]
    assert left == []
    assert list(store.root.iterdir()) == []


def test_a_profile_that_cannot_be_opened_leaves_no_mailbox_password_behind(
    store, profile, account, case
):
    """The passwords are filed under each address, which only the database knows. A profile
    whose key is lost can't say, so the password store keeps its own list of where they are."""
    from stealth.profiles import keys

    senders.connect(profile, account, "app-password")
    profile.conn.close()
    store.secrets.set(keys.key_name(profile.id), "00" * 32)  # the wrong key: it won't open
    store.delete(profile.id)
    left = [name for name in store.secrets._values if profile.id in name]
    assert left == []


def test_disconnecting_a_mailbox_forgets_where_its_password_was(store, profile, account, case):
    senders.connect(profile, account, "app-password")
    senders.connect(profile, account, "a-newer-password")  # connecting again adds nothing
    assert profile.mailbox_secrets() == [senders.secret_name(profile, ADDRESS)]
    senders.disconnect(profile, ADDRESS)
    assert profile.mailbox_secrets() == []
    left = [name for name in store.secrets._values if "mail-password" in name and ":" in name]
    assert left == [profile.mail_secret_name]  # only the sending mailbox's own password


def test_a_mailbox_password_is_noted_before_it_is_kept(store, profile, account, case):
    """If Stealth stops between the two, the note points at a password that isn't there. The
    other way round, a password would be left that nothing knows about once the key is lost."""
    order = []
    real = store.secrets.set

    def watch(name: str, value: str) -> None:
        order.append(name)
        real(name, value)

    store.secrets.set = watch
    try:
        senders.connect(profile, account, "app-password")
    finally:
        del store.secrets.set
    assert order == [profile.mailbox_list_name, senders.secret_name(profile, ADDRESS)]


@pytest.mark.parametrize("stop_at", ["a password", "the list", "the key"])
def test_a_delete_stopped_among_the_mailbox_passwords_leaves_none_behind(
    store, profile, account, case, stop_at
):
    """The key is lost, so only the password store's list says where the passwords are: it
    goes after them, and the next delete finishes whatever the first left."""
    from stealth.profiles import keys

    senders.connect(profile, account, "app-password")
    profile.conn.close()
    store.secrets.set(keys.key_name(profile.id), "00" * 32)  # the wrong key: it won't open
    stops = {
        "a password": senders.secret_name(profile, ADDRESS),
        "the list": profile.mailbox_list_name,
        "the key": keys.key_name(profile.id),
    }
    real, gone = store.secrets.delete, []

    def power_cut(name: str) -> None:
        if name == stops[stop_at]:
            raise RuntimeError("the computer went off")
        gone.append(name)
        real(name)

    store.secrets.delete = power_cut
    try:
        with pytest.raises(RuntimeError):
            store.delete(profile.id)
    finally:
        del store.secrets.delete
    if stop_at != "a password":
        assert gone.index(stops["a password"]) == 0  # the passwords go before their list
    store.delete(profile.id)
    assert [name for name in store.secrets._values if profile.id in name] == []


def test_a_mailbox_connected_before_the_list_was_kept_still_loses_its_password(
    store, profile, account, case
):
    """Profiles made before the password store kept a list: the database still says."""
    senders.connect(profile, account, "app-password")
    store.secrets.delete(profile.mailbox_list_name)
    profile.conn.close()
    store.delete(profile.id)
    left = [name for name in store.secrets._values if profile.id in name]
    assert left == []


def test_a_profile_that_cannot_be_opened_can_still_be_deleted(store, profile):
    from stealth.profiles import keys

    profile.conn.close()
    store.secrets.set(keys.key_name(profile.id), "00" * 32)  # the wrong key: it won't open
    store.delete(profile.id)
    assert not (store.root / profile.id).exists()
    assert profile.id not in store.list_ids()


def test_no_separate_request_goes_while_they_are_asked_about_a_bounce(
    profile, case, account, monkeypatch
):
    process_inbox(profile, inbox(reply(case)), BROKERS)
    reread.reread(profile, live=True)
    senders.connect(profile, account, "synthetic")
    assert senders.queue(profile, [(case.id, ADDRESS)], actor="you") == 1
    mail, asked = Recorder(), [1]
    monkeypatch.setattr(waiting, "unsure_bounce", lambda *_a: asked[0])
    assert senders.send_queued(profile, lambda _: mail, lambda _: None) == (
        [],
        [],
        1,
    )  # still to go
    asked[0] = None  # they have answered
    assert senders.send_queued(profile, lambda _: mail, lambda _: None)[0] == [case.broker_name]
