"""Check extra addresses and tell companies about them only with the person's approval."""

from __future__ import annotations

import email
import email.policy
import hashlib
import hmac
import math
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage

from stealth.cases import engine
from stealth.cases.state import Case, Status, all_cases, get_case
from stealth.core import clock
from stealth.core.errors import MailSendError, ProfileError, StealthError
from stealth.db import events
from stealth.inbox.responses import latest_reading
from stealth.mail.base import Transport, compose
from stealth.profiles.store import Profile
from stealth.templates.render import Letter, format_date, identity_context, render

LIFETIME = timedelta(minutes=30)


@dataclass(frozen=True)
class EmailStatus:
    address: str
    state: str  # mailbox, verified or unverified
    code_pending: bool


def statuses(profile: Profile) -> list[EmailStatus]:
    account = profile.mail_account()
    result = []
    for address in profile.person().emails:
        if account and address.lower() == account.address.lower():
            result.append(EmailStatus(address, "mailbox", False))
            continue
        row = profile.conn.execute(
            "SELECT verified_at, code_sent_at FROM email_check WHERE address = ?", (address,)
        ).fetchone()
        state = "verified" if row and row["verified_at"] else "unverified"
        sent = row and row["code_sent_at"]
        pending = bool(sent and clock.now() < datetime.fromisoformat(sent) + LIFETIME)
        result.append(EmailStatus(address, state, pending))
    return result


def mark_added(profile: Profile, addresses: Iterable[str]) -> None:
    added = clock.now().isoformat()
    profile.conn.executemany(
        "INSERT OR IGNORE INTO email_check (address, added_at) VALUES (?, ?)",
        [(address, added) for address in addresses],
    )


def sync(profile: Profile) -> None:
    with profile.conn:
        profile.conn.execute("BEGIN IMMEDIATE")
        mark_added(profile, profile.person().emails)
        profile.conn.execute(
            "DELETE FROM email_check WHERE address NOT IN "
            "(SELECT value FROM identifier WHERE kind = 'email')"
        )
        profile.conn.execute(
            "DELETE FROM email_followup WHERE state = 'queued' AND address NOT IN "
            "(SELECT address FROM email_check)"
        )


def _clear(profile: Profile, address: str) -> None:
    profile.conn.execute(
        "UPDATE email_check SET code_hash = NULL, code_salt = NULL, code_sent_at = NULL, "
        "code_tries = 0 WHERE address = ?",
        (address,),
    )


def _digest(salt: str, code: str) -> str:
    return hashlib.sha256(bytes.fromhex(salt) + code.encode()).hexdigest()


def _recent(profile: Profile, address: str, now: datetime) -> list[datetime]:
    profile.conn.execute(
        "DELETE FROM email_code_send WHERE sent_at <= ?", ((now - timedelta(days=1)).isoformat(),)
    )
    times = [
        datetime.fromisoformat(r["sent_at"])
        for r in profile.conn.execute(
            "SELECT sent_at FROM email_code_send WHERE address = ? ORDER BY sent_at", (address,)
        )
    ]
    if times:
        retry = times[-1] + timedelta(seconds=60)
        if len(times) >= 5:
            retry = max(retry, times[0] + timedelta(days=1))
        if retry > now:
            seconds = math.ceil((retry - now).total_seconds())
            if seconds <= 60:
                raise ProfileError(
                    f"Please try again in {seconds} second{'s' if seconds != 1 else ''}."
                )
            if seconds <= 3600:
                raise ProfileError(f"Please try again in {math.ceil(seconds / 60)} minutes.")
            raise ProfileError(f"Please try again in {math.ceil(seconds / 3600)} hours.")
    return times


