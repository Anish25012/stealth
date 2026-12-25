"""Who really sent an email, and whether it was sent to this person.

Everything here reads a header exactly as it arrived. Python's modern email parser decodes
"encoded words" (`=?utf-8?b?...?=`) wherever it finds them, and a mail provider repeats parts of
the sender's own address inside the header it adds: decoded, those parts can close a comment and
write a verdict of their own. So no header that decides anything is ever decoded, and anything
unusual in one means no.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from email.message import Message
from email.utils import getaddresses

from stealth.inbox.classifier import PUBLIC_MAIL

# What is known about a reply's sender, kept with the reply.
CONFIRMED = "confirmed"  # the mail provider vouches for the company's own domain
UNCONFIRMED = "unconfirmed"  # the provider could have, and didn't
FAILED = "failed"  # the provider says a check failed
UNCHECKED = "unchecked"  # a mailbox whose provider's checks can't be told from forged ones
WARNINGS = {
    FAILED: "This email failed its sender checks. It may not be from them.",
    UNCONFIRMED: "Stealth couldn't confirm who sent this.",
}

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


def raw_headers(message: Message, name: str) -> list[str]:
    """Every header called `name`, top first, as it arrived: nothing decoded, folds undone."""
    return [
        " ".join(str(value).split())
        for key, value in message.raw_items()
        if key.lower() == name.lower()
    ]


def raw_header(message: Message, name: str) -> str:
    """The first header called `name`, or nothing."""
    return next(iter(raw_headers(message, name)), "")


FAILED_CHECK = re.compile(r"\b(spf|dkim|dmarc)\s*=\s*(fail|softfail|permerror)\b", re.I)


def _results(value: str) -> str:
    server, _, results = value.partition(";")
    return results if re.fullmatch(r"[\w.-]+(?:\s+\d+)?", server.strip(), re.ASCII) else ""


def checks_failed(headers: Message | None) -> bool:
    return headers is not None and any(
        FAILED_CHECK.search(_results(value))
        for value in raw_headers(headers, "Authentication-Results")
    )


def _bare(results: str) -> str | None:
    """The results with comments dropped. None if a bracket is left open, or closes nothing."""
    kept: list[str] = []
    depth = 0
    for char in results:
        if char == "(":
            depth += 1
            kept.append(" ")
        elif char == ")":
            depth -= 1
            if depth < 0:
                return None
        elif not depth:
            kept.append(char)
    return None if depth else "".join(kept)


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
    value = raw_header(headers, "Authentication-Results").lower()
    # Quotes, backslashes and encoded words only ever come from the sender's own address, or
    # from a signature with a "+" or "/" in it. Which of the two isn't worth guessing.
    if len(value) > MAX_HEADER or not value.isascii() or re.search(r'=\?|"|\\', value):
        return False
    server = re.fullmatch(r"([\w.-]+)(?:\s+\d+)?", value.partition(";")[0].strip(), re.ASCII)
    if server is None or server.group(1) not in {a.lower() for a in authserv}:
        return False
    results = _bare(value.partition(";")[2])
    if results is None:
        return False
    matched = False
    methods = []
    for clause in results.strip().removesuffix(";").split(";"):
        fields = re.sub(r"\s*=\s*", "=", clause).split()
        if not fields or not re.fullmatch(r"[a-z][\w-]*=[a-z]+", fields[0]):
            return False
        method, verdict = fields[0].split("=")
        methods.append(method)
        seen = set()
        for field in fields[1:]:
            if not re.fullmatch(r"(?:reason|[\w-]+\.[\w-]+)=[^\s;]+", field):
                return False
            key, value = field.split("=", 1)
            if key in seen:
                return False
            seen.add(key)
            if verdict == "pass" and key in _PROPERTIES.get(method, set()):
                if value.count("@") > int(key == "header.i"):
                    return False
                domain = value.rsplit("@", 1)[-1]
                if not re.fullmatch(r"[\w-]+(?:\.[\w-]+)*", domain, re.ASCII):
                    return False
                matched |= on(domain, domains)
    # A provider gives one SPF and one DMARC verdict. A second is something slipped in.
    return matched and methods.count("spf") <= 1 and methods.count("dmarc") <= 1


def sent_to(message: Message, own: Iterable[str]) -> bool:
    """Whether To or Cc names one of the person's `own` addresses. A company's genuine, signed
    email to somebody else can be sent on to them: its signature still holds."""
    values = [*raw_headers(message, "To"), *raw_headers(message, "Cc")]
    if sum(map(len, values)) > MAX_HEADER:
        return False
    named = {address.lower() for _name, address in getaddresses(values) if address}
    return not named.isdisjoint(a.strip().lower() for a in own if a.strip())


def check(message: Message, domains: Iterable[str], authserv: Iterable[str]) -> str:
    """What is known about who sent this: one of the four words above."""
    authserv = frozenset(authserv)
    if checks_failed(message):
        return FAILED
    if not authserv:
        return UNCHECKED
    return CONFIRMED if vouched_for(message, domains, authserv) else UNCONFIRMED
