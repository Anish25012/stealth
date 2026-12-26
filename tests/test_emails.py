"""Extra addresses, using only recorded mail and throwaway profiles."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from stealth import cycle, emails, unsure
from stealth.cases import engine
from stealth.cases.state import Status, all_cases, get_case
from stealth.core import clock
from stealth.core.errors import MailSendError, ProfileError
from stealth.db import connection, events
from stealth.profiles.details import changed_person
from tests.helpers import email_broker, registry
from tests.test_details_by_category import Recorder

OLD = "old.address@example.org"
NEW = "extra@example.test"
MORE = "second@example.test"


@pytest.fixture
def mail():
    clock.set_time(datetime(2026, 1, 15, 12, tzinfo=UTC))
    return Recorder()


def tables(conn):
    return {
        name: [tuple(row) for row in conn.execute(f'SELECT * FROM "{name}"')]
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def test_upgrade(store, person, monkeypatch):
    migrations = connection.available_migrations()
    with monkeypatch.context() as patch:
        patch.setattr(
            connection, "available_migrations", lambda: [m for m in migrations if m[0] < 10]
        )
        store.create()
        with store.open() as old:
            old.save_person(person)
            before = tables(old.conn)
    with store.open() as upgraded:
        after = tables(upgraded.conn)
        assert after.keys() >= {"email_check", "email_followup", "extra_mailbox", "sender_request"}
        assert {name: after[name] for name in before} == before


def test_check(profile, mail, caplog, monkeypatch):
    monkeypatch.setattr(emails.secrets, "randbelow", lambda _: 82947)
    mail.wants_bcc = True
    mail.send = Mock(wraps=mail.send)
    emails.start_check(profile, OLD.upper(), mail)
    (message,) = mail.sent
    mail.send.assert_called_once_with(message, bcc=None)
    assert message["From"] == profile.mail_account().address
    assert message["To"] == OLD and message["Bcc"] is None
    assert message["Subject"] == "Your Stealth code"
    code = message.get_content().splitlines()[0]
    assert code == "082947"
    assert emails.statuses(profile) == [
        emails.EmailStatus(profile.person().emails[0], "mailbox", False),
        emails.EmailStatus(OLD, "unverified", True),
    ]
    assert code not in repr(tables(profile.conn))
    assert emails.confirm(profile, OLD, "082 947")
    assert not emails.confirm(profile, OLD, code)
    assert emails.statuses(profile)[1] == emails.EmailStatus(OLD, "verified", False)
    assert code not in repr(tables(profile.conn))
    assert code not in caplog.text
    assert not list(profile.evidence.rglob("*"))
    assert events.verify_chain(profile.conn)


def test_invalid_targets(profile, mail):
    for address in (NEW, profile.mail_account().address.upper()):
        with pytest.raises(ProfileError):
            emails.start_check(profile, address, mail)
    profile.conn.execute("DELETE FROM mail_account")
    with pytest.raises(ProfileError):
        emails.start_check(profile, OLD, mail)
    assert not mail.sent


def test_wrong_and_expired(profile, mail):
    emails.start_check(profile, OLD, mail)
    code = mail.sent[-1].get_content().splitlines()[0]
    for i in range(5):
        assert not emails.confirm(profile, OLD, "wrong")
        assert emails.statuses(profile)[1].code_pending == (i < 4)
    assert not emails.confirm(profile, OLD, code)
    clock.advance(timedelta(minutes=1))
    emails.start_check(profile, OLD, mail)
    clock.advance(timedelta(minutes=30))
    assert not emails.statuses(profile)[1].code_pending
    assert not emails.confirm(profile, OLD, mail.sent[-1].get_content().splitlines()[0])


def test_rolling_limits(profile, mail):
    now = clock.now()

    def send(seconds):
        emails.start_check(profile, OLD, mail, now=now + timedelta(seconds=seconds))

    send(0)
    assert emails.confirm(profile, OLD, mail.sent[0].get_content().splitlines()[0])
    with pytest.raises(ProfileError):
        send(59)
    for offset in (60, 120, 180, 300):
        send(offset)
    with pytest.raises(ProfileError):
        send(86399)
    send(86400)
    send(86460)
    send(86520)
    send(86580)
    with pytest.raises(ProfileError):
        send(86640)


def test_failed_replacement(profile, mail, monkeypatch):
    emails.start_check(profile, OLD, mail)
    clock.advance(timedelta(minutes=1))
    monkeypatch.setattr(mail, "send", Mock(side_effect=MailSendError("failed")))
    with pytest.raises(MailSendError):
        emails.start_check(profile, OLD, mail)
    assert not emails.statuses(profile)[1].code_pending
    assert not emails.confirm(profile, OLD, mail.sent[0].get_content().splitlines()[0])


@pytest.fixture
def cases(profile, mail):
    brokers = registry(email_broker(), email_broker("zed"))
    engine.send_requests(profile, brokers, mail, sleep=lambda _: None)
    mail.sent.clear()
    person = profile.person()
    updated = changed_person(
        person,
        name=None,
        other_names=None,
        addresses=None,
        phones=None,
        emails=[*person.emails, OLD.upper(), " " + NEW, MORE],
        clear=[],
    )
    assert updated.emails == [*person.emails, NEW, MORE]
    profile.save_person(replace(updated, date_of_birth="1980-01-02", dob_opt_in=True))
    emails.sync(profile)
    return all_cases(profile.conn)


def test_statuses_and_evidence(profile, cases):
    case, other = cases
    conn = profile.conn
    conn.execute("UPDATE cases SET method = 'form' WHERE id = ?", (other.id,))
    for status in Status:
        conn.execute("UPDATE cases SET status = ? WHERE id = ?", (status, case.id))
        if status in (
            Status.SENT,
            Status.EXTENDED,
            Status.REPLIED,
            Status.COMPLAINT_SENT,
            Status.ESCALATED,
        ):
            assert emails.missing(profile) == [
                emails.Missing(replace(case, status=status), [NEW, MORE])
            ]
        else:
            assert not emails.missing(profile)
        assert bool(emails.settled_without(profile)) == (status in (Status.REMOVED, Status.NO_DATA))
    conn.execute("UPDATE cases SET status = 'sent'")
    conn.execute("UPDATE message SET kind = 'response' WHERE case_id = ?", (case.id,))
    assert not emails.missing(profile)


def test_one_letter_and_never_twice(profile, mail, cases):
    case, other = cases
    ids = [case.id, other.id]
    assert emails.queue(profile, ids, actor="you") == 2
    assert emails.queue(profile, ids, actor="you") == 0
    emails.skip(profile, [other.id])
    assert emails.queued(profile) == emails.missing(profile) == [emails.Missing(case, [NEW, MORE])]
    assert emails.send_queued(profile, mail, Mock()) == ([case.broker_name], [], 0)
    assert emails.queue(profile, ids, actor="you") == 0
    assert emails.send_queued(profile, mail, Mock()) == ([], [], 0)
    (message,) = mail.sent
    assert message["To"] == case.contact
    body = message.get_content()
    assert [line for line in body.splitlines() if line.startswith("Email:")] == [
        f"Email: {NEW}",
        f"Email: {MORE}",
    ]
    assert case.ref in body and profile.person().display_name in body
    for value in [OLD, profile.person().emails[0], "900123", "Example Road", "1980", "deadline"]:
        assert value not in body
    assert get_case(profile.conn, case.id) == case
    assert events.verify_chain(profile.conn)
    assert (
        profile.conn.execute("SELECT count(*) FROM message WHERE kind='extra_email'").fetchone()[0]
        == 1
    )


def test_limit_and_live_cycle(profile, mail, cases):
    first, second = cases
    profile.save_settings(daily_send_limit=3, autopilot=False)
    emails.queue(profile, [first.id, second.id], actor="you")
    delay = Mock()
    assert emails.send_queued(profile, mail, delay) == ([first.broker_name], [], 1)
    delay.assert_not_called()
    clock.advance(timedelta(days=1))
    cycle.preview_cycle(profile, {})
    assert len(emails.queued(profile)) == 1
    inbox = Mock()
    inbox.fetch_since.return_value = []
    report = cycle.run_cycle(profile, {}, mail, inbox, sleep=delay)
    assert report.email_followups == [second.broker_name]
    assert not emails.queued(profile)
    assert len(mail.sent) == 2


def test_one_that_may_have_gone_ends_the_run(profile, mail, cases):
    first, second = cases
    emails.queue(profile, [first.id, second.id], actor="you")
    delay = Mock()
    mail.send = Mock(side_effect=[OSError("the line dropped"), None, None])
    # The one that may have gone is no failure, and it ends the run: the line may be down.
    assert emails.send_queued(profile, mail, delay) == ([], [], 1)
    assert emails.send_queued(profile, mail, delay) == ([second.broker_name], [], 0)
    # A send that failed partway may have left: it isn't queued again, only the person can.
    assert emails.queued(profile) == []
    assert emails.unsure(profile) == []  # only just now: it may still be on its way
    assert unsure.find(profile) == []
    clock.set_time(clock.now() + timedelta(minutes=3))
    assert emails.unsure(profile) == [emails.Missing(first, [NEW, MORE])]
    assert emails.send_queued(profile, mail, delay) == ([], [], 0)
    assert mail.send.call_count == 2
    [in_doubt] = unsure.find(profile)
    assert unsure.send_again(profile, in_doubt)
    assert emails.send_queued(profile, mail, delay) == ([first.broker_name], [], 0)
    assert emails.unsure(profile) == []


def test_a_follow_up_the_server_refused_goes_at_the_next_check(profile, mail, cases):
    first, _second = cases
    emails.queue(profile, [first.id], actor="you")
    mail.send = Mock(side_effect=[MailSendError("refused"), None])
    assert emails.send_queued(profile, mail, Mock()) == ([], [first.broker_name], 1)
    assert emails.unsure(profile, on_the_way=True) == []
    assert emails.send_queued(profile, mail, Mock()) == ([first.broker_name], [], 0)


def test_an_earlier_uncertain_address_is_left_alone_by_a_later_send(profile, mail, cases):
    first, _second = cases
    emails.queue(profile, [first.id], actor="you")
    profile.conn.execute(
        "UPDATE email_followup SET state = 'sending' WHERE case_id = ? AND address = ?",
        (first.id, NEW),
    )
    mail.send = Mock(side_effect=OSError("the line dropped"))
    emails.send_queued(profile, mail, Mock())
    states = dict(
        profile.conn.execute(
            "SELECT address, state FROM email_followup WHERE case_id = ?", (first.id,)
        ).fetchall()
    )
    assert states == {NEW: "sending", MORE: "sending"}  # neither went back to the queue
    mail.send = Mock()
    profile.conn.execute(
        "UPDATE email_followup SET state = 'queued' WHERE case_id = ? AND address = ?",
        (first.id, MORE),
    )
    emails.send_queued(profile, mail, Mock())
    states = dict(
        profile.conn.execute(
            "SELECT address, state FROM email_followup WHERE case_id = ?", (first.id,)
        ).fetchall()
    )
    assert states == {NEW: "sending", MORE: "sent"}  # the uncertain one isn't marked sent


def test_unreadable_letters_keep_the_approval_and_send_nothing(profile, mail, cases):
    first, _second = cases
    emails.queue(profile, [first.id], actor="you")
    row = profile.conn.execute(
        "SELECT path FROM message WHERE case_id = ? AND direction = 'out'", (first.id,)
    ).fetchone()
    stored = profile.folder / row["path"]
    kept = stored.read_bytes()
    stored.unlink()
    assert emails.send_queued(profile, mail, Mock())[:2] == ([], [])
    assert [item.case.id for item in emails.queued(profile)] == [first.id]
    stored.write_bytes(kept)
    assert emails.send_queued(profile, mail, Mock())[0] == [first.broker_name]


def test_sync_and_recheck(profile, mail, cases):
    first, second = cases
    emails.queue(profile, [first.id, second.id], actor="you")
    person = profile.person()
    profile.save_person(replace(person, emails=person.emails[:-1]))
    emails.sync(profile)
    assert [m.addresses for m in emails.queued(profile)] == [[NEW], [NEW]]
    engine.confirm(profile, first.broker_id, "removed")
    message = emails.message_for(profile, second, [NEW.upper()])
    engine._deliver(profile, second, message, "response", mail, profile.mail_account())
    assert emails.send_queued(profile, mail, Mock()) == ([], [], 0)
    assert len(mail.sent) == 1
    assert not emails.queued(profile)
    assert emails.settled_without(profile) == [
        emails.Missing(get_case(profile.conn, first.id), [NEW])
    ]


@pytest.mark.parametrize("country", ["GB", "FR", "CH", "CA", "AU", "US-CA"])
def test_letters(profile, cases, country):
    case = cases[0]
    profile.save_person(replace(profile.person(), country=country))
    profile.save_mail_account(replace(profile.mail_account(), is_own_mailbox=False))
    profile.conn.execute(
        "INSERT INTO message (case_id,direction,kind,rfc_message_id,occurred_at,"
        "path,sha256,classification) "
        "VALUES (?, 'in','reply','<thread@example.test>',?,'unused','unused','{}')",
        (case.id, clock.now().isoformat()),
    )
    message = emails.message_for(profile, case, [NEW])
    assert message["In-Reply-To"] == message["References"] == "<thread@example.test>"
    assert message["Subject"].startswith("Re: ") and case.ref in message["Subject"]
    body = message.get_content()
    assert "on behalf of Test Person" in body
    assert NEW in body and MORE not in body
    assert "my request of 15 January 2026" in body


def test_sent_history_survives_removal_and_readding(profile, mail, cases):
    case = cases[0]
    emails.queue(profile, [case.id], actor="you")
    emails.send_queued(profile, mail, Mock())
    person = profile.person()
    profile.save_person(replace(person, emails=person.emails[:-2]))
    emails.sync(profile)
    profile.save_person(person)
    emails.sync(profile)
    # Without the extra letter's evidence, the delivery record still prevents a repeat.
    profile.conn.execute("DELETE FROM message WHERE kind = 'extra_email'")
    assert emails.queue(profile, [case.id], actor="you") == 0
    assert emails.send_queued(profile, mail, Mock()) == ([], [], 0)
    assert len(mail.sent) == 1


def test_a_later_addition_requires_separate_approval(profile, mail, cases):
    case = cases[0]
    person = profile.person()
    profile.save_person(replace(person, emails=person.emails[:-1]))
    emails.queue(profile, [case.id], actor="you")
    profile.save_person(person)
    emails.sync(profile)
    emails.send_queued(profile, mail, Mock())
    assert MORE not in mail.sent[0].get_content()
    assert emails.missing(profile)[0] == emails.Missing(case, [MORE])


def test_a_letter_on_file_is_read_once_however_often_the_page_is_shown(profile, cases, monkeypatch):
    """Your details asks which letters name which address each time it is shown."""
    emails.forget()
    read = []
    real = emails.email.message_from_bytes

    def counted(data, **kwargs):
        read.append(len(data))
        return real(data, **kwargs)

    monkeypatch.setattr(emails.email, "message_from_bytes", counted)
    first = emails.missing(profile)
    once = len(read)
    assert first and once
    assert emails.missing(profile) == first and len(read) == once
    # A letter that changes is read again, and one that is gone still means "can't tell".
    row = profile.conn.execute("SELECT path FROM message WHERE direction = 'out'").fetchone()
    path = profile.folder / row["path"]
    path.write_bytes(path.read_bytes() + b"\r\nP.S. " + MORE.encode() + b"\r\n")
    assert emails.missing(profile) != first and len(read) == once + 1
    path.unlink()
    assert len(emails.missing(profile)) < len(first)
    emails.forget()
    assert emails._NAMES == {}