def start_check(
    profile: Profile, address: str, transport: Transport, *, now: datetime | None = None
) -> None:
    account = engine._account(profile)
    current = {a.lower(): a for a in profile.person().emails}
    if address.lower() not in current:
        raise ProfileError("Add this email address to your profile first.")
    address = current[address.lower()]
    if address.lower() == account.address.lower():
        raise ProfileError("Your connected mailbox needs no code.")
    try:
        Address(addr_spec=address)  # Reject a list of recipients or a malformed header.
    except (HeaderParseError, ValueError):
        raise ProfileError("Check this email address in your profile.") from None
    now = (now or clock.now()).astimezone(UTC)
    conn = profile.conn
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        times = _recent(profile, address, now)
        mark_added(profile, [address])
        _clear(profile, address)
        code = f"{secrets.randbelow(1_000_000):06d}"
        salt = secrets.token_hex(16)
        letter = Letter(
            "Your Stealth code",
            f"{code}\n\nIt works for 30 minutes.\n"
            "Enter it in Stealth to confirm this address is yours.\n"
            "If you didn't ask for this, ignore this email: nothing happens.\n",
        )
        message = compose(letter, account.address, address)
        # Counted before it goes: a send that may or may not have arrived still uses the limit.
        times.append(now)
        conn.execute("INSERT INTO email_code_send VALUES (?, ?)", (address, now.isoformat()))
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            transport.send(message)
        except Exception:
            # Commit the invalidation even on failure. Never echo a provider's message body.
            conn.commit()
            raise MailSendError("Stealth couldn't send your code. Please try again.") from None
        else:
            conn.execute(
                "UPDATE email_check SET code_hash = ?, code_salt = ?, code_sent_at = ?, "
                "sends_window_start = ?, sends_in_window = ? WHERE address = ?",
                (
                    _digest(salt, code),
                    salt,
                    now.isoformat(),
                    times[0].isoformat(),
                    len(times),
                    address,
                ),
            )
            events.append(conn, "email_code_sent", address=address)


def confirm(profile: Profile, address: str, code: str, *, now: datetime | None = None) -> bool:
    now = now or clock.now()
    conn = profile.conn
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM email_check WHERE address = ? AND code_hash IS NOT NULL", (address,)
        ).fetchone()
        current = {a.lower() for a in profile.person().emails}
        if not row or address.strip().lower() not in current:
            return False
        if now >= datetime.fromisoformat(row["code_sent_at"]) + LIFETIME:
            _clear(profile, address)
            return False
        if not hmac.compare_digest(
            row["code_hash"], _digest(row["code_salt"], code.replace(" ", ""))
        ):
            if row["code_tries"] >= 4:
                _clear(profile, address)
            else:
                conn.execute(
                    "UPDATE email_check SET code_tries = code_tries + 1 WHERE address = ?",
                    (address,),
                )
            return False
        _clear(profile, address)
        conn.execute(
            "UPDATE email_check SET verified_at = ? WHERE address = ?", (now.isoformat(), address)
        )
        events.append(conn, "email_verified", address=address)
        return True


@dataclass(frozen=True)
class Missing:
    case: Case
    addresses: list[str]


_OPEN = {Status.SENT, Status.EXTENDED, Status.REPLIED, Status.COMPLAINT_SENT, Status.ESCALATED}
_SETTLED = {Status.REMOVED, Status.NO_DATA}
_OVER = {*_SETTLED, Status.SKIPPED, Status.BOUNCED, Status.REFUSED}


def _missing(profile: Profile, case: Case, states: set[Status], addresses: list[str]) -> list[str]:
    if (
        case.status not in states
        or case.method == "form"
        or not case.contact
        or not case.last_request_on
    ):
        return []
    rows = profile.conn.execute(
        "SELECT kind, path FROM message WHERE case_id = ? AND direction = 'out'", (case.id,)
    ).fetchall()
    if not any(r["kind"] == "request" for r in rows):
        return []
    excluded = {
        r["address"].lower()
        for r in profile.conn.execute(
            "SELECT address FROM email_followup WHERE case_id = ? "
            "AND state IN ('sending', 'sent', 'skipped')",
            (case.id,),
        )
    }
    remaining = [a for a in addresses if a.lower() not in excluded]
    for row in rows:
        if not remaining:
            break
        path = profile.folder / row["path"]
        if not path.is_file():
            return []  # Without evidence we cannot tell what they already have.
        letter = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
        body = letter.get_body(preferencelist=("plain",))
        if body is None:
            return []
        text = str(body.get_content()).lower()
        # Don't mistake ann@example.test for joann@example.test.
        remaining = [
            a
            for a in remaining
            if not re.search(r"(?<![\w.+%-])" + re.escape(a.lower()) + r"(?![\w-]|\.\w)", text)
        ]
    return remaining


