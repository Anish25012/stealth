"""Before each thing a piece of work sends: may it still?

The person can switch Autopilot off, or change the mailbox letters come from, while a check waits
between two emails, or connects for the next one. Either ends the work there and then, emails
that the person approved included: those stay approved, and go from the next check. This can only
ever stop something going: it never allows anything the work wouldn't have done.
"""

from __future__ import annotations

from stealth import autopilot
from stealth.core.watch import Watch
from stealth.profiles.store import Profile

AUTOPILOT_OFF = "Autopilot was switched off, so Stealth stopped before sending anything else."
MAILBOX_CHANGED = (
    "The mailbox your letters come from was changed, so Stealth stopped before sending anything "
    "else. The rest go from the next check."
)


class Guard(Watch):
    """`watch`, and a fresh look at the profile. `on_autopilot`: this work began on Autopilot."""

    def __init__(self, watch: Watch, profile: Profile, *, on_autopilot: bool) -> None:
        super().__init__()
        self._watch = watch
        self._profile = profile
        self._on_autopilot = on_autopilot
        self._account = profile.mail_account()
        self.stopped: str | None = None  # why, once it has been told to stop

    def say(self, doing: str) -> None:
        self._watch.say(doing)

    def progress(self, done: int, total: int, seconds_each: float) -> None:
        self._watch.progress(done, total, seconds_each)

    def pause(self, seconds: float | None = None) -> None:
        self._watch.pause(seconds)

    def check(self) -> None:
        self._watch.check()

    def autopilot_off(self) -> bool:
        return self._watch.autopilot_off()

    def told_to_stop(self) -> bool:
        return self._watch.told_to_stop()

    def carry_on(self) -> bool:
        if not self._watch.carry_on():
            return False
        if self.stopped is None:
            if self._watch.told_to_stop() or (
                self._on_autopilot
                and (self._watch.autopilot_off() or not autopilot.is_on(self._profile.settings()))
            ):
                self.stopped = AUTOPILOT_OFF
            elif self._profile.mail_account() != self._account:
                # The connection in hand belongs to the old mailbox.
                self.stopped = MAILBOX_CHANGED
        return self.stopped is None and not self.in_doubt
