"""Mail over SMTP and IMAP, used with an app password.

Each failure is turned into a message a person can act on. IMAP is opened read-only, and messages
are fetched with BODY.PEEK so nothing in the mailbox changes, not even the unread flag.
"""

from __future__ import annotations

import contextlib
import imaplib
import re
import smtplib
import ssl
from collections.abc import Callable, Iterator
from datetime import date
from email.message import EmailMessage
from typing import Any

from stealth.core import tls
from stealth.core.errors import (
    MailAuthError,
    MailConnectionError,
    MailSendError,
    MayHaveGoneError,
    NotReachedError,
)
from stealth.core.watch import still_working
from stealth.mail.base import Arrivals, IncomingMail
from stealth.profiles.models import MailAccount

TIMEOUT_SECONDS = 30
# Sent in EHLO. The default is this computer's own name, which is both personal and, on macOS,
# slow to look up.
EHLO_NAME = "localhost"


def _connection_error(host: str | None) -> NotReachedError:
    return NotReachedError(
        f"Stealth couldn't reach your email provider ({host}).",
        hint="Check your internet connection and the server name, then try again.",
    )


def _network_error(
    host: str | None,
    exc: Exception,
    port: int | None = None,
    issuer: Callable[[str, int], str | None] = tls.presented_issuer,
) -> NotReachedError:
    """The most useful message for a failed connection. People act on this text alone."""
    if isinstance(exc, ssl.SSLCertVerificationError):
        # Antivirus that can't vouch for a mail server signs it with a root nobody trusts, so the
        # connection fails on purpose. Name it, because the fix is in its settings, not Stealth's.
        product = tls.antivirus_named(issuer(host, port)) if host and port else None
        if product:
            where = " (Settings, Antivirus, Email Protection)" if product == "Norton" else ""
            return NotReachedError(
                f"Your antivirus ({tls.known_as(product)}) is blocking Stealth's connection "
                f"to {host}.",
                hint="Its email scanning re-signs the connection with a certificate it marks "
                f"as untrusted. Turn off its email scanning{where}, then try again.",
            )
        return NotReachedError(
            f"Stealth couldn't confirm it was really talking to {host}, so it stopped.",
            hint="Antivirus email or web scanning is the usual cause. Turn off its email scanning, "
            "or use a different network, and try again.",
        )
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return NotReachedError(
            f"The connection to {host} was closed before Stealth finished.",
            hint="Antivirus email scanning can do this. Check your app password, then try again.",
        )
    return _connection_error(host)


def _auth_error() -> MailAuthError:
    return MailAuthError(
        "Your email provider rejected the sign-in.",
        hint="Gmail needs an app password, not your normal password: "
        "https://myaccount.google.com/apppasswords",
    )