def _find(profile: Profile, states: set[Status]) -> list[Missing]:
    addresses = profile.person().emails
    return [
        Missing(case, found)
        for case in all_cases(profile.conn)
        if (found := _missing(profile, case, states, addresses))
    ]


def missing(profile: Profile) -> list[Missing]:
    return _find(profile, _OPEN)


def settled_without(profile: Profile) -> list[Missing]:
    return _find(profile, _SETTLED)


Pairs = Iterable[tuple[int, str]]


def _choose(profile: Profile, pairs: Pairs, state: str, actor: str) -> int:
    """Queue or skip exactly these (case, address) pairs, and only where still missing."""
    wanted: dict[int, set[str]] = {}
    for case_id, address in pairs:
        wanted.setdefault(case_id, set()).add(address.strip().lower())
    conn = profile.conn
    count = 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for item in missing(profile):
            changed = []
            for address in item.addresses:
                if address.lower() not in wanted.get(item.case.id, ()):
                    continue
                cursor = conn.execute(
                    "INSERT INTO email_followup (case_id, address, state, queued_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(case_id, address) DO UPDATE SET state = 'skipped' "
                    "WHERE excluded.state = 'skipped' AND email_followup.state = 'queued'",
                    (item.case.id, address, state, clock.now().isoformat()),
                )
                if cursor.rowcount:
                    changed.append(address)
            if changed:
                count += 1
                events.append(
                    conn,
                    f"email_followup_{state}",
                    case_id=item.case.id,
                    actor=actor,
                    addresses=changed,
                )
    return count


def _all_pairs(profile: Profile, case_ids: Iterable[int]) -> list[tuple[int, str]]:
    chosen = set(case_ids)
    return [(i.case.id, a) for i in missing(profile) if i.case.id in chosen for a in i.addresses]


def queue(profile: Profile, case_ids: Iterable[int], *, actor: str) -> int:
    """Approve a follow-up for every address these cases are missing right now."""
    return _choose(profile, _all_pairs(profile, case_ids), "queued", actor)


def queue_pairs(profile: Profile, pairs: Pairs, *, actor: str) -> int:
    """Approve exactly the (case, address) pairs the person was shown."""
    return _choose(profile, pairs, "queued", actor)


def skip(profile: Profile, case_ids: Iterable[int]) -> None:
    _choose(profile, _all_pairs(profile, case_ids), "skipped", "you")


def skip_pairs(profile: Profile, pairs: Pairs) -> None:
    _choose(profile, pairs, "skipped", "you")


def unsure(profile: Profile) -> list[Missing]:
    """Follow-ups that were being sent when Stealth stopped: they may or may not have gone, so
    they are never sent again by themselves."""
    by_case: dict[int, list[str]] = {}
    for row in profile.conn.execute(
        "SELECT case_id, address FROM email_followup WHERE state = 'sending' ORDER BY rowid"
    ):
        by_case.setdefault(row["case_id"], []).append(row["address"])
    return [
        Missing(case, by_case[case.id]) for case in all_cases(profile.conn) if case.id in by_case
    ]


def _approved(profile: Profile, case: Case) -> list[str]:
    rows = profile.conn.execute(
        "SELECT address FROM email_followup WHERE case_id = ? AND state = 'queued' ORDER BY rowid",
        (case.id,),
    )
    return [r["address"] for r in rows]


