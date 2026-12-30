"""Who really sent an email, and whether it was sent to this person.

Everything here reads a header exactly as it arrived. Python's modern email parser decodes
"encoded words" (`=?utf-8?b?...?=`) wherever it finds them, and a mail provider repeats parts of
the sender's own address inside the header it adds: decoded, those parts can close a comment and
write a verdict of their own. So no header that decides anything is ever decoded, and anything
unusual in one means no.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses
from typing import Any

from stealth.custom.email_extract import registrable
from stealth.inbox.classifier import PUBLIC_MAIL

# What is known about a reply's sender, kept with the reply.
CONFIRMED = "confirmed"  # the mail provider vouches for the company's own domain
UNCONFIRMED = "unconfirmed"  # the provider could have, and didn't
FAILED = "failed"  # the provider says a check failed
UNCHECKED = "unchecked"  # a mailbox whose provider's checks can't be told from forged ones

MAX_HEADER = 10_000  # characters; a real one is a few hundred

# Sites and hosts where anyone can have a name of their own.
SHARED = frozenset(
    [
        "github.io",
        "web.app",
        "pages.dev",
        "netlify.app",
        "vercel.app",
        "herokuapp.com",
        "azurewebsites.net",
        "cloudfront.net",
        "amazonaws.com",
        "blogspot.com",
        "wixsite.com",
        "hubspotpagebuilder.com",
        "hs-sites.com",
        "firebaseapp.com",
        "appspot.com",
        "wordpress.com",
        "gitlab.io",
        "workers.dev",
        "onrender.com",
        "surge.sh",
        "sites.google.com",
        "weebly.com",
        "squarespace.com",
        "notion.site",
        "readthedocs.io",
        "zendesk.com",
        "freshdesk.com",
        "helpscoutapp.com",
        "carrd.co",
        "godaddysites.com",
        "framer.website",
        "myshopify.com",
        "webflow.io",
        "windows.net",  # Azure's web and file hosting
        "onetrust.com",  # each customer's privacy forms
    ]
)


def under(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def on(host: str, domains: Iterable[str]) -> bool:
    """Whether `host` is one of the company's `domains`, or a name under one. Where anyone can
    have a name of their own (web hosts, mail providers), only the exact name listed counts,
    even for the company that runs the service."""
    host, domains = host.lower(), {d.lower() for d in domains}
    if host in domains:
        return True
    if "xn--" in host or under(host, SHARED) or PUBLIC_MAIL.fullmatch(host):
        return False
    return any(host.endswith("." + d) for d in domains)


def site_of(domain: str) -> str:
    """The whole website a name belongs to, for matching: "acme.co.uk" for "privacy.acme.co.uk".
    Where anyone can have a name of their own it is that name: the rest is their neighbours'."""
    domain = domain.lower().strip(".")
    shared = max((s for s in SHARED if domain.endswith("." + s)), key=len, default="")
    if not shared:
        return registrable(domain)
    return domain.removesuffix("." + shared).rpartition(".")[2] + "." + shared


def raw_headers(message: Message, name: str) -> list[str]:
    """Every header called `name`, top first, as it arrived: nothing decoded, folds undone."""
    return [
        re.sub(r"[ \t\r\n]+", " ", _readable(str(value))).strip()
        for key, value in message.raw_items()
        if key.lower() == name.lower()
    ]


def _readable(value: str) -> str:
    """Bytes the parser couldn't take as text, as the letters they are, or a mark if none."""
    try:
        value.encode()
    except UnicodeEncodeError:
        return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return value


def subject(message: Message) -> str:
    """The subject as a person reads it. Never raises: an odd one is shown as it arrived."""
    return shown(message, "Subject")


def shown(message: Message, name: str) -> str:
    """The first header called `name`, only to show. Never raises, as `subject`."""
    value = raw_header(message, name)[:MAX_HEADER]
    with suppress(HeaderParseError, LookupError, ValueError):
        value = _readable(str(make_header(decode_header(value))))
    return " ".join(value.split())


def raw_header(message: Message, name: str) -> str:
    """The first header called `name`, or nothing."""
    return next(iter(raw_headers(message, name)), "")


FAILED_CHECK = re.compile(r"\b(spf|dkim|dmarc)\s*=\s*(fail|softfail|permerror)\b", re.I)


def _results(value: str) -> str:
    server, _, results = value.partition(";")
    return results if re.fullmatch(r"[\w.-]+(?:\s+\d+)?", server.strip(), re.ASCII) else ""


