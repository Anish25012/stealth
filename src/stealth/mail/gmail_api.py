"""Sending and reading through the Gmail API, over HTTPS, after signing in with Google.

The engine sees the same Transport and Mailbox as with IMAP and SMTP. Messages are sent and
fetched as complete RFC 822 bytes, so threading headers, case references and the evidence kept
on disk are identical either way.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.parse
from collections.abc import Callable
from datetime import date, timedelta
from email.message import EmailMessage
from typing import Any

from stealth.core.errors import (
    MailAuthError,
    MailConnectionError,
    MailSendError,
    MayHaveGoneError,
    NotReachedError,
)
from stealth.core.watch import still_working
from stealth.mail import google_oauth
from stealth.mail.base import Arrivals, IncomingMail

API = "https://gmail.googleapis.com/gmail/v1/users/me"
PAGE_SIZE = 500  # the most Gmail gives at a time
MAX_MESSAGES = 2_000  # downloaded in one check: far more than any day's replies
# Reading a lot at once (rebuilding a profile) can go past Gmail's per-minute limit. Google then
# asks for a pause, so reads wait and try again, longer each time: about four minutes in all.
BACKOFF_SECONDS = (5, 10, 20, 40, 60, 60, 60)
_RATE_WORDS = ("rate limit", "ratelimitexceeded", "quota exceeded", "too many requests")


class _NotThereError(MailConnectionError):
    """Gmail has no such message (any more)."""


class GmailSession:
    """An access token, refreshed when it runs out, shared by the transport and the mailbox."""

    def __init__(
        self,
        client: google_oauth.Client,
        refresh_token: str,
        http: google_oauth.Http = google_oauth.https_request,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.client = client
        self.refresh_token = refresh_token
        self.http = http
        self.sleep = sleep
        self._access: str | None = None

    def access_token(self) -> str:
        """A current access token, fetched with the refresh token when there isn't one."""
        if self._access is None:
            self._access = google_oauth.refresh(self.client, self.refresh_token, self.http)
        return self._access

    def expired(self) -> None:
        """The token was refused: fetch a fresh one next time."""
        self._access = None

    def call(self, method: str, path: str) -> dict[str, Any]:
        """Read something. Asked again when Google says to wait, so never for sending: that is
        `GmailApiTransport.send`, which asks once."""
        assert method == "GET", method
        refreshed = False
        waits = iter(BACKOFF_SECONDS)
        while True:
            still_working()
            headers = {"Authorization": f"Bearer {self.access_token()}"}
            status, raw = self.http(method, f"{API}/{path}", headers, None)
            if status == 401 and not refreshed:
                self._access = None  # expired since we fetched it: refresh once and retry
                refreshed = True
                continue
            if _rate_limited(status, raw):
                pause = next(waits, None)
                if pause is None:
                    raise _slow_down()
                self.sleep(pause)
                continue
            return self._result(status, raw)

    @staticmethod
    def _result(status: int, raw: bytes) -> dict[str, Any]:
        try:
            parsed = json.loads(raw or b"{}")
        except ValueError:
            parsed = {}
        if 200 <= status < 300:
            return parsed if isinstance(parsed, dict) else {}
        reason = ""
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            reason = str(parsed["error"].get("message", ""))
        if status == 403 and _rate_limited(status, raw):
            raise _slow_down()
        if status in (401, 403):
            raise MailAuthError(
                "Google refused Stealth access to your Gmail.",
                hint=f"Sign in with Google again. Google said: {reason or status}.",
            )
        if status == 429:
            raise MailSendError(
                "Gmail says Stealth is sending too much today.",
                hint="Stealth will try the rest tomorrow.",
            )
        kind = _NotThereError if status == 404 else MailConnectionError
        raise kind(
            "Gmail had a problem.", hint=f"Try again later. Google said: {reason or status}."
        )

    def address(self) -> str:
        """The signed-in account's own address."""
        return str(self.call("GET", "profile")["emailAddress"])


def _slow_down() -> MailConnectionError:
    return MailConnectionError(
        "Gmail asked Stealth to slow down, and it still hadn't caught up after a few minutes.",
        hint="Wait ten minutes, then try again. Nothing is wrong with your sign-in.",
    )


def _rate_limited(status: int, raw: bytes) -> bool:
    """Google's "slow down": 429, or a 403 whose reason is a rate or quota limit."""
    if status == 429:
        return True
    if status != 403:
        return False
    text = raw.decode("utf-8", "replace").lower()
    return any(word in text for word in _RATE_WORDS)


class GmailApiTransport:
    # Gmail files a sent copy in Sent itself, so no BCC to the person is needed.
    wants_bcc = False

    def __init__(self, session: GmailSession) -> None:
        self.session = session

    def connect(self) -> None:
        """An access token, so that nothing but the sending itself is left to do."""
        try:
            self.session.access_token()
        except MailConnectionError as exc:
            raise NotReachedError(exc.message, exc.hint) from exc

    def close(self) -> None:
        """Nothing is held open between requests."""

    def send(self, message: EmailMessage, bcc: str | None = None) -> None:
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
        body = json.dumps({"raw": raw}).encode()
        for last in (False, True):
            self.connect()
            headers = {
                "Authorization": f"Bearer {self.session.access_token()}",
                "Content-Type": "application/json",
            }
            still_working()
            try:
                status, answer = self.session.http("POST", f"{API}/messages/send", headers, body)
            except NotReachedError:
                raise
            except Exception as exc:  # Google has the message, or may have: nobody can say
                raise MayHaveGoneError from exc
            if status == 401 and not last:
                self.session.expired()  # turned away at the door: once more, with a fresh token
                continue
            break
        if 200 <= status < 300:
            return
        if not 400 <= status < 500 or status == 408:  # "I had a problem" isn't "no"
            raise MayHaveGoneError
        try:
            self.session._result(status, answer)
        except MailConnectionError as exc:  # turned away, in Google's words: it didn't go
            raise NotReachedError(exc.message, exc.hint) from exc