class SmtpTransport:
    wants_bcc = True

    def __init__(self, account: MailAccount, password: str) -> None:
        self.account = account
        self.password = password
        self._ready: smtplib.SMTP | None = None  # signed in, for the next email

    def _connect(self) -> smtplib.SMTP:
        host, port = self.account.smtp_host or "", self.account.smtp_port or 587
        if self.account.smtp_security == "ssl":
            context = tls.context()
            return smtplib.SMTP_SSL(host, port, EHLO_NAME, timeout=TIMEOUT_SECONDS, context=context)
        server = smtplib.SMTP(host, port, EHLO_NAME, timeout=TIMEOUT_SECONDS)
        if self.account.smtp_security == "starttls":
            server.starttls(context=tls.context())
        return server

    def check(self) -> None:
        """Sign in and straight out again, sending nothing. Used when connecting an account."""
        self.connect()
        self.close()

    def connect(self) -> None:
        # A fresh connection per message: with long pacing delays, providers drop idle sessions.
        self.close()
        server = None
        try:
            server = self._connect()
            # has_extn reads what EHLO announced, so EHLO must come first, and STARTTLS
            # discards it. Without this the login is silently skipped.
            server.ehlo_or_helo_if_needed()
            if self.account.username and server.has_extn("auth"):
                server.login(self.account.username, self.password)
        except Exception as exc:
            if server is not None:
                server.close()
            if isinstance(exc, smtplib.SMTPAuthenticationError):
                raise _auth_error() from exc
            if isinstance(exc, (OSError, smtplib.SMTPException)):
                raise _network_error(self.account.smtp_host, exc, self.account.smtp_port) from exc
            raise
        self._ready = server

    def close(self) -> None:
        server, self._ready = self._ready, None
        if server is not None:
            # Whatever happens to the goodbye, an email the server has taken is taken.
            with contextlib.suppress(OSError, smtplib.SMTPException):
                server.quit()
            server.close()

    def send(self, message: EmailMessage, bcc: str | None = None) -> None:
        if self._ready is None:
            self.connect()
        server = self._ready
        assert server is not None
        recipients = [str(message["To"])] + ([bcc] if bcc else [])
        handing_over = False
        smtp_data = server.data

        def data(msg: Any) -> tuple[int, bytes]:
            nonlocal handing_over
            handing_over = True
            return smtp_data(msg)

        server.data = data  # type: ignore[method-assign]
        try:
            refused = server.send_message(message, to_addrs=recipients)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused) as exc:
            raise MailSendError(
                f"Your email provider refused to send to {message['To']}.",
                hint="This contact may be out of date.",
            ) from exc
        except Exception as exc:
            # The server's own "no" to the message is an answer. Anything else that goes wrong
            # from here on (the line drops, no answer in time) leaves it unknown.
            answered_no = isinstance(exc, smtplib.SMTPDataError) and exc.smtp_code >= 300
            if handing_over and not answered_no:
                raise MayHaveGoneError from exc
            if isinstance(exc, smtplib.SMTPDataError):
                raise MailSendError(
                    "Your email provider refused this message.",
                    hint="You may have reached its daily sending limit. Stealth will try again.",
                ) from exc
            if isinstance(exc, (OSError, smtplib.SMTPException)):
                raise _network_error(self.account.smtp_host, exc, self.account.smtp_port) from exc
            raise
        finally:
            self.close()
        # With a BCC, smtplib only raises if everyone is refused. A company's address failing
        # while our own copy succeeds comes back here instead, and must not count as sent.
        if str(message["To"]) in refused:
            raise MailSendError(
                f"Your email provider refused to send to {message['To']}.",
                hint="This contact may be out of date.",
            )