def checks_failed(
    headers: Message | None, domains: Iterable[str] = (), authserv: Iterable[str] = ()
) -> bool:
    """Whether a check says this email isn't from the company.

    `authserv`: the names the provider signs its own checks with. With one, only its header is
    read, the top one, as the sender may have written the rest. SPF fails for any email that was
    forwarded, and a mailing service's own signature may be broken: neither says anything about
    the company. So it's a failure when DMARC fails, or when the company's own signature does and
    no other of its signatures passes.
    With none, there is nothing better to go by, and a failure in any header counts, except of
    SPF where the same header has DMARC or the company's own signature pass. That only spares an
    honest email a warning: with no provider to believe, nothing is ever vouched for (`check`)."""
    if headers is None:
        return False
    if not frozenset(authserv):
        return any(
            _failed_somewhere(_results(value), domains)
            for value in raw_headers(headers, "Authentication-Results")
        )
    results = _top_results(headers, authserv)
    if re.search(r"\bdmarc\s*=\s*fail\b", results):
        return True
    names = {d for d in domains if not PUBLIC_MAIL.fullmatch(d.lower())}
    signed = [
        (fields[0][1], on(domain, names))
        for fields in _clauses(results) or []
        if fields and fields[0][0] == "dkim" and (domain := _signer(fields))
    ]
    broken = any(verdict in ("fail", "permerror") and theirs for verdict, theirs in signed)
    return broken and ("pass", True) not in signed


def _failed_somewhere(results: str, domains: Iterable[str]) -> bool:
    failed = {match.group(1).lower() for match in FAILED_CHECK.finditer(results)}
    if failed != {"spf"}:
        return bool(failed)
    names = {d for d in domains if not PUBLIC_MAIL.fullmatch(d.lower())}
    return not any(
        fields[0] == ("dmarc", "pass")
        or (fields[0] == ("dkim", "pass") and (domain := _signer(fields)) and on(domain, names))
        for fields in _clauses(results.lower()) or []
        if fields
    )


def _top_results(headers: Message, authserv: Iterable[str]) -> str:
    """The person's own provider's results, in lower case, or nothing if its header isn't on top
    or isn't plain text."""
    value = raw_header(headers, "Authentication-Results").lower()
    if len(value) > MAX_HEADER or not (value.isascii() and value.isprintable()):
        return ""
    if "=?" in value:  # an encoded word: only ever the sender's doing
        return ""
    server, _, results = value.partition(";")
    name = re.fullmatch(r"([\w.-]+)(?:\s+\d+)?", server.strip(), re.ASCII)
    return results if name and name.group(1) in {a.lower() for a in authserv} else ""


def _signer(fields: list[tuple[str, str]]) -> str | None:
    """The domain a DKIM result is about ("" if it names none), or None if it names two. Gmail
    writes the identity (header.i); if the signing domain (header.d) is there too, they agree."""
    said = dict(fields[1:])
    identity, domain = said.get("header.i", "").rpartition("@")[2], said.get("header.d", "")
    if identity and domain and not under(identity, [domain]):
        return None
    return identity or domain


_ADDRESS = re.compile(r"[a-z0-9._+=@-]{1,254}")
# The values a provider puts in quotes, and all that may be inside: a signature's tag, with a "/"
# or "+" in it, and an address. No quote, backslash, bracket, semicolon or space can be.
_QUOTED = {
    "header.b": re.compile(r"[a-z0-9+/=]{1,16}"),
    "smtp.mailfrom": _ADDRESS,
    "smtp.helo": _ADDRESS,
    "header.from": _ADDRESS,
    "header.i": _ADDRESS,
}


