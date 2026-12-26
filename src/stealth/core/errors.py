"""Errors with messages written for the person using the app, not a developer.

Front ends catch `StealthError` and show `message` and `hint`. Anything else is a bug and is
logged locally, with a friendly screen instead of a traceback.
"""

from __future__ import annotations


class StealthError(Exception):
    """A failure we anticipated and can explain in plain English."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class MailAuthError(StealthError):
    """The mail server rejected the sign-in details."""


class MailConnectionError(StealthError):
    """We could not reach the mail server: usually no internet or a wrong server name."""


class MailSendError(StealthError):
    """The server accepted the connection but refused this message."""


class NotReachedError(MailConnectionError):
    """There was no connection to hand an email over on, or it was turned away unread: it
    certainly didn't go."""


class MayHaveGoneError(MailConnectionError):
    """Something failed once an email was being handed over: nobody can say whether it went."""

    def __init__(self) -> None:
        super().__init__(
            "The email may have gone. Stealth will ask you about it.",
            hint="Look under Needs you in a few minutes. Stealth won't send it again by itself.",
        )


class RegistryError(StealthError):
    """The broker list is missing, corrupt or fails its schema."""


class ProfileError(StealthError):
    """A profile is missing, or the requested action does not apply to it."""


class NewerProfileError(StealthError):
    """A newer Stealth has used this profile since, and left something this one doesn't know."""

    def __init__(self) -> None:
        super().__init__(
            "This profile was last used by a newer Stealth. Update Stealth to open it."
        )


class DatabaseKeyError(StealthError):
    """The database could not be unlocked with the key we have."""


class InvalidTransitionError(StealthError):
    """A case was asked to move to a status its current status cannot reach."""


class TemplateRenderError(StealthError):
    """A letter could not be produced, usually because a detail is missing from the profile."""
