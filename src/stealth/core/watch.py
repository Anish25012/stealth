"""How a long piece of work lets the rest of Stealth in, and hears that it should stop.

A daily check can last many minutes: it waits between emails. The desktop app hands it a `Watch`,
which the work calls at safe points: between emails, between messages, between companies, never
inside a database transaction. There the app can show what is happening, let a waiting page have
its turn, and stop the work. This module knows nothing about the app. The `Watch` here only
waits, which is all the command line needs.

After every safe point the person may have changed something, so whoever calls `step` looks at
the database again before sending anything.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from stealth.core.errors import StealthError

READING = "Checking for replies"
SENDING = "Sending letters"
SEND_SECONDS = 2.0  # roughly what one email takes, besides the wait between emails


class Stopped(StealthError):
    """This work was let go of because nothing had been heard from it: it must do nothing more."""


_heard: ContextVar[Callable[[], None] | None] = ContextVar("stealth_heard", default=None)


def still_working() -> None:
    """Called from slow loops, such as reading a mailbox: this work is getting on, not stuck."""
    heard = _heard.get()
    if heard is not None:
        heard()


@contextmanager
def heard_by(beat: Callable[[], None]) -> Iterator[None]:
    """While this lasts, `still_working` on this thread calls `beat`."""
    token = _heard.set(beat)
    try:
        yield
    finally:
        _heard.reset(token)


class Watch:
    """Does nothing but wait between emails. The app's own (`stealth_app.turn`) does more.

    One of these lasts a whole check, whatever kinds of email it sends, so the wait between two
    emails is the same between the last of one kind and the first of the next."""

    _just_sent = False  # an email went, or was tried, and nothing has waited since
    in_doubt = False  # one may have gone, and nobody can say: nothing more goes in this check

    def __init__(self, sleep: Callable[[float], None] | None = None) -> None:
        self._sleep = sleep

    def say(self, doing: str) -> None:
        """What is happening now, in the words the person sees."""

    def progress(self, done: int, total: int, seconds_each: float) -> None:
        """How far along a run of emails is, for "about 2 minutes left"."""

    def pause(self, seconds: float | None = None) -> None:
        """A safe point, lasting `seconds` when there's a wait between emails."""
        if seconds is not None and self._sleep is not None:
            self._sleep(seconds)

    def check(self) -> None:
        """Raise `Stopped` if this work has been let go of."""

    def autopilot_off(self) -> bool:
        """Whether the person has just switched Autopilot off, saved yet or not."""
        return False

    def told_to_stop(self) -> bool:
        """Whether Autopilot was switched off at any time since this work began. That stops the
        work, whatever it is sending and whoever asked for it."""
        return False

    def carry_on(self) -> bool:
        """Asked before every email, form and link: whether this work may still do it. And once
        more when an email is ready and only handing it over is left (`engine._go`)."""
        self.check()
        return True

    def sent(self) -> None:
        """An email is going now, whether or not it arrives: the next one has to wait."""
        self._just_sent = True

    def next_email(self, wait: float, *, room: bool = True) -> bool:
        """The safe point before an email, `wait` seconds after the last one, then whether to
        carry on. `room` False: today's limit is reached, so nothing is going, and there is
        nothing to wait for."""
        waits = self._just_sent and room
        if waits:
            self._just_sent = False
        return self.step(wait if waits else None)

    def step(self, seconds: float | None = None) -> bool:
        """A safe point, then whether to carry on. False means stop here and send nothing."""
        self.pause(seconds)
        return self.carry_on()