def _clauses(results: str) -> list[list[tuple[str, str]]] | None:
    """The results (in lower case, folds undone) as the (name, value) pairs between semicolons,
    read once from start to end. None if anything in them isn't exactly as a provider writes it.

    A quote is allowed only right after the "=" of a value listed in `_QUOTED`, and what it
    holds is that value and nothing else. Comments count as a space. A quote or a backslash in
    one means no: brackets inside quotes still close a comment, which is how a sender's own
    address, repeated there, could end it early and write a verdict."""
    clauses: list[list[tuple[str, str]]] = [[]]
    word, depth = "", 0
    quoted: str | None = None  # the value being read, inside its quotes
    closed = False  # a quote has just ended: only a space, comment or semicolon may follow
    ended = False  # a semicolon has just gone: a provider always puts a space after one
    for char in results + " ":
        if ended and char != " ":
            return None
        ended = False
        if depth:
            if char in '"\\':
                return None
            depth += (char == "(") - (char == ")")
        elif quoted is not None:
            if char != '"':
                quoted += char
                continue
            allowed = _QUOTED.get(word[:-1])
            if allowed is None or not allowed.fullmatch(quoted):
                return None
            clauses[-1].append((word[:-1], quoted))
            word, quoted, closed = "", None, True
        elif char in " (;":
            if word:
                name, _, value = word.partition("=")
                if not name or not value:
                    return None
                clauses[-1].append((name, value))
            word, closed = "", False
            depth = int(char == "(")
            if char == ";":
                clauses.append([])
                ended = True
        elif closed or char in ")\\":
            return None
        elif char == '"':
            if word.find("=") != len(word) - 1:
                return None
            quoted = ""
        else:
            word += char
    return None if depth or quoted is not None else clauses


def from_address(message: Message) -> str:
    """The one address in the one From header, or nothing if there isn't exactly one of each."""
    values = raw_headers(message, "From")
    if len(values) != 1 or len(values[0]) > MAX_HEADER:
        return ""
    value = re.sub(r'"(?:[^"\\]|\\.)*"', "", values[0])  # a quoted display name
    value = re.sub(r"\([^()]*\)", "", value).strip()
    named = re.fullmatch(r"[^<>()\",;:@]*<([^<>]*)>", value)
    address = (named.group(1) if named else value).strip().lower()
    ok = re.fullmatch(r"[^\s<>()\",;:@\\]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", address)
    return address if ok else ""


_PROPERTIES = {"dkim": {"header.d", "header.i"}, "dmarc": {"header.from"}}


def vouched_for(
    headers: Message | None, domains: Iterable[str], authserv: Iterable[str] = ()
) -> bool:
    """Whether the person's mail provider says this email is from the company.

    Two things, both needed: DKIM or DMARC passed for one of the company's `domains`, and the
    email's own From address is on them too. (A company that sends mail for its customers signs
    theirs as well as its own.)

    `authserv`: the names the provider signs its own checks with (`providers.authserv_ids`).
    Only the top header counts, and only under one of those names: where a provider adds none of
    its own, the top one is whatever the sender wrote. With no names, nothing is vouched for.
    """
    if headers is None:
        return False
    # Anyone can have an address at a mail provider, so its domain vouches for nobody.
    domains = {d for d in domains if not PUBLIC_MAIL.fullmatch(d.lower())}
    if not on(from_address(headers).rpartition("@")[2], domains):
        return False
    clauses = _clauses(_top_results(headers, authserv))
    if clauses is None:
        return False
    if not clauses[-1]:
        clauses.pop()  # a semicolon at the end
    matched = False
    methods = []
    for fields in clauses:
        if not fields or not re.fullmatch(r"[a-z][\w-]*=[a-z]+", "=".join(fields[0])):
            return False
        method, verdict = fields[0]
        if method == "dkim" and ("spf" in methods or _signer(fields) is None):
            return False  # signatures come first: one after the sender's own words is theirs
        methods.append(method)
        seen = set()
        for key, value in fields[1:]:
            if key in seen or not re.fullmatch(r"reason|[\w-]+\.[\w-]+", key):
                return False
            seen.add(key)
            if verdict == "pass" and key in _PROPERTIES.get(method, set()):
                if not _ADDRESS.fullmatch(value) or value.count("@") > int(key == "header.i"):
                    return False
                domain = value.rsplit("@", 1)[-1]
                if not re.fullmatch(r"[\w-]+(?:\.[\w-]+)*", domain, re.ASCII):
                    return False
                matched |= on(domain, domains)
    # A provider gives one SPF and one DMARC verdict. A second is something slipped in.
    return matched and methods.count("spf") <= 1 and methods.count("dmarc") <= 1


def sent_to(message: Message, own: Iterable[str]) -> bool:
    """Whether the one To header names one of the person's `own` addresses. A company's genuine,
    signed email to somebody else can be sent on to them: its signature still holds, even with a
    Cc or a second To added on the way, as a signature seldom covers a header that wasn't there."""
    values = raw_headers(message, "To")
    if len(values) != 1 or len(values[0]) > MAX_HEADER:
        return False
    named = {address.lower() for _name, address in getaddresses(values) if address}
    return not named.isdisjoint(a.strip().lower() for a in own if a.strip())


