"""Whose turn it is to change a profile, and how a long piece of work gives way.

Only one thing changes a profile at a time: a page action, a background job or the daily check.
A plain lock did that, but a check can last many minutes, and nothing else could be done in
that time. A `Turn` is a lock whose holder:

- says what it is doing and how long is left, for the note on every page;
- gives way at safe points (`Hold.pause`): a waiting page action goes first, then the holder
  carries on;
- is let go of if nothing has been heard from it for `STUCK_AFTER` seconds, so nobody is ever
  locked out by a check that got stuck. If it wakes up, `check` stops it.

Page handlers never wait here: they run on the server's one event loop, and waiting would freeze
every page. They raise `BusyError`, and the page's own script tries again.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType

from stealth.core.errors import StealthError
from stealth.core.watch import READING, SENDING, Stopped, Watch, heard_by

log = logging.getLogger("stealth.app.turn")

STUCK_AFTER = 300.0  # seconds with nothing heard before a holder counts as stuck
WANT_LASTS = 3.0  # how long a holder that has given way keeps out for a page that asked
WANT_AT_MOST = 30.0  # and in all, however often pages ask: the work has to get on too
STOPPING = "Stopping"
SLICE = 0.25  # sleeping and waiting are done in pieces this long


@dataclass(frozen=True)
class Status:
    busy: bool  # a page action would have to wait
    doing: str | None = None  # "Checking for replies", for the note; None for a passing moment
    left: str = ""  # "about 2 minutes", or "" when there's no telling

    @property
    def sentence(self) -> str:
        """What Stealth is doing, and roughly how long is left."""
        if not self.doing:
            return "Stealth is finishing something else."
        doing = self.doing[0].lower() + self.doing[1:]
        if not self.left:
            return f"Stealth is {doing}."
        left = self.left if self.left.startswith("usually") else f"{self.left} left"
        return f"Stealth is {doing} ({left})."


class BusyError(StealthError):
    """It isn't this action's turn. Shown as a calm page that tries again, never as an error."""

    def __init__(self, status: Status, *, alone: bool = False) -> None:
        super().__init__(status.sentence, hint="This will go ahead as soon as it can.")
        self.status = status
        self.alone = alone  # it can't go in a gap: whatever is running has to finish first


def in_words(seconds: float) -> str:
    if seconds < 50:
        return "less than a minute"
    minutes = max(1, round(seconds / 60))
    return "about a minute" if minutes == 1 else f"about {minutes} minutes"


class Hold:
    """One turn, from taking it to letting go. Use it `with` the thread that does the work."""

    def __init__(self, turn: Turn, what: str | None, patience: float | None) -> None:
        self._turn = turn
        self.what = what
        self.whose: str | None = None  # the profile it sends emails for: a check, or a job
        self.patience = patience
        self.stopping = False  # told to stop: it does nothing more but end
        self.gone = False  # let go of, by the turn or by itself
        self.stuck = False  # let go of by the turn, because nothing had been heard
        now = turn.now()
        self.heard_at = now
        self._since = now
        self._progress: tuple[int, int, float, float] | None = None
        self._heard = heard_by(self.beat)

    def __enter__(self) -> Hold:
        self._heard.__enter__()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._heard.__exit__(kind, value, trace)
        self.release()

    def beat(self) -> None:
        """Still going."""
        self.heard_at = self._turn.now()

    def say(self, text: str) -> None:
        """What it is doing now, in the words the person sees."""
        with self._turn.changed:
            self.beat()
            if text != self.what:
                self._phase_over()
                self.what, self._since, self._progress = text, self._turn.now(), None

    def progress(self, done: int, total: int, seconds_each: float) -> None:
        with self._turn.changed:
            self.beat()
            self._progress = (done, total, seconds_each, self._turn.now())

    def check(self) -> None:
        """Raise `Stopped` if this turn was let go of: it must do nothing more."""
        with self._turn.changed:
            if self.stuck:
                raise Stopped(
                    "This took too long, so Stealth let go of it.",
                    hint="Nothing more was sent. Stealth will try again by itself.",
                )
            self.beat()

    def pause(
        self, seconds: float | None = None, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        """A safe point: anyone waiting has their turn, and this one is back when it returns.

        It gives way for the whole of `seconds`, slept in pieces, and longer if a page has just
        asked. With no `seconds` and nobody waiting it returns at once."""
        turn = self._turn
        self.check()
        with turn.changed:
            if not seconds and not turn.wanted():
                return
            turn.holder = None
            turn.aside.append(self)
            turn.changed.notify_all()
        try:
            left = seconds or 0.0
            while left > 0:
                piece = min(left, SLICE)
                sleep(piece)
                left -= piece
        finally:
            with turn.changed:
                give_up = turn.now() + WANT_AT_MOST
                while True:
                    turn.let_go_of_stuck()
                    if turn.holder is None and not (turn.wanted() and turn.now() < give_up):
                        break
                    turn.changed.wait(SLICE)
                turn.aside.remove(self)
                turn.holder = self
                self.beat()

    def release(self) -> None:
        """Let go. Does nothing if the turn has already been let go of."""
        turn = self._turn
        with turn.changed:
            if self.gone:
                return
            self._phase_over()
            self.gone = True
            turn.holder = None
            turn.changed.notify_all()

    def free_if_stuck(self) -> None:
        with self._turn.changed:
            if self._turn.holder is self:
                self._turn.let_go_of_stuck()

    def _phase_over(self) -> None:
        if self.what == READING:
            self._turn.reading_took = self._turn.now() - self._since

    def left(self) -> str:
        now = self._turn.now()
        if self._progress is not None:
            done, total, each, at = self._progress
            return in_words((total - done) * each - (now - at))
        if self.what != READING:
            return ""
        so_far, usual = now - self._since, self._turn.reading_took
        if usual is not None:
            return in_words(usual - so_far) if so_far < usual else ""
        return "usually under a minute" if so_far < 60 else ""


class Turn:
    """See the module. `acquire` and `release` work like a lock's, on one thread."""

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self.now = now
        self.changed = threading.Condition()  # guards everything below
        self.holder: Hold | None = None
        self.aside: list[Hold] = []  # part-way through, and giving way
        self.reading_took: float | None = None  # how long the last look for replies took
        self._wanted_until = float("-inf")
        self._waiters = 0
        self._mine: dict[int, Hold] = {}  # by thread, for `release`

    def take(
        self,
        what: str | None = None,
        *,
        patience: float | None = STUCK_AFTER,
        alone: bool = False,
    ) -> Hold | None:
        """The turn, or None if something else has it. Never waits.

        `what` it is for is shown on every page, so leave it out for an action that takes a
        moment. `patience` None is for work that may rightly be silent for as long as it likes.
        `alone`: not in a gap in something else, only once nothing is part-way through."""
        with self.changed:
            self.let_go_of_stuck()
            if self.holder is not None or (alone and self.aside):
                return None
            self.holder = Hold(self, what, patience)
            return self.holder

    def claim(
        self,
        what: str | None = None,
        *,
        patience: float | None = STUCK_AFTER,
        alone: bool = False,
    ) -> Hold:
        """`take` for something the person asked for: `BusyError` if it isn't its turn, and then
        whatever is running gives way as soon as it can."""
        with self.changed:
            hold = self.take(what, patience=patience, alone=alone)
            if hold is None:
                if not alone:
                    self.want()
                raise BusyError(self.status(alone=alone), alone=alone)
            self._wanted_until = float("-inf")  # whoever asked is in
            return hold

    def want(self) -> None:
        """A page action is waiting: the holder's next pause lasts until it has been."""
        with self.changed:
            self._wanted_until = self.now() + WANT_LASTS

    def wanted(self) -> bool:
        return self._waiters > 0 or self.now() < self._wanted_until

    def let_go_of_stuck(self) -> None:
        """Called with `changed` held, by whoever wants the turn next."""
        hold = self.holder
        if hold is None or not self._is_stuck(hold):
            return
        # Not what it was, unless that says nothing about anyone: a title can name a company.
        what = hold.what if hold.what in (READING, SENDING) else "something"
        log.warning(
            "let go of a turn: nothing heard for %d seconds from: %s",
            self.now() - hold.heard_at,
            what,
        )
        hold.gone = hold.stuck = True
        self.holder = None
        self.changed.notify_all()

    def _is_stuck(self, hold: Hold) -> bool:
        return hold.patience is not None and self.now() - hold.heard_at > hold.patience

    def status(self, *, alone: bool = False) -> Status:
        """`alone`: as it looks to an action that can't go in a gap."""
        with self.changed:
            now = self.holder if self.holder and not self._is_stuck(self.holder) else None
            named = next((h for h in (now, *reversed(self.aside)) if h and h.what), None)
            busy = now is not None or (alone and bool(self.aside))
            if named is None:
                return Status(busy=busy)
            if named.stopping:
                return Status(busy=busy, doing=STOPPING)
            return Status(busy=busy, doing=named.what, left=named.left())

    def sending_for(self, profile_id: str) -> bool:
        """Whether anything that sends emails for this person is under way: a check, or letters
        they have approved. Between two emails counts."""
        with self.changed:
            return any(h and h.whose == profile_id for h in (self.holder, *self.aside))

    def stopping(self, profile_id: str) -> None:
        """Whatever sends emails for this person has been told to stop, and the pages say so."""
        with self.changed:
            for hold in (self.holder, *self.aside):
                if hold and hold.whose == profile_id:
                    hold.stopping = True

    # Like a lock's, for a turn taken and let go of on the same thread -----------------------------

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        until = None if timeout < 0 else time.monotonic() + timeout
        with self.changed:
            hold = self.take()
            if hold is None and blocking:
                self._waiters += 1
                try:
                    while hold is None and (until is None or time.monotonic() < until):
                        self.changed.wait(SLICE)
                        hold = self.take()
                finally:
                    self._waiters -= 1
            if hold is None:
                return False
            self._mine[threading.get_ident()] = hold
            return True

    def release(self) -> None:
        hold = self._mine.pop(threading.get_ident(), None)
        if hold is None:
            raise RuntimeError("this thread doesn't have the turn")
        hold.release()

    def __enter__(self) -> Turn:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


class AppWatch(Watch):
    """What the app gives a check or a job, so that it gives way and can be stopped."""

    def __init__(
        self,
        hold: Hold,
        sleep: Callable[[float], None],
        switched_off: Callable[[], bool] = lambda: False,
        times_stopped: Callable[[], int] = lambda: 0,
    ) -> None:
        """`times_stopped`: how often Autopilot has been switched off, for `told_to_stop`."""
        super().__init__(sleep)
        self._hold = hold
        self._wait = sleep
        self._switched_off = switched_off
        self._times_stopped = times_stopped
        self._began = times_stopped()

    def say(self, doing: str) -> None:
        self._hold.say(doing)

    def progress(self, done: int, total: int, seconds_each: float) -> None:
        self._hold.progress(done, total, seconds_each)

    def pause(self, seconds: float | None = None) -> None:
        self._hold.pause(seconds, self._wait)

    def check(self) -> None:
        self._hold.check()

    def autopilot_off(self) -> bool:
        return self._switched_off()

    def told_to_stop(self) -> bool:
        return self._times_stopped() != self._began