class ImapMailbox:
    def __init__(self, account: MailAccount, password: str, folder: str = "INBOX") -> None:
        self.account = account
        self.password = password
        self.folder = folder
        self._server: imaplib.IMAP4 | None = None
        self._open: tuple[str, str] | None = None  # the folder it is in, and its UIDVALIDITY

    def _connect(self) -> imaplib.IMAP4:
        host, port = self.account.imap_host or "", self.account.imap_port or 993
        if self.account.imap_security == "ssl":
            context = tls.context()
            return imaplib.IMAP4_SSL(host, port, ssl_context=context, timeout=TIMEOUT_SECONDS)
        return imaplib.IMAP4(host, port, timeout=TIMEOUT_SECONDS)

    def check(self) -> None:
        """Sign in and open the folder read-only, reading nothing. Used when connecting."""
        with self._signed_in():
            pass
        self.close()

    def fetch_since(self, since: date) -> Arrivals:
        """The folder's mail since `since`, plus the spam folder's: replies filed as spam count.
        The first time an email is fetched, Stealth signs in again, and stays until `close`."""
        try:
            with self._signed_in() as server:
                ids = self._names(server, self.folder, since)
                junk = self._junk(server, since)
        finally:
            self.close()
        return Arrivals(ids + (junk or []), self._fetch, close=self.close, spam_unread=junk is None)

    def close(self) -> None:
        server, self._server, self._open = self._server, None, None
        if server is not None:
            # Already disconnected is fine: the work has finished or failed by now.
            with contextlib.suppress(imaplib.IMAP4.error, OSError):
                server.logout()

    @contextlib.contextmanager
    def _signed_in(self) -> Iterator[imaplib.IMAP4]:
        """The connection, made if there isn't one, with whatever goes wrong said in words."""
        try:
            if self._server is None:
                self._server = self._connect()
                self._server.login(self.account.username or self.account.address, self.password)
                self._go_to(self._server, self.folder)
            yield self._server
        except imaplib.IMAP4.error as exc:
            self.close()
            if "login" in str(exc).lower() or "auth" in str(exc).lower():
                raise _auth_error() from exc
            raise _connection_error(self.account.imap_host) from exc
        except OSError as exc:
            self.close()
            raise _network_error(self.account.imap_host, exc, self.account.imap_port) from exc
        except MailConnectionError:
            self.close()
            raise

    def _go_to(self, server: imaplib.IMAP4, folder: str) -> str:
        """Open a folder, read-only. Returns its UIDVALIDITY: while that stays the same, so do
        the numbers of the emails in it. Empty if the server doesn't say."""
        if self._open is None or self._open[0] != folder:
            self._open = None
            status, _ = server.select(folder, readonly=True)
            if status != "OK":
                raise MailConnectionError(f"Couldn't open the {folder} folder.")
            _, said = server.response("UIDVALIDITY")
            valid = said[0] if said else None
            self._open = (folder, valid.decode("ascii", "replace") if valid else "")
        return self._open[1]

    def _junk(self, server: imaplib.IMAP4, since: date) -> list[str] | None:
        """Mail in the folder the server marks as junk, if it has one. None if it couldn't be
        looked in: a reply may be there. The other mail is still read."""
        try:
            status, listing = server.list()
            if status != "OK":
                return None
            name = junk_folder(listing)
            return self._names(server, f'"{name}"', since) if name else []
        except (imaplib.IMAP4.abort, OSError, MailConnectionError):
            return None
        except imaplib.IMAP4.error:  # it doesn't list its folders, and never will
            return []

    def _names(self, server: imaplib.IMAP4, folder: str, since: date) -> list[str]:
        """The emails in a folder, oldest first, each as "UIDVALIDITY/number/folder"."""
        valid = self._go_to(server, folder)
        stamp = f"{since.day}-{since.strftime('%b-%Y')}"
        status, data = server.uid("SEARCH", "SINCE", stamp)
        if status != "OK":
            raise MailConnectionError(
                f"Your email provider wouldn't list the {folder} folder.",
                hint="Stealth will try again at the next check.",
            )
        numbers = sorted(int(n) for n in (data[0] or b"").split())
        return [f"{valid}/{number}/{folder}" for number in numbers]

    def _fetch(self, name: str) -> IncomingMail | None:
        valid, number, folder = name.split("/", 2)
        still_working()
        with self._signed_in() as server:
            if self._go_to(server, folder) != valid:
                raise MailConnectionError(
                    f"The {folder} folder changed while Stealth was reading it.",
                    hint="Stealth will read it again at the next check.",
                )
            status, parts = server.uid("FETCH", number, "(BODY.PEEK[])")
        if status != "OK":  # it is there, but not to be had just now: not the same as gone
            raise LookupError("the server wouldn't give it")
        for part in parts:
            if isinstance(part, tuple):
                return IncomingMail(raw=part[1], mailbox_id=name if valid else "")
        return None


LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$')


def junk_folder(listing: list[Any]) -> str | None:
    """The folder flagged \\Junk (RFC 6154) in a LIST reply, such as Gmail's "[Gmail]/Spam"."""
    for line in listing or []:
        if not isinstance(line, bytes):
            continue
        match = LIST_LINE.match(line)
        if match and b"\\junk" in match["flags"].lower():
            name = match["name"].strip()
            if name.startswith(b'"') and name.endswith(b'"'):
                name = name[1:-1]
            return name.decode("utf-8", "replace")
    return None


def check_connection(account: MailAccount, password: str) -> None:
    """Prove both halves work before anything is saved: sending (SMTP) and reading (IMAP)."""
    SmtpTransport(account, password).check()
    ImapMailbox(account, password).check()
