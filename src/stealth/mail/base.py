"""The mail interfaces the engine depends on, and message building.

The engine only ever sees these protocols, so app-password mail, Gmail and Microsoft Graph are
interchangeable.
"""

from __future__ import annotations

import email.policy
import email.utils
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from typing import Protocol

from stealth.core import clock
from stealth.core.errors import MailAuthError, MailSendError, MayHaveGoneError, NotReachedError
from stealth.templates.render import Letter


@dataclass(frozen=True)
class IncomingMail:
    raw: bytes
    thread_id: str = ""  # Gmail's conversation id, when the mail came from the Gmail API
    mailbox_id: str = ""  # and its own name for the message


class Transport(Protocol):
    """Sends one email at a time, and never repeats one by itself.

    `send` raises one of `DIDNT_GO` when the email certainly didn't go: no connection, the
    sign-in refused, or a clear "no" from the server. Anything else that goes wrong once the
    email is being handed over is a `MayHaveGoneError`: a server that has taken an email may
    never manage to say so. A real one also has `connect`, which reaches the server and signs
    in, so that nothing slow is left between the last look at whether an email may still go
    and its going, and `close`, for a connection that isn't used after all."""

    # Plain SMTP leaves no copy in the Sent folder, so the person is BCCed for their records.
    # API providers save a sent copy themselves, and a BCC would only burn sending quota.
    wants_bcc: bool

    def send(self, message: EmailMessage, bcc: str | None = None) -> None: ...


DIDNT_GO = (NotReachedError, MailAuthError, MailSendError)


def get_ready(transport: Transport) -> None:
    """Connect and sign in, if that's a step of its own."""
    connect = getattr(transport, "connect", None)
    if connect is not None:
        connect()


def let_go(transport: Transport) -> None:
    close = getattr(transport, "close", None)
    if close is not None:
        close()


def hand_over(transport: Transport, message: EmailMessage, bcc: str | None = None) -> None:
    """Send an email, or say which kind of failure it was: one of `DIDNT_GO`, and it can be
    tried again, or `MayHaveGoneError`, and only the person can say. Anything unexpected is the
    second kind."""
    try:
        transport.send(message, bcc=bcc)
    except (*DIDNT_GO, MayHaveGoneError):
        raise
    except Exception as exc:
        raise MayHaveGoneError from exc


class Mailbox(Protocol):
    def fetch_since(self, since: date) -> list[IncomingMail]: ...


def compose(letter: Letter, sender: str, to: str) -> EmailMessage:
    """Build a message. BCC is never a header, so recipients can't see it."""
    message = EmailMessage(policy=email.policy.SMTP)
    message["From"] = sender
    message["To"] = to
    message["Subject"] = letter.subject
    message["Date"] = email.utils.format_datetime(clock.now())
    domain = sender.rsplit("@", 1)[-1]
    message["Message-ID"] = email.utils.make_msgid(domain=domain)
    message.set_content(letter.body)
    return message
