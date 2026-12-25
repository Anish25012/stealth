"""Separate requests to companies that only act for the sending address."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from email.message import EmailMessage

from stealth import autopilot
from stealth.cases import deliveries, engine
from stealth.cases.state import Case, Status, all_cases, get_case, transition
from stealth.core import clock
from stealth.core.errors import ProfileError, StealthError
from stealth.core.watch import SEND_SECONDS, Watch
from stealth.db import events
from stealth.db.connection import one_step
from stealth.inbox import classifier
from stealth.inbox.responses import latest_reading
from stealth.mail import providers
from stealth.mail.base import Mailbox, Transport
from stealth.mail.smtp_imap import ImapMailbox, SmtpTransport
from stealth.profiles.models import MailAccount
from stealth.profiles.store import Profile


def secret_name(profile: Profile, address: str) -> str:
    return profile.mailbox_secret_name(address)


def open_mail(profile: Profile, account: MailAccount) -> tuple[Transport, Mailbox]:
    secret = profile.secrets.get(secret_name(profile, account.address))
    if not secret:
        raise ProfileError("Reconnect this mailbox in Your details.")
    return SmtpTransport(account, secret), ImapMailbox(account, secret)


def connected(profile: Profile) -> list[MailAccount]:
    return [
        MailAccount(**{k: row[k] for k in row.keys() if k != "added_at"})  # noqa: SIM118
        for row in profile.conn.execute("SELECT * FROM extra_mailbox ORDER BY rowid")
    ]


def check_address(profile: Profile, address: str) -> None:
    if address.lower() not in {a.lower() for a in profile.person().emails} or (
        address.lower() == engine._account(profile).address.lower()
    ):
        raise ProfileError("Choose another email address from Your details.")
    if providers.detect(address).kind != "password":
        raise ProfileError("Only iCloud and Yahoo can be connected as extra mailboxes.")


def connect(profile: Profile, account: MailAccount, password: str) -> None:
    with profile.conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        check_address(profile, account.address)
        if not account.is_own_mailbox or account.provider in {"gmail-oauth", "gmail-password"}:
            raise ProfileError("Choose your own iCloud or Yahoo mailbox.")
        if not password.strip():
            raise ProfileError("Enter the app password.")
        conn.execute(
            "INSERT OR REPLACE INTO extra_mailbox VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                account.address,
                account.provider,
                account.smtp_host,
                account.smtp_port,
                account.smtp_security,
                account.imap_host,
                account.imap_port,
                account.imap_security,
                account.username,
                clock.now().isoformat(),
            ),
        )
        profile.set_mailbox_password(account.address, password)


def disconnect(profile: Profile, address: str) -> None:
    with profile.conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM sender_request WHERE address = ? AND state = 'queued'", (address,)
        )
        conn.execute("DELETE FROM extra_mailbox WHERE address = ?", (address,))
        profile.forget_mailbox_password(address)


@dataclass(frozen=True)
class Wanted:
    case: Case
    addresses: list[str]
    connected: list[str]
    missing: list[str]


def _wanted(profile: Profile, case: Case) -> Wanted | None:
    if not case.contact or case.status not in {Status.REPLIED, Status.SENT, Status.EXTENDED}:
        return None
    reading = latest_reading(profile, case)
    if not (
        reading
        and reading.kind == classifier.SENDER_ONLY
        and reading.confident
        and reading.origin.counts
    ):
        return None
    first = profile.conn.execute(
        "SELECT sender FROM message WHERE case_id = ? AND direction = 'out' "
        "AND kind = 'request' ORDER BY id LIMIT 1",
        (case.id,),
    ).fetchone()
    if not first or not first["sender"]:
        return None
    excluded = {first["sender"].lower()}
    excluded.update(
        row["address"].lower()
        for row in profile.conn.execute(
            "SELECT address FROM sender_request WHERE case_id = ? AND state != 'queued'", (case.id,)
        )
    )
    addresses = [a for a in profile.person().emails if a.lower() not in excluded]
    if not addresses:
        return None
    available = {a.address.lower() for a in connected(profile)}
    return Wanted(
        case,
        addresses,
        [a for a in addresses if a.lower() in available],
        [a for a in addresses if a.lower() not in available],
    )


def wanted(profile: Profile) -> list[Wanted]:
    return [item for case in all_cases(profile.conn) if (item := _wanted(profile, case))]


Pairs = Iterable[tuple[int, str]]


def _choose(profile: Profile, pairs: Pairs, state: str, actor: str) -> int:
    """Queue or skip exactly these (case, address) pairs, and only where still needed."""
    chosen: dict[int, set[str]] = {}
    for case_id, address in pairs:
        chosen.setdefault(case_id, set()).add(address.strip().lower())
    conn = profile.conn
    count = 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for item in wanted(profile):
            changed = []
            for address in item.connected if state == "queued" else item.addresses:
                if address.lower() not in chosen.get(item.case.id, ()):
                    continue
                cursor = conn.execute(
                    "INSERT INTO sender_request (case_id, address, state, queued_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(case_id, address) DO UPDATE SET state = 'skipped' "
                    "WHERE excluded.state = 'skipped' AND sender_request.state = 'queued'",
                    (item.case.id, address, state, clock.now().isoformat()),
                )
                if cursor.rowcount:
                    changed.append(address)
            if changed:
                count += 1
                events.append(
                    conn,
                    f"sender_request_{state}",
                    case_id=item.case.id,
                    actor=actor,
                    addresses=changed,
                )
    return count


def queue(profile: Profile, pairs: Pairs, *, actor: str) -> int:
    return _choose(profile, pairs, "queued", actor)


def skip(profile: Profile, pairs: Pairs) -> None:
    _choose(profile, pairs, "skipped", "you")


def message_for(profile: Profile, case: Case, account: MailAccount) -> EmailMessage:
    assert case.contact
    law = engine.jurisdiction_of(profile)
    message = engine.request_message(
        replace(profile.person(), emails=[account.address]),
        account,
        law,
        contact=case.contact,
        tier=case.tier,
        ref=case.ref,
        today=clock.local_date(law.tz),
        details=engine.details_for(profile, case),
        listing=case.custom_url,
    )
    message.set_content(
        "You told me you can only act on a request sent from the address it concerns, "
        "so I am sending this one from this address. "
        f"It is the same request as reference {case.ref}.\n\n" + str(message.get_content())
    )
    return message


def send_queued(
    profile: Profile,
    open_transport: Callable[[MailAccount], Transport],
    sleep: engine.Sleep,
    watch: Watch | None = None,
) -> tuple[list[str], list[str], int]:
    watch = watch or Watch(sleep)
    conn = profile.conn
    sent: list[str] = []
    failed: list[str] = []
    law = engine.jurisdiction_of(profile)
    pending = "SELECT case_id, address FROM sender_request WHERE state = 'queued' ORDER BY rowid"

    def ready(case: Case, address: str) -> bool:
        item = _wanted(profile, case)
        return bool(
            item
            and address.lower() in {a.lower() for a in item.connected}
            and engine.sent_today(profile, law) < profile.settings().daily_send_limit
        )

    listed = conn.execute(pending).fetchall()
    for number, (case_id, address) in enumerate(listed):
        settings = profile.settings()
        delay = settings.send_delay_seconds
        watch.progress(number, len(listed), delay + SEND_SECONDS)
        room = engine.sent_today(profile, law) < settings.daily_send_limit
        if not watch.next_email(delay, room=room):
            break
        with one_step(conn):
            case = get_case(conn, case_id)
            if not ready(case, address):
                continue
            account = next(a for a in connected(profile) if a.address.lower() == address.lower())
            try:
                message, transport = message_for(profile, case, account), open_transport(account)
            except StealthError:
                failed.append(case.broker_name)
                continue
            # Saved before it goes: if Stealth stops before the record that it went, it stays
            # "sending", which means it may have gone, and it is never sent again by itself.
            if not conn.execute(
                "UPDATE sender_request SET state = 'sending', sent_at = ? "
                "WHERE case_id = ? AND address = ? AND state = 'queued'",
                (clock.now().isoformat(), case_id, address),
            ).rowcount:
                continue
        watch.sent()

        def record(case: Case = case, address: str = address) -> None:
            went(profile, case, address)

        try:
            engine._deliver(
                profile,
                case,
                message,
                "sender_request",
                transport,
                account,
                record=record,
            )
        except StealthError:
            failed.append(case.broker_name)
            continue
        sent.append(case.broker_name)
    return sent, failed, len(conn.execute(pending).fetchall())


def went(profile: Profile, case: Case, address: str, *, actor: str = "stealth") -> None:
    """A request from another of the person's addresses has gone: the company has a new letter
    to answer, so a reply waiting to be read no longer is."""
    conn = profile.conn
    conn.execute(
        "UPDATE sender_request SET state = 'sent', sent_at = ? "
        "WHERE case_id = ? AND address = ? AND state IN ('sending', 'queued')",
        (clock.now().isoformat(), case.id, address),
    )
    events.append(conn, "sender_request_sent", case_id=case.id, actor=actor, address=address)
    now = get_case(conn, case.id)
    if now.status is Status.REPLIED and now.round == case.round:
        reason = "wrote again from your other address"
        transition(conn, now, Status.SENT, actor=actor, reason=reason)
        if actor != "you":
            autopilot.record(profile, now, "response", reason)


def unsure(profile: Profile) -> list[tuple[Case, str]]:
    """Requests that were being sent when Stealth stopped, or that the mail server never
    answered about: they may have gone, so they are never sent again by themselves."""
    since = (clock.now() - deliveries.UNSURE_AFTER).isoformat()
    rows = profile.conn.execute(
        "SELECT case_id, address FROM sender_request WHERE state = 'sending' AND sent_at <= ? "
        "ORDER BY rowid",
        (since,),
    ).fetchall()
    return [(get_case(profile.conn, r["case_id"]), r["address"]) for r in rows]


def retry(profile: Profile, case: Case, address: str) -> bool:
    """The person's decision to send again a request that may or may not have gone."""
    with one_step(profile.conn):
        taken = profile.conn.execute(
            "UPDATE sender_request SET state = 'queued', sent_at = NULL "
            "WHERE case_id = ? AND address = ? AND state = 'sending'",
            (case.id, address),
        )
        if taken.rowcount:
            events.append(
                profile.conn,
                "sender_request_queued",
                case_id=case.id,
                actor="you",
                addresses=[address],
            )
        return bool(taken.rowcount)