class GmailApiMailbox:
    """Read-only: lists and fetches, never labels, moves or deletes."""

    def __init__(self, session: GmailSession) -> None:
        self.session = session

    def check(self) -> None:
        self.session.address()

    def fetch_since(self, since: date) -> Arrivals:
        # Gmail's `after:` is exclusive and by day, so ask from the day before. Inbox and spam,
        # matching what IMAP's INBOX would hold plus replies Gmail misfiled.
        after = (since - timedelta(days=1)).strftime("%Y/%m/%d")
        ids = self._list(f"after:{after} -in:sent -in:drafts -in:trash", spam=True)
        return Arrivals(ids, self._fetch, at_most=MAX_MESSAGES)

    def sent_letters(self) -> list[IncomingMail]:
        """Every letter Stealth sent from this account: they all carry "[Ref STL-...]".

        Gmail keeps a sent copy however the letter went, by Google sign-in or an app password.
        Only those count (`IncomingMail.sent`): anyone can send an email that says it's from the
        person. Callers check the reference properly; this only narrows the search.
        """
        query = 'in:sent from:me subject:"Ref STL" -in:drafts -in:trash'
        return [mail for mail in self.search(query, spam=False) if mail.sent]

    def search(self, query: str, *, spam: bool) -> list[IncomingMail]:
        """Every message matching a Gmail search, oldest first, never from the bin."""
        return list(Arrivals(self._list(query, spam=spam), self._fetch))

    def _list(self, query: str, *, spam: bool) -> list[str]:
        """Gmail's names for every message matching a search, oldest first. Only the names, so
        however many there are, all of them are known of."""
        ids: dict[str, None] = {}
        page, pages = "", set()
        while page not in pages:
            pages.add(page)
            params = {"q": query, "maxResults": str(PAGE_SIZE)}
            if spam:
                params["includeSpamTrash"] = "true"
            if page:
                params["pageToken"] = page
            listing = self.session.call("GET", f"messages?{urllib.parse.urlencode(params)}")
            for item in listing.get("messages", []):
                if "TRASH" not in item.get("labelIds", []):
                    ids[str(item["id"])] = None
            page = str(listing.get("nextPageToken", ""))
            if not page:
                break
        return list(reversed(ids))  # Gmail lists the newest first

    def _fetch(self, message_id: str) -> IncomingMail | None:
        """One message, whole, or None if it's in the bin, or was deleted since it was listed."""
        try:
            message = self.session.call("GET", f"messages/{message_id}?format=raw")
        except _NotThereError:
            return None
        labels = message.get("labelIds", [])
        if "TRASH" in labels:
            return None
        raw = base64.urlsafe_b64decode(message["raw"] + "==")
        return IncomingMail(
            raw=raw,
            thread_id=str(message.get("threadId", "")),
            mailbox_id=str(message.get("id", "")),
            sent="SENT" in labels,
        )

    # Rebuilding a lost profile (stealth.rebuild) ------------------------------------------------

    def thread(self, thread_id: str) -> list[IncomingMail]:
        """Every message in one Gmail conversation, such as a letter and the replies to it."""
        listing = self.session.call(
            "GET", f"threads/{urllib.parse.quote(thread_id)}?format=minimal"
        )
        found = []
        for item in listing.get("messages", []):
            mail = self._fetch(str(item["id"]))
            if mail is not None:
                found.append(mail)
        return found

    def replies_since(self, since: date, domains: list[str]) -> list[IncomingMail]:
        """Mail that may answer Stealth letters: quoting a case reference, or from one of these
        companies' domains. Not from you, spam included, never the bin."""
        after = (since - timedelta(days=1)).strftime("%Y/%m/%d")
        base = f"after:{after} -from:me -in:drafts -in:trash"
        queries = [f'{base} "STL"']
        for start in range(0, len(domains), 20):  # Gmail queries have a length limit
            chunk = " OR ".join(domains[start : start + 20])
            queries.append(f"{base} from:({chunk})")
        found: dict[bytes, IncomingMail] = {}
        for query in queries:
            for mail in self.search(query, spam=True):
                found.setdefault(mail.raw, mail)
        return list(found.values())


def finish_sign_in(
    sign_in: google_oauth.SignIn,
    callback: google_oauth.Callback,
    http: google_oauth.Http = google_oauth.https_request,
) -> tuple[str, str]:
    """(address, refresh token) once Google has answered, after proving Gmail really works.

    The address comes from Gmail itself, so it's the account the person actually signed in to,
    whatever they typed elsewhere.
    """
    if callback.code is None:
        raise google_oauth.explain(callback)
    tokens = google_oauth.exchange(sign_in, callback.code, http)
    session = GmailSession(sign_in.client, tokens.refresh_token, http)
    session._access = tokens.access_token
    return session.address(), tokens.refresh_token
