"""The mail interfaces the engine depends on, and message building.

The engine only ever sees these protocols, so app-password mail, Gmail and Microsoft Graph are
interchangeable.
"""

from __future__ import annotations

import email.policy
import email.utils
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from email.headerregistry import HeaderRegistry, MessageIDHeader
from email.message import EmailMessage
from typing import Protocol, overload

from stealth.core import clock
from stealth.core.errors import MailAuthError, MailSendError, MayHaveGoneError, NotReachedError
from stealth.templates.render import Letter


@dataclass(frozen=True)
class IncomingMail:
    raw: bytes
    thread_id: str = ""  # Gmail's conversation id, when the mail came from the Gmail API
    mailbox_id: str = ""  # the mailbox's own name for the message, if it has lasting ones
    sent: bool = False  # the mailbox itself says the person sent it: a "From" line can be forged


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


MAX_MESSAGES = 2_000  # downloaded from one mailbox in one check; the rest wait for the next


class Arrivals(Sequence[IncomingMail]):
    """The emails in a mailbox since a date, oldest first. Only their names are known at first:
    each email is fetched when it's asked for, so a check can pass by the ones it has read, stop
    part-way knowing what is left, and never holds a whole mailbox in memory."""

    def __init__(
        self,
        ids: list[str],
        fetch: Callable[[str], IncomingMail | None],
        *,
        close: Callable[[], None] = lambda: None,
        at_most: int = MAX_MESSAGES,
        spam_unread: bool = False,
    ) -> None:
        self.ids = ids
        self.fetch = fetch  # None for one that has gone since it was listed
        self.close = close
        self.at_most = at_most
        self.spam_unread = spam_unread  # there is a spam folder, or may be, that wouldn't open

    def __len__(self) -> int:
        return len(self.ids)

    def __iter__(self) -> Iterator[IncomingMail]:
        for name in self.ids:
            mail = self.fetch(name)
            if mail is not None:
                yield mail

    @overload
    def __getitem__(self, at: int) -> IncomingMail: ...
    @overload
    def __getitem__(self, at: slice) -> Sequence[IncomingMail]: ...
    def __getitem__(self, at: int | slice) -> IncomingMail | Sequence[IncomingMail]:
        return list(self)[at]


class Mailbox(Protocol):
    def fetch_since(self, since: date) -> Sequence[IncomingMail]:
        """`Arrivals` from a real mailbox; any list will do from a small one."""


# Python writes these two like any other text: a long one is encoded, and then matches nothing.
# Read as what they are, they go out as they came.
_HEADERS = HeaderRegistry()
for _name in ("in-reply-to", "references"):
    _HEADERS.map_to_type(_name, MessageIDHeader)  # type: ignore[arg-type]  # as typeshed has it
LETTERS = email.policy.SMTP.clone(header_factory=_HEADERS)
MESSAGE_ID = re.compile(r"<[!-~]{1,250}>")


def usable_id(message_id: str | None) -> str | None:
    """The Message-ID of an email somebody sent, if it has the shape of one. Its sender chose
    it, and it can hold anything at all, so one that doesn't is never kept, nor tidied up."""
    return message_id if message_id and MESSAGE_ID.fullmatch(message_id) else None


def thread_under(message: EmailMessage, message_id: str | None) -> None:
    """Make `message` an answer to the email with this ID. One that can't be written out exactly
    as it came is left out: the email then stands alone, which is all that is lost."""
    if usable_id(message_id) is None:
        return
    names = ("In-Reply-To", "References")
    trial = EmailMessage(policy=message.policy)
    try:
        for name in names:
            trial[name] = message_id
        written = trial.as_string().splitlines()
    except Exception:  # Python has its own ideas about some of them
        return
    if written[:2] == [f"{name}: {message_id}" for name in names]:
        for name in names:
            message[name] = message_id


def compose(letter: Letter, sender: str, to: str) -> EmailMessage:
    """Build a message. BCC is never a header, so recipients can't see it."""
    message = EmailMessage(policy=LETTERS)
    message["From"] = sender
    message["To"] = to
    message["Subject"] = letter.subject
    message["Date"] = email.utils.format_datetime(clock.now())
    domain = sender.rsplit("@", 1)[-1]
    message["Message-ID"] = email.utils.make_msgid(domain=domain)
    message.set_content(letter.body)
    return message