def queued(profile: Profile) -> list[Missing]:
    by_case: dict[int, list[str]] = {}
    for row in profile.conn.execute(
        "SELECT case_id, address FROM email_followup WHERE state = 'queued' ORDER BY rowid"
    ):
        by_case.setdefault(row["case_id"], []).append(row["address"])
    if not by_case:
        return []
    return [
        Missing(case, by_case[case.id]) for case in all_cases(profile.conn) if case.id in by_case
    ]


def message_for(profile: Profile, case: Case, addresses: list[str]) -> EmailMessage:
    account = engine._account(profile)
    assert case.contact and case.last_request_on
    letter = render(
        engine.jurisdiction_of(profile),
        "extra_email",
        ref=case.ref,
        request_date=format_date(case.last_request_on),
        new_emails=addresses,
        **identity_context(
            profile.person(),
            account,
            extended=case.tier == "extended",
            details=frozenset({"name", "email"}),
        ),
    )
    message = compose(letter, account.address, case.contact)
    reading = latest_reading(profile, case)
    if reading and reading.rfc_message_id and reading.rfc_message_id.startswith("<"):
        message["In-Reply-To"] = reading.rfc_message_id
        message["References"] = reading.rfc_message_id
    return message


def send_queued(
    profile: Profile, transport: Transport, sleep: engine.Sleep
) -> tuple[list[str], list[str], int]:
    conn = profile.conn
    sent: list[str] = []
    failed: list[str] = []
    waiting = queued(profile)
    if not waiting:
        return sent, failed, 0
    settings = profile.settings()
    jurisdiction = engine.jurisdiction_of(profile)
    attempted = False
    for item in waiting:
        if attempted and engine.sent_today(profile, jurisdiction) < settings.daily_send_limit:
            sleep(settings.send_delay_seconds)
            attempted = False
        with conn:
            # Serialise the final check and delivery across overlapping live cycles.
            conn.execute("BEGIN IMMEDIATE")
            case = get_case(conn, item.case.id)
            current = {a.lower() for a in profile.person().emails}
            approved = _approved(profile, case)
            # Still to tell, whatever the case is doing right now.
            untold = _missing(
                profile, case, set(Status), [a for a in approved if a.lower() in current]
            )
            for address in approved:
                # Dropped for good only when the address has gone, they've been told, or the
                # case is over. A case that's paused (say, they asked for ID) keeps its approval.
                if address not in untold or case.status in _OVER:
                    conn.execute(
                        "DELETE FROM email_followup WHERE case_id = ? AND address = ? "
                        "AND state = 'queued'",
                        (case.id, address),
                    )
            addresses = untold if case.status in _OPEN else []
            if (
                not addresses
                or engine.sent_today(profile, jurisdiction) >= settings.daily_send_limit
            ):
                continue
            try:
                message = message_for(profile, case, addresses)
            except StealthError:
                failed.append(case.broker_name)
                continue
            # Marked before it goes and saved at once: if Stealth stops between the send and
            # the record of it, the follow-up is left as "may have gone" and never sent again.
            conn.execute(
                "UPDATE email_followup SET state = 'sending', sent_at = ? "
                "WHERE case_id = ? AND state = 'queued'",
                (clock.now().isoformat(), case.id),
            )
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            attempted = True
            try:
                engine._deliver(
                    profile, case, message, "extra_email", transport, engine._account(profile)
                )
            except StealthError:
                conn.execute(
                    "UPDATE email_followup SET state = 'queued', sent_at = NULL "
                    "WHERE case_id = ? AND state = 'sending'",
                    (case.id,),
                )
                failed.append(case.broker_name)
                continue
            conn.execute(
                "UPDATE email_followup SET state = 'sent', sent_at = ? "
                "WHERE case_id = ? AND state = 'sending'",
                (clock.now().isoformat(), case.id),
            )
            events.append(conn, "email_followup_sent", case_id=case.id, addresses=addresses)
            sent.append(case.broker_name)
    return sent, failed, len(queued(profile))