def check(message: Message, domains: Iterable[str], authserv: Iterable[str]) -> str:
    """What is known about who sent this: one of the four words above."""
    authserv = frozenset(authserv)
    if checks_failed(message, domains, authserv):
        return FAILED
    if not authserv:
        return UNCHECKED
    return CONFIRMED if vouched_for(message, domains, authserv) else UNCONFIRMED


@dataclass(frozen=True)
class Origin:
    """What is known about where a reply came from, kept with it."""

    proven: bool = False  # it answers our letter: threaded to it, or quoting the reference
    tied: bool = False  # it's about the request: proven, or the company's form was sent lately
    sender: str = ""  # one of the four words above, or nothing for a reply stored before them
    addressed: bool = False  # to one of the person's own addresses
    earlier: bool = False  # sent before the letter it would be an answer to went
    # It answers the newest letter, as far as anybody can tell: only for whether that one arrived.
    # What a reply says counts by when it was written (`earlier`), whichever letter's thread it is
    # on: companies answer on old ones, and what they say now is about now.
    latest: bool = False
    named: bool = False  # it carries the newest letter's own Message-ID, which only it had
    # An earlier version (to 0.5.2) took it to answer a question about whether a letter arrived.
    # The question stays closed, though today's rules might ask more of the reply.
    closed: bool = False

    @classmethod
    def of(cls, stored: Mapping[str, Any]) -> Origin:
        proven, trusted = bool(stored.get("proven")), bool(stored.get("trusted"))
        return cls(
            proven,
            bool(stored.get("tied", proven or trusted)),
            str(stored.get("sender", "")),
            bool(stored.get("addressed")),
            bool(stored.get("earlier")),
            bool(stored.get("latest")),
            bool(stored.get("named")),
            bool(stored.get("closed", cls.closed_before(stored))),
        )

    @staticmethod
    def closed_before(stored: Mapping[str, Any]) -> bool:
        """Whether the version that kept this reply took it to show that a letter arrived. (Those
        that did kept no `named`.) `reread.check_old_replies` settles it for good."""
        return (
            "named" not in stored
            and bool(stored.get("proven"))
            and not stored.get("earlier")
            and stored.get("sender") != FAILED
        )

    def stored(self) -> dict[str, object]:
        return {
            "proven": self.proven,
            "tied": self.tied,
            "sender": self.sender,
            "addressed": self.addressed,
            "trusted": self.trusted,
            "earlier": self.earlier,
            "latest": self.latest,
            "named": self.named,
            "closed": self.closed,
        }

    @property
    def trusted(self) -> bool:
        """The sender is vouched for, and the email is to the person, about the request."""
        return self.tied and self.sender == CONFIRMED and self.addressed and not self.earlier

    @property
    def counts(self) -> bool:
        """Whether Stealth may act on what it says without asking. Quoting a reference proves
        nothing about who wrote it, so where the provider checks senders, its word is needed.
        What isn't known counts as no: a reply kept before Stealth looked at who sent it is
        checked first (`reread.check_old_replies`)."""
        if self.sender not in (CONFIRMED, UNCHECKED) or self.earlier:
            return False  # an answer to last time's request says nothing about this one
        return self.proven and self.addressed

    @property
    def shows_it_arrived(self) -> bool:
        """Whether it shows that the newest letter reached somebody. One that carries that
        letter's Message-ID does, whoever it is to and whether or not anything vouches for it:
        nobody else had that. One that only quotes the reference has to count by itself."""
        if self.earlier or self.sender == FAILED:
            return False
        return self.named or (self.counts and self.latest)

    @property
    def warning(self) -> str:
        """What to tell the person beside the email, or nothing."""
        if self.sender == FAILED:
            return "This email failed its sender checks. It may not be from them."
        if self.sender == UNCONFIRMED:
            return "Stealth couldn't confirm who sent this."
        if self.earlier:
            return "This email was sent before your latest letter to them."
        if not self.sender or (self.sender == UNCHECKED and not self.proven):
            return "Stealth can't tell whether this is from them."
        if not self.addressed:
            return "This email wasn't addressed to you."
        if self.sender == CONFIRMED and not self.tied:
            return "Stealth couldn't match this to your request."
        return ""
