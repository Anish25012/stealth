"""Emails Stealth can't get hold of, however often it tries: one the mail provider never hands
over, or one an antivirus won't let it keep.

While an email is unread, no company can be said not to have answered, so one of these would
stop every chase and complaint for good. It is tried at three checks, on three different days (so
that three quick clicks on "Check now" during one bad moment don't count as three). Then it is
set aside: it no longer counts as unread, and the person is asked to look at it themselves. If
it says which company it's about, that company is left alone until they have."""

from __future__ import annotations

import email.utils
import hashlib
from dataclasses import dataclass
from datetime import date

from stealth.cases.engine import jurisdiction_of
from stealth.core import clock
from stealth.db.connection import Connection, one_step
from stealth.inbox import parsing
from stealth.profiles.store import Profile
from stealth.templates.render import format_date

TRIES = 3
MANY = 5  # failing together, with nothing else read: the mailbox or the computer is at fault


@dataclass(frozen=True)
class Failed:
    """An email that something went wrong with in this check, and what is known of it."""

    name: str
    case_id: int | None = None
    sender: str = ""
    dated: str = ""


def failed(name: str, raw: bytes, case_id: int | None) -> Failed:
    """`name`: the mailbox's lasting name for it, if it has one."""
    name = name or hashlib.sha256(raw).hexdigest()
    try:
        dated = email.utils.parsedate_to_datetime(parsing.top_header(raw, "Date"))
        day = dated.date().isoformat()
    except Exception:  # none, or none anybody can make out
        day = ""
    return Failed(name, case_id, parsing.top_sender(raw), day)


def names(conn: Connection) -> set[str]:
    return {row["name"] for row in conn.execute("SELECT name FROM stuck_mail")}


def passed_by(conn: Connection) -> set[str]:
    """The names of the emails that have been set aside."""
    rows = conn.execute("SELECT name FROM stuck_mail WHERE set_aside_at IS NOT NULL")
    return {row["name"] for row in rows}


def gone(conn: Connection, box: str, still_there: set[str]) -> None:
    """Forget the emails that are no longer in this mailbox. One with no lasting name can't be
    told from the rest, so it stays until the person says they have looked."""
    old = [n for n in names(conn) if n.startswith(f"{box}|") and n not in still_there]
    with one_step(conn):
        conn.executemany("DELETE FROM stuck_mail WHERE name = ?", [(n,) for n in old])


def dealt_with(conn: Connection, name: str, raw: bytes) -> None:
    """This one could be read after all."""
    digest = hashlib.sha256(raw).hexdigest()
    conn.execute("DELETE FROM stuck_mail WHERE name IN (?, ?)", (name, digest))


def count(profile: Profile, box: str, found: list[Failed], read: int) -> tuple[int, int]:
    """Count this check against each of them. Returns how many will be tried again, and how many
    have now been set aside. `read`: the emails nothing went wrong with."""
    conn = profile.conn
    aside = passed_by(conn)
    found = [each for each in found if each.name not in aside]
    if len(found) >= MANY and not read:
        return len(found), 0
    now, today = clock.now().isoformat(), clock.local_date(jurisdiction_of(profile).tz).isoformat()
    with one_step(conn):
        conn.executemany(
            "INSERT INTO stuck_mail (name, mailbox, case_id, sender, dated, first_tried, "
            "last_tried) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (name) DO UPDATE SET "
            "tries = tries + (last_tried != excluded.last_tried), "
            "last_tried = excluded.last_tried, "
            "case_id = coalesce(excluded.case_id, case_id), "
            "sender = coalesce(nullif(excluded.sender, ''), sender), "
            "dated = coalesce(nullif(excluded.dated, ''), dated)",
            [(e.name, box, e.case_id, e.sender, e.dated, today, today) for e in found],
        )
        conn.execute(
            "UPDATE stuck_mail SET set_aside_at = ? WHERE set_aside_at IS NULL AND tries >= ?",
            (now, TRIES),
        )
    new = len({each.name for each in found} & passed_by(conn))
    return len(found) - new, new


# What the person is asked ----------------------------------------------------------------------


@dataclass(frozen=True)
class ToLookAt:
    """Emails in one mailbox for the person to look at: those about one company, or about none
    that Stealth knows of."""

    ids: tuple[int, ...]
    mailbox: str
    case_id: int | None
    each: tuple[str, ...]  # what is known of each, in words

    def said(self, company: str = "") -> str:
        """What they are asked to do."""
        n = len(self.ids)
        what = "one email" if n == 1 else f"{n} emails"
        if company:
            what += f" that may be from {company}"
        known = f" It {self.each[0]}." if n == 1 else ""
        them = "it" if n == 1 else "them"
        return (
            f"Stealth couldn't read {what}.{known} Open your mailbox, {self.mailbox}, and look for "
            f"{them} yourself."
        )


def to_look_at(profile: Profile) -> list[ToLookAt]:
    rows = profile.conn.execute(
        "SELECT * FROM stuck_mail WHERE set_aside_at IS NOT NULL AND looked_at IS NULL ORDER BY id"
    ).fetchall()
    groups: dict[tuple[str, int | None], list[tuple[int, str]]] = {}
    for row in rows:
        known = (
            f"is dated {format_date(date.fromisoformat(row['dated']))}"
            if row["dated"]
            else f"came by {format_date(date.fromisoformat(row['first_tried']))}"
        )
        if row["sender"]:
            known += f" and says it is from {row['sender']}"
        groups.setdefault((row["mailbox"], row["case_id"]), []).append((row["id"], known))
    return [
        ToLookAt(tuple(i for i, _ in found), mailbox, case_id, tuple(k for _, k in found))
        for (mailbox, case_id), found in groups.items()
    ]


def looked(profile: Profile, ids: list[int]) -> None:
    """The person has looked at these, so who they were from needn't be kept."""
    with one_step(profile.conn):
        profile.conn.executemany(
            "UPDATE stuck_mail SET looked_at = ?, sender = '', dated = '', case_id = NULL "
            "WHERE id = ? AND set_aside_at IS NOT NULL AND looked_at IS NULL",
            [(clock.now().isoformat(), number) for number in ids],
        )


def companies(profile: Profile) -> set[int]:
    """The cases that an email nobody has looked at yet says it's about."""
    return {found.case_id for found in to_look_at(profile) if found.case_id is not None}
