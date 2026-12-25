"""Turning an email as it arrived into something to read, without letting it do any harm.

Anyone can send an email, and Python's parser can be made to raise, or to work for minutes, by
one of a few kilobytes: it reads a Content-Type header again each time it's asked about, in time
that grows with the square of its length. So every email from outside goes through `parse`:

- it is looked over first as plain bytes, in time in proportion to its length. One that is
  bigger, longer or in more parts than any real one is refused before anything reads it;
- what a part says it is, is read once and kept;
- the parts, and how deep they go inside each other, are counted while it is being read.

`parse` can still raise, and so can reading any header of what it returns: Python's parser has
faults of its own. Whoever calls it treats any exception as "this email can't be read".
"""

from __future__ import annotations

import email.policy
import re
from collections.abc import Iterator
from email.feedparser import BytesFeedParser
from email.message import EmailMessage, Message
from typing import Any

from stealth.inbox.classifier import MAX_HTML

# Gmail takes 25 MB with the attachments, but a reply is a few kilobytes. One this big is
# somebody's data, sent as a file: it is kept whole, and the person opens it.
MAX_BYTES = 20 * 1024 * 1024
MAX_LINES = 400_000  # 20 MB of attachment is about 280,000
MAX_HEADERS = 1_000  # a well-travelled email has about a hundred
MAX_HEADER_LINE = 64 * 1024  # unfolded; "To" with a thousand people in it is the longest
MAX_CONTENT_HEADER = 2_000  # Content-Type and the like, unfolded; a long file name is a few hundred
MAX_SEMICOLONS = 40  # in one of those
MAX_QUOTES = 80  # in one of those, which take longest of all
# Reading one takes time that grows with the square of its length, so they are added up that way:
# this is 200 parts with 200 characters of headers each, or two of the longest.
MAX_CONTENT_WORK = 9_000_000
MAX_BOUNDARIES = 2_000  # lines that start with "--", which end one part and begin the next
MAX_PARTS = 200
MAX_DEPTH = 12  # parts inside parts, or emails inside emails
MAX_MARKS = 50_000  # "<"s, and lines, in the words to read; a long newsletter has 10,000

_CONTENT = re.compile(rb"(?im)^content-[^\n:]{0,60}:[^\n]*(?:\n[ \t][^\n]*)*")


_BOUNDARY = re.compile(rb"(?m)^--[^\n]*\n")
# What a part has to say it is for there to be more headers below its own.
_HOLDS_MORE = re.compile(rb"(?i)message|digest")


def _described(text: bytes) -> Iterator[bytes]:
    """The headers that say what each part is, wherever the parser would look for them: at the
    top, and after each boundary. In between is only text, whose lines can look the same (a
    style sheet's `content-visibility: auto`). Too many is no matter, but never too few, so
    from the first part that says it holds an email or a report, all of it is looked through."""
    starts = [0, *(match.end() for match in _BOUNDARY.finditer(text))]
    for start, following in zip(starts, [*starts[1:], len(text)], strict=True):
        if text.startswith(b"\n", start):
            continue  # nothing said about this part
        end = text.find(b"\n\n", start, following)
        end = following if end < 0 else end
        found = [match.group() for match in _CONTENT.finditer(text, start, end)]
        yield from found
        if any(_HOLDS_MORE.search(header) for header in found):
            yield from (match.group() for match in _CONTENT.finditer(text, end))
            return


class RefusedError(ValueError):
    """The email is like no real one, so nothing tried to read it."""


def _look_over(raw: bytes) -> None:
    if len(raw) > MAX_BYTES:
        raise RefusedError("too big")
    # The parser takes a lone CR for the end of a line as well.
    text = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if text.count(b"\n") > MAX_LINES:
        raise RefusedError("too many lines")
    if text.startswith(b"--") + text.count(b"\n--") > MAX_BOUNDARIES:
        raise RefusedError("too many parts")
    top = re.split(rb"\n(?![ \t])", text.partition(b"\n\n")[0])
    if len(top) > MAX_HEADERS or max(map(len, top)) > MAX_HEADER_LINE:
        raise RefusedError("headers too long")
    work = 0
    for header in _described(text):
        work += len(header) ** 2
        if (
            len(header) > MAX_CONTENT_HEADER
            or header.count(b";") > MAX_SEMICOLONS
            or header.count(b'"') > MAX_QUOTES
            or work > MAX_CONTENT_WORK
        ):
            raise RefusedError("a part's description is too long")


