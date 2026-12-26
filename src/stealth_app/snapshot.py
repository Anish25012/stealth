"""One look at a profile: whatever a page needs to know, read once and shared by the whole page.

A page asks the same things many times over: who the person is, every company, what each last
reply said. The page itself asks, then the sidebar's count asks again. A `Snapshot` is the open
profile with a memory. Each thing is read the first time it's wanted and kept until the page is
drawn, so the number of questions put to the database doesn't grow with the number of companies.

It lives as long as the request it was made for, reads through that request's own connection and
holds nothing open. If anything is written through that connection, it forgets what it held.
Work that must see changes made elsewhere while it runs (a job, a change made under the lock)
uses the plain profile, never this.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any, TypeVar

from stealth import unsure
from stealth.cases import waiting
from stealth.cases.engine import jurisdiction_of
from stealth.cases.state import Case, Status, all_cases
from stealth.core import clock
from stealth.core.jurisdictions import Jurisdiction
from stealth.inbox.responses import LatestReplies
from stealth.profiles.models import MailAccount, Person, Settings
from stealth.profiles.store import Profile

T = TypeVar("T")


class Snapshot(Profile):
    """An open profile that remembers what it has read."""

    def __init__(self, profile: Profile, person: Person | None = None) -> None:
        """`person` is for a profile opened this moment, whose person has just been read."""
        super().__init__(profile.id, profile.folder, profile.conn, profile.secrets)
        self._held: dict[tuple[Any, ...], tuple[Any, tuple[Any, ...]]] = {}
        if person is not None:
            self._held[(Profile.person,)] = (person, ())
        self._changes = self.conn.total_changes

    def once(self, load: Callable[..., T], *given: Any) -> T:
        """`load(self, *given)`, worked out the first time and handed back after that. Callers
        share the answer, so they mustn't alter it. `given` is told apart by identity."""
        if self.conn.total_changes != self._changes:
            self._held.clear()
            self._changes = self.conn.total_changes
        if self.conn.in_transaction:
            # A write that is undone doesn't move `total_changes`, so nothing read while one
            # is open is remembered, and nothing remembered before it is trusted.
            self._held.clear()
            fresh: T = load(self, *given)
            return fresh
        key = (load, *map(id, given))
        if key not in self._held:
            # `given` is kept too, so nothing else can be given the same identity meanwhile.
            self._held[key] = (load(self, *given), given)
        answer: T = self._held[key][0]
        return answer

    def person(self) -> Person:
        return self.once(Profile.person)

    def settings(self) -> Settings:
        return self.once(Profile.settings)

    def mail_account(self) -> MailAccount | None:
        return self.once(Profile.mail_account)

    @property
    def jurisdiction(self) -> Jurisdiction:
        return self.once(jurisdiction_of)

    @property
    def today(self) -> date:
        return self.once(_today)

    @property
    def cases(self) -> list[Case]:
        return self.once(_cases)

    @property
    def replies(self) -> LatestReplies:
        return self.once(LatestReplies)

    @property
    def mail(self) -> waiting.Mail:
        """The replies and events of every company whose place on a page turns on them."""
        return self.once(_mail)

    @property
    def unsure(self) -> list[unsure.Unsure]:
        """The emails that may have gone, to ask about now."""
        return self.once(unsure.find)


# What waits on the person in these depends on what came, and on what was done about it.
_TURN_ON_MAIL = (
    Status.REPLIED,
    Status.NEEDS_YOU,
    Status.ID_REQUESTED,
    Status.AWAITING_FORM,
    Status.BOUNCED,
)


def of(profile: Profile) -> Snapshot:
    """The page's snapshot, or a new one for a profile that isn't being shared."""
    return profile if isinstance(profile, Snapshot) else Snapshot(profile)


def _today(snap: Snapshot) -> date:
    return clock.local_date(snap.jurisdiction.tz)


def _cases(snap: Snapshot) -> list[Case]:
    return all_cases(snap.conn)


def _mail(snap: Snapshot) -> waiting.Mail:
    return waiting.Mail(snap.conn, [c.id for c in snap.cases if c.status in _TURN_ON_MAIL])
