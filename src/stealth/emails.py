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
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from functools import partial
from pathlib import Path

from stealth.cases import deliveries, engine
from stealth.cases import waiting as in_question
from stealth.cases.fence import keep_to
from stealth.cases.state import Case, Status, all_cases, get_case, get_cases
from stealth.core import clock
from stealth.core.errors import MailSendError, MayHaveGoneError, ProfileError, StealthError
from stealth.core.watch import SEND_SECONDS, Stopped, Watch
from stealth.db import events
from stealth.db.connection import one_step, patient
from stealth.inbox.responses import latest_reading
from stealth.mail.base import (
    DIDNT_GO,
    Transport,
    compose,
    get_ready,
    hand_over,
    let_go,
    thread_under,
)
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
    from stealth import senders

    current = {a.lower() for a in profile.person().emails}
    main = profile.mail_account()
    for account in senders.connected(profile):
        if account.address.lower() not in current or (
            main and main.address.lower() == account.address.lower()
        ):
            senders.disconnect(profile, account.address)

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
) -> bool:
    """Send a code to an address, to show that it's the person's. False if nobody can say
    whether the email went."""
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
    code = f"{secrets.randbelow(1_000_000):06d}"
    salt = secrets.token_hex(16)
    letter = Letter(
        "Your Stealth code",
        f"{code}\n\nIt works for 30 minutes.\n"
        "Enter it in Stealth to confirm this address is yours.\n"
        "If you didn't ask for this, ignore this email: nothing happens.\n",
    )
    message = compose(letter, account.address, address)
    with one_step(conn):
        times = [*_recent(profile, address, now), now]
        mark_added(profile, [address])
        _clear(profile, address)
        # Counted before it goes: a send that may or may not have arrived still uses the limit.
        conn.execute("INSERT INTO email_code_send VALUES (?, ?)", (address, now.isoformat()))
    certain = True
    try:
        get_ready(transport)
        hand_over(transport, message)
    except DIDNT_GO:
        # Never echo a provider's message body.
        raise MailSendError("Stealth couldn't send your code. Please try again.") from None
    except MayHaveGoneError:
        certain = False  # it may arrive, so the code in it has to work
    finally:
        let_go(transport)
    with patient(conn), one_step(conn):
        newest = conn.execute(
            "SELECT MAX(sent_at) FROM email_code_send WHERE address = ?", (address,)
        ).fetchone()[0]
        if newest != now.isoformat():
            return certain  # this one took so long that a newer code was asked for: that one counts
        conn.execute(
            "UPDATE email_check SET code_hash = ?, code_salt = ?, code_sent_at = ?, "
            "sends_window_start = ?, sends_in_window = ? WHERE address = ?",
            (_digest(salt, code), salt, now.isoformat(), times[0].isoformat(), len(times), address),
        )
        events.append(conn, "email_code_sent", address=address)
    return certain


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
    # Of one that is being sent, or may have gone: when, and the email itself.
    at: datetime | None = field(default=None, compare=False)
    raw: bytes | None = field(default=None, compare=False)


_OPEN = {Status.SENT, Status.EXTENDED, Status.REPLIED, Status.COMPLAINT_SENT, Status.ESCALATED}
_SETTLED = {Status.REMOVED, Status.NO_DATA}
_OVER = {*_SETTLED, Status.CANT_FIND, Status.SKIPPED, Status.BOUNCED, Status.REFUSED}


def _told(profile: Profile, case: Case, addresses: list[str]) -> set[str] | None:
    """Which of these addresses (lower-cased) the letters already sent to this company name.
    None when a stored letter can't be read, so there's no telling."""
    rows = profile.conn.execute(
        "SELECT path FROM message WHERE case_id = ? AND direction = 'out'", (case.id,)
    )
    return _named(profile, [row["path"] for row in rows], addresses)


# Which of some addresses a letter on file names. A letter never changes once it is written, so
# a page needn't read every letter again each time it is shown: the answer is kept, under the
# file's size and time in case one ever does change. Only the answer is kept, never the letter.
_NAMES: dict[tuple[str, int, int, tuple[str, ...]], frozenset[str] | None] = {}
NAMES_KEPT = 5_000


def forget() -> None:
    """Drop what is kept about letters on file, as when a person is deleted."""
    _NAMES.clear()


