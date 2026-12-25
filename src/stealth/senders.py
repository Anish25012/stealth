"""Separate requests to companies that only act for the sending address."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from email.message import EmailMessage

from stealth import autopilot
from stealth.cases import engine
from stealth.cases.state import Case, Status, all_cases, get_case, transition
from stealth.core import clock
from stealth.core.errors import ProfileError, StealthError
from stealth.core.watch import SEND_SECONDS, Watch
from stealth.db import events
from stealth.inbox import classifier
from stealth.inbox.responses import LatestReplies, Reading, latest_reading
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


def _may_want(case: Case) -> bool:
    return bool(case.contact) and case.status in {Status.REPLIED, Status.SENT, Status.EXTENDED}


def _sender_only(reading: Reading | None) -> bool:
    return bool(
        reading and reading.kind == classifier.SENDER_ONLY and reading.confident and reading.proven
    )


def _wanted(profile: Profile, case: Case) -> Wanted | None:
    if not _may_want(case) or not _sender_only(latest_reading(profile, case)):
        return None
    first = profile.conn.execute(
        "SELECT sender FROM message WHERE case_id = ? AND direction = 'out' "
        "AND kind = 'request' ORDER BY id LIMIT 1",
        (case.id,),
    ).fetchone()
    asked = profile.conn.execute(
        "SELECT address FROM sender_request WHERE case_id = ? AND state != 'queued'", (case.id,)
    )
    return _left(
        case,
        first["sender"] if first else None,
        {row["address"].lower() for row in asked},
        profile.person().emails,
        {a.address.lower() for a in connected(profile)},
    )


def _left(
    case: Case, sender: str | None, asked: set[str], emails: list[str], available: set[str]
) -> Wanted | None:
    """What is still to be asked, given who sent the first letter, the addresses written from
    since, the person's addresses and the ones with a mailbox connected."""
    if not sender:
        return None
    addresses = [a for a in emails if a.lower() not in {sender.lower(), *asked}]
    if not addresses:
        return None
    return Wanted(
        case,
        addresses,
        [a for a in addresses if a.lower() in available],
        [a for a in addresses if a.lower() not in available],
    )


def wanted(
    profile: Profile, cases: list[Case] | None = None, replies: LatestReplies | None = None
) -> list[Wanted]:
    """`_wanted` for every case, with the same few queries however many there are. A caller that
    already has the cases and their latest replies can pass them."""
    cases = all_cases(profile.conn) if cases is None else cases
    replies = LatestReplies(profile) if replies is None else replies
    chosen = [case for case in cases if _may_want(case) and _sender_only(replies.reading(case))]
    if not chosen:
        return []
    conn = profile.conn
    first = {
        row["case_id"]: row["sender"]
        for row in conn.execute(
            "SELECT case_id, sender FROM message WHERE id IN (SELECT min(id) FROM message "
            "WHERE direction = 'out' AND kind = 'request' GROUP BY case_id)"
        )
    }
    asked: dict[int, set[str]] = {}
    for row in conn.execute("SELECT case_id, address FROM sender_request WHERE state != 'queued'"):
        asked.setdefault(row["case_id"], set()).add(row["address"].lower())
    emails = profile.person().emails
    available = {a.address.lower() for a in connected(profile)}
    return [
        item
        for case in chosen
        if (item := _left(case, first.get(case.id), asked.get(case.id, set()), emails, available))
    ]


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
    attempted = False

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
        wait = attempted and engine.sent_today(profile, law) < settings.daily_send_limit
        if not watch.step(delay if wait else None):
            break
        attempted = attempted and not wait
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not ready(get_case(conn, case_id), address):
                continue
            if not conn.execute(
                "UPDATE sender_request SET state = 'sending', sent_at = ? "
                "WHERE case_id = ? AND address = ? AND state = 'queued'",
                (clock.now().isoformat(), case_id, address),
            ).rowcount:
                continue
            # Commit before delivery. Only undo the claim inside the locked recheck.
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            pair = (case_id, address)
            conn.execute(
                "UPDATE sender_request SET state = 'queued', sent_at = NULL "
                "WHERE case_id = ? AND address = ?",
                pair,
            )
            case = get_case(conn, case_id)
            if not ready(case, address):
                continue
            account = next(a for a in connected(profile) if a.address.lower() == address.lower())
            conn.execute(
                "UPDATE sender_request SET state = 'sending', sent_at = ? "
                "WHERE case_id = ? AND address = ?",
                (clock.now().isoformat(), *pair),
            )
            attempted = True
            try:
                message = message_for(profile, case, account)
                engine._deliver(
                    profile, case, message, "sender_request", open_transport(account), account
                )
            except StealthError:
                failed.append(case.broker_name)
                continue
            conn.execute(
                "UPDATE sender_request SET state = 'sent', sent_at = ? "
                "WHERE case_id = ? AND address = ?",
                (clock.now().isoformat(), *pair),
            )
            events.append(conn, "sender_request_sent", case_id=case.id, address=address)
            sent.append(case.broker_name)
        if case.status is Status.REPLIED:
            reason = "wrote again from your other address"
            transition(conn, case, Status.SENT, reason=reason)
            autopilot.record(profile, case, "response", reason)
    return sent, failed, len(conn.execute(pending).fetchall())
