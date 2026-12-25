"""A time limit for a whole piece of work that waits on somebody else's computer.

A timeout on a connection starts again with every byte that arrives, so a website that sends one
now and then can be waited for all day. This one doesn't.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from threading import Thread
from typing import TypeVar

T = TypeVar("T")


def within(seconds: float, work: Callable[[], T], give_up: Callable[[], None] | None = None) -> T:
    """What `work` returns or raises, or `TimeoutError` after `seconds`. `give_up` is called then,
    to end the work if it can: otherwise it is left behind, and what it comes to is ignored."""
    future: Future[T] = Future()

    def run() -> None:
        try:
            future.set_result(work())
        except BaseException as exc:
            future.set_exception(exc)

    Thread(target=run, daemon=True).start()
    try:
        return future.result(timeout=seconds)
    except TimeoutError:
        if not future.done() and give_up is not None:
            give_up()
        raise