def _names(path: Path, wanted: tuple[str, ...]) -> frozenset[str] | None:
    """Which of `wanted` (lower-cased) this letter names; None if it can't be read."""
    try:
        if not path.is_file():
            return None
        about = path.stat()
    except OSError:
        return None
    key = (str(path), about.st_mtime_ns, about.st_size, wanted)
    try:
        return _NAMES[key]
    except KeyError:
        letter = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
        body = letter.get_body(preferencelist=("plain",))
        found = None
        if body is not None:
            text = str(body.get_content()).lower()
            # Don't mistake ann@example.test for joann@example.test.
            found = frozenset(
                a
                for a in wanted
                if re.search(r"(?<![\w.+%-])" + re.escape(a) + r"(?![\w-]|\.\w)", text)
            )
        if len(_NAMES) >= NAMES_KEPT:
            _NAMES.clear()
        _NAMES[key] = found
        return found


def _named(profile: Profile, letters: list[str], addresses: list[str]) -> set[str] | None:
    found: set[str] = set()
    wanted = tuple(sorted({a.lower() for a in addresses}))
    for letter_path in letters:
        named = _names(profile.folder / letter_path, wanted)
        if named is None:
            return None
        found |= named
    return found


def _can_tell(case: Case, states: set[Status]) -> bool:
    return bool(
        case.status in states and case.method != "form" and case.contact and case.last_request_on
    )


def _missing(profile: Profile, case: Case, states: set[Status], addresses: list[str]) -> list[str]:
    if not _can_tell(case, states):
        return []
    requests = profile.conn.execute(
        "SELECT 1 FROM message WHERE case_id = ? AND direction = 'out' AND kind = 'request'",
        (case.id,),
    ).fetchone()
    if not requests:
        return []
    excluded = {
        r["address"].lower()
        for r in profile.conn.execute(
            "SELECT address FROM email_followup WHERE case_id = ? "
            "AND state IN ('sending', 'sent', 'skipped')",
            (case.id,),
        )
    }
    told = _told(profile, case, addresses)
    if told is None:
        return []  # Without the letters we cannot tell what they already have.
    return [a for a in addresses if a.lower() not in excluded | told]


def _find(profile: Profile, states: set[Status]) -> list[Missing]:
    """`_missing` for every case, with the same few queries however many there are."""
    conn, addresses = profile.conn, profile.person().emails
    cases = [case for case in all_cases(conn) if _can_tell(case, states)]
    letters: dict[int, list[str]] = {}
    requested: set[int] = set()
    for row in conn.execute("SELECT case_id, kind, path FROM message WHERE direction = 'out'"):
        letters.setdefault(row["case_id"], []).append(row["path"])
        if row["kind"] == "request":
            requested.add(row["case_id"])
    excluded: dict[int, set[str]] = {}
    for row in conn.execute(
        "SELECT case_id, address FROM email_followup WHERE state IN ('sending', 'sent', 'skipped')"
    ):
        excluded.setdefault(row["case_id"], set()).add(row["address"].lower())
    result = []
    for case in cases:
        if case.id not in requested:
            continue
        left = [a for a in addresses if a.lower() not in excluded.get(case.id, ())]
        if not left:
            continue  # nothing to ask about, so their letters needn't be read
        told = _named(profile, letters[case.id], left)
        if told is not None and (found := [a for a in left if a.lower() not in told]):
            result.append(Missing(case, found))
    return result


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


def unsure(profile: Profile, *, on_the_way: bool = False) -> list[Missing]:
    """Follow-ups that were being sent when Stealth stopped, or that the mail server never
    answered about: they may or may not have gone, so they are never sent again by themselves.
    Or, `on_the_way`, those being sent right now. One for each email, which can tell a company of
    several addresses."""
    found: dict[tuple[int, str | None], Missing] = {}
    rows = profile.conn.execute(
        "SELECT case_id, address, sent_at, raw FROM email_followup WHERE state = 'sending' "
        "ORDER BY rowid"
    ).fetchall()
    cases = get_cases(profile.conn, (row["case_id"] for row in rows))
    for row in rows:
        started = datetime.fromisoformat(row["sent_at"]) if row["sent_at"] else None
        if deliveries.in_doubt(started) is on_the_way:
            continue
        key = (row["case_id"], row["sent_at"])
        if key not in found:
            found[key] = Missing(cases[key[0]], [], started, row["raw"])
        found[key].addresses.append(row["address"])
    return sorted(found.values(), key=lambda item: item.case.broker_name)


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
    thread_under(message, reading.rfc_message_id if reading else None)
    return message