class _Email(EmailMessage):
    """An email that is only ever read: what a part says it is, is worked out once."""

    left_out = False  # its HTML can't be read, so what it says is never sure: see `texts`

    def __init__(self, policy: Any = None) -> None:
        super().__init__(policy)
        self._known: dict[str, Any] = {}

    def get(self, name: str, failobj: Any = None) -> Any:
        key = name.lower()
        if not key.startswith("content-"):
            return super().get(name, failobj)
        if key not in self._known:
            self._known[key] = super().get(name)
        found = self._known[key]
        return failobj if found is None else found


class _Parser(BytesFeedParser):
    parts = 0

    def _new_message(self) -> None:  # called for each part, with those it is inside on the stack
        self.parts += 1
        if self.parts > MAX_PARTS:
            raise RefusedError("too many parts")
        if len(self._msgstack) >= MAX_DEPTH:  # type: ignore[attr-defined]
            raise RefusedError("parts too deep inside each other")
        super()._new_message()  # type: ignore[misc]


def parse(raw: bytes) -> _Email:
    """The email. Raises, with an exception of any kind, if it can't or shouldn't be read."""
    _look_over(raw)
    parser = _Parser(_Email, policy=email.policy.default)
    parser.feed(raw)
    message = parser.close()
    if not isinstance(message, _Email):  # it is always one: that is what the parser was given
        raise RefusedError("not an email")
    return message


def texts(message: Message) -> list[tuple[str, str]]:
    """The readable parts, each as (kind, words). Between them they are cut off just past
    `MAX_HTML`, which tells whoever reads them that there was more. One that is nothing but tags
    or blank lines takes the longest to read: then only the plain text is given, and `left_out`
    says so, or if there is none, or that is as bad, it raises."""
    left = MAX_HTML + 1
    found = []
    for part in message.walk():
        kind = part.get_content_type()
        if kind == "message/delivery-status":
            # The parser splits this into header blocks, so join them back into text.
            blocks = part.get_payload()
            lines = [
                f"{name}: {value}"
                for block in (blocks if isinstance(blocks, list) else [])
                if isinstance(block, Message)
                for name, value in block.raw_items()
            ]
            text = "\n".join(lines)
        elif kind.startswith("text/"):
            payload = part.get_payload(decode=True)
            if not isinstance(payload, bytes):
                continue
            text = payload.decode(errors="replace")
        else:
            continue
        found.append((kind, text[:left]))
        left -= min(left, len(text))
    if not _too_many_marks(found):
        return found
    plain = [(kind, text) for kind, text in found if kind != "text/html"]
    if _too_many_marks(plain) or not any(text.strip() for _kind, text in plain):
        raise RefusedError("too many tags or lines")
    if isinstance(message, _Email):
        message.left_out = True
    return plain


def _too_many_marks(found: list[tuple[str, str]]) -> bool:
    return any(sum(text.count(mark) for _kind, text in found) > MAX_MARKS for mark in "<\n")


# Without reading it ------------------------------------------------------------------------------


def top_header(raw: bytes, name: str) -> str:
    """The first header called `name`, as it arrived, from the email's first lines alone. For an
    email nothing should try to read: never raises, and takes no time to speak of."""
    top = raw[:MAX_HEADER_LINE].replace(b"\r\n", b"\n").partition(b"\n\n")[0]
    for line in re.split(rb"\n(?![ \t])", top):
        key, colon, value = line.partition(b":")
        if colon and key.strip().lower() == name.lower().encode():
            return " ".join(value[:2_000].decode("latin-1").split())
    return ""


def top_sender(raw: bytes) -> str:
    """The address that email says it is from, roughly: only ever to show the email to somebody."""
    value = top_header(raw, "From")
    found = re.findall(r"[\w.+=-]{1,64}@[A-Za-z0-9.-]{1,253}", value)
    named = re.findall(r"<([\w.+=-]{1,64}@[A-Za-z0-9.-]{1,253})>", value)
    return str((named or found or [""])[-1]).lower().rstrip(".")
