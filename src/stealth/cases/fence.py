"""One company's trouble stays that company's.

A daily check deals with many companies in turn. Whatever goes wrong with one of them, which can
be something nobody thought of, must not cost the others their letters, replies or deadlines.
"""

from __future__ import annotations

import logging

from stealth.cases.state import MovedOnError
from stealth.core.errors import MayHaveGoneError
from stealth.core.watch import Stopped
from stealth.db.connection import is_locked

log = logging.getLogger(__name__)


def keep_to(exc: Exception, doing: str) -> None:
    """Call from `except Exception` around one company's turn, then go on to the next one.

    Raised again are the ones with their own handling: the work being stopped, an email that may
    have gone, a case dealt with that very moment, and a database that is busy. Only the kind of
    error is logged: its words can come from somebody's email or website."""
    if isinstance(exc, (Stopped, MayHaveGoneError, MovedOnError)) or is_locked(exc):
        raise exc
    log.warning("%s: %s", doing, type(exc).__name__)