def put_back(profile: Profile, case: Case, addresses: list[str]) -> None:
    """It didn't go, or the person has said to send it again."""
    for address in addresses:
        profile.conn.execute(
            "UPDATE email_followup SET state = 'queued', sent_at = NULL, raw = NULL "
            "WHERE case_id = ? AND address = ? AND state = 'sending'",
            (case.id, address),
        )


def went(profile: Profile, case: Case, addresses: list[str], *, actor: str = "stealth") -> None:
    """A company has been told of these addresses. If the person had meanwhile said to send it
    again, there is no need to now."""
    for address in addresses:
        profile.conn.execute(
            "UPDATE email_followup SET state = 'sent', raw = NULL, sent_at = COALESCE(sent_at, ?) "
            "WHERE case_id = ? AND address = ? AND state IN ('sending', 'queued')",
            (clock.now().isoformat(), case.id, address),
        )
    events.append(
        profile.conn, "email_followup_sent", case_id=case.id, actor=actor, addresses=addresses
    )


def _take(profile: Profile, case: Case, addresses: list[str], message: EmailMessage) -> None:
    """Note that this email is about to go, and keep it until that is settled."""
    for address in addresses:
        profile.conn.execute(
            "UPDATE email_followup SET state = 'sending', sent_at = ?, raw = ? "
            "WHERE case_id = ? AND address = ? AND state = 'queued'",
            (clock.now().isoformat(), message.as_bytes(), case.id, address),
        )


def _ready(profile: Profile, case_id: int) -> tuple[Case, list[str]]:
    """The case as it is now and the approved addresses that can go to it now. Approvals are
    dropped for good only when the address has left the person's details, the company has
    plainly been told, or the case is over; a paused case (say, they asked for ID) or one whose
    letters can't be read keeps them."""
    conn = profile.conn
    case = get_case(conn, case_id)
    current = {a.lower() for a in profile.person().emails}
    approved = _approved(profile, case)
    told = _told(profile, case, approved)
    for address in approved:
        gone = address.lower() not in current
        if gone or case.status in _OVER or (told is not None and address.lower() in told):
            conn.execute(
                "DELETE FROM email_followup WHERE case_id = ? AND address = ? AND state = 'queued'",
                (case.id, address),
            )
    return case, _missing(profile, case, _OPEN, _approved(profile, case))


def send_queued(
    profile: Profile, transport: Transport, sleep: engine.Sleep, watch: Watch | None = None
) -> tuple[list[str], list[str], int]:
    """Send what the person has approved. Returns the companies told, those the mail server
    turned away (they stay in the queue), and how many are still waiting. One that may have
    gone is in none of them (`unsure`), and ends the run: whatever is wrong with the line would
    only make the same question of every other company."""
    watch = watch or Watch(sleep)
    conn = profile.conn
    sent: list[str] = []
    failed: list[str] = []
    waiting = queued(profile)
    if not waiting:
        return sent, failed, 0
    settings = profile.settings()
    jurisdiction = engine.jurisdiction_of(profile)

    def room() -> bool:
        # One that was turned away uses one of the day's places too.
        used = engine.sent_today(profile, jurisdiction) + len(failed)
        return used < settings.daily_send_limit

    delay = settings.send_delay_seconds
    for number, item in enumerate(waiting):
        watch.progress(number, len(waiting), delay + SEND_SECONDS)
        if not watch.next_email(delay, room=room()):
            break
        try:
            get_ready(transport)
            with one_step(conn):
                case, addresses = _ready(profile, item.case.id)
                if in_question.unsure_bounce(conn, case) is not None:
                    continue  # nothing goes to them until the person has answered
                if not addresses or not room():
                    continue
                message = message_for(profile, case, addresses)
                # Marked before it goes and saved at once: if Stealth stops between the send and
                # the record of it, the follow-up is left as "may have gone" and never sent again
                # unless the person says so.
                _take(profile, case, addresses, message)
            watch.sent()
            engine._deliver(
                profile,
                case,
                message,
                "extra_email",
                transport,
                engine._account(profile),
                record=partial(went, profile, case, addresses),
                put_back=partial(put_back, profile, case, addresses),
                may_go=watch.carry_on,
            )
        except Stopped:
            raise
        except deliveries.CalledOffError:
            break
        except MayHaveGoneError:
            watch.in_doubt = True
            break
        except StealthError:
            failed.append(item.case.broker_name)
            continue
        except Exception as exc:
            keep_to(exc, "a note about another address couldn't be written")
            failed.append(item.case.broker_name)
            continue
        finally:
            let_go(transport)
        sent.append(item.case.broker_name)
    return sent, failed, len(queued(profile))
