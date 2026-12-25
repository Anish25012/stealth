"""Following a company's "click to confirm your request" link, on Autopilot, only when it's safe.

A link is opened only if all of these hold:

- the sender is vouched for: the person's own mail provider says, in the Authentication-Results
  header it stamps itself, that DKIM or DMARC passed for the company's own domain, and no check
  failed. Quoting our reference or answering our letter proves nothing about who wrote it;
- the email is tied to the request: it answers our letter (threaded, or quotes the case
  reference), or the company's web form was sent, or may have been, in the last 14 days;
- its own words are about a removal, erasure, opt-out or data request, and nothing in it is about
  an account, a newsletter, or cancelling;
- one clear HTTPS link, optionally through a listed email service, ends on the company's own site,
  at a checked public address, and never leaves the site once there;
- the link hasn't been opened before.

A page counts as "confirmed" only when it says so plainly, about the request, and asks for nothing
more. A page with a single unambiguous confirm button may have it pressed, when the page says that
is what the button does. Anything else goes to the person, and a robot check always does.
"""

from __future__ import annotations

import hashlib
import re
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass
from email.message import Message
from functools import partial
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from ipaddress import IPv6Address, ip_address
from threading import BoundedSemaphore, Thread
from typing import TypeVar
from urllib.parse import unquote, urlencode, urljoin, urlsplit

from stealth.core import tls
from stealth.inbox.classifier import PUBLIC_MAIL

_REDIRECTS = {301, 302, 303, 307, 308}
TIMEOUT = 20
MAX_BYTES = 256 * 1024
MAX_PIECES = 20_000  # tags, and the stretches of text between them
MAX_PARTS = 40_000  # words, quotes and slashes: at most this many attributes in one tag
MAX_WORDS = 40_000  # characters of text in sight; a confirmation page has a few hundred
MAX_SENTENCE = 2_000
USER_AGENT = "Stealth (data-removal requests; one confirmation visit)"

# What a confirmation link looks like, as opposed to the privacy policy, the logo or unsubscribe.
CONFIRM_URL = re.compile(
    r"verif|confirm|validat|activat|token|optout|opt-out|opt_out|suppress|remov|complete",
    re.IGNORECASE,
)
NOT_CONFIRM_URL = re.compile(r"unsubscribe|privacy-policy|privacy_policy|/terms|/help", re.I)
# Held back in this version, for everyone, until this file's second safety review has passed
# them: a link that starts on another site's tracking address (HubSpot and the like), and
# pressing a confirmation button on the page. Nothing in the app can switch either on. With
# both off, the only site ever visited is the company's own, as in 0.4.1. A link stopped at the
# held-back step is recorded as `held`, apart from those refused for a reason of their own.
# Either way the reply goes to the person to read.
RELAYS_ALLOWED = False
PRESS_ALLOWED = False

# Service-operated tracking zones only. Branded tracking hosts and services without
# a known dedicated click zone need an explicit per-company entry.
RELAYS: frozenset[str] = frozenset(
    {
        "hubspotlinks.com",
        "hslinks.com",  # HubSpot
        "sendgrid.net",
        "list-manage.com",
        "mandrillapp.com",  # SendGrid, Mailchimp
        "mailgun.org",
        "spgo.io",
        "awstrack.me",  # Mailgun, SparkPost, SES/Pinpoint
        "click.exacttarget.com",
        "customeriomail.com",
        "klclick.com",  # SFMC, Customer.io, Klaviyo
        "sendibt2.com",
        "pstmrk.it",
        "mjt.lu",
        "r20.rs6.net",  # Brevo, Postmark, Mailjet, Constant Contact
    }
)
_SHARED = frozenset(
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

ROBOT_CHECK = re.compile(
    r"captcha|turnstile|challenge-platform|challenges\.cloudflare\.com|just a moment|cf-chl|"
    r"arkoselabs|geetest|datadome|perimeterx|press and hold|awswaf|aws-waf-token|"
    r"_abck|verify you are human|are you a robot|not a robot|unusual traffic|security check",
    re.I,
)


def _set(words: str) -> frozenset[str]:
    return frozenset(words.split())


# What a page must say to count as confirmed, twice over: `DONE` is the broad test, on the whole
# page's words, and `_SAYS_SO` then wants one sentence that is about the request itself.
DONE = re.compile(
    r"\b(?:has been (?:confirmed|verified|validated|received|submitted|processed|completed)|"
    r"is (?:now )?(?:confirmed|verified|complete)|"
    r"we have (?:confirmed|verified|received|processed) (?:your|the) "
    r"(?:request|email|address|identity)|successfully (?:confirmed|verified|submitted)|"
    r"thank you for (?:confirming|verifying)|"
    r"you have (?:been )?(?:successfully )?(?:opted out|unsubscribed|removed)|"
    r"your (?:data|information|details|record|listing) "
    r"(?:has|have) been (?:deleted|removed|erased))\b",
    re.I,
)
_NEGATIVE = re.compile(
    r"\b(?:not|unable|cannot|couldn't|could not|failed|expired|invalid|error|no longer valid|"
    r"yet to|pending|in order to|to confirm|please confirm|click|must|need to|never|"
    r"\w+n't)\b",
    re.I,
)
_BROKEN = re.compile(r"\b(?:expired|invalid|error|no longer valid)\b", re.I)
_CONDITIONAL = re.compile(
    r"\b(?:if|once|when|whenever|after|until|unless|before|as soon as|in order to|should)\b"
)

# The request itself, in the words companies use for it.
_ABOUT = re.compile(
    r"\b(?:removals?|remov(?:e|ed|ing)|erasures?|eras(?:e|ed|ing)|deletions?|delet(?:e|ed|ing)|"
    r"opt(?:ed|ing)?[- ]?outs?|suppress(?:ion|ed)?|right to be forgotten|"
    r"(?:privacy|gdpr|data|data protection|personal (?:data|information)|(?:data )?subject"
    r"(?: access)?)(?: \w+)? requests?)\b"
)
_KIND = (
    r"(?:(?:removal|erasure|deletion|delete|opt[- ]?out|suppression|data|personal|information|"
    r"privacy|gdpr|protection|subject|access|online) ){0,4}"
)
_NOUN = r"(?:request|removal|erasure|deletion|opt[- ]?out|suppression)"
_REQUEST = rf"(?:your|the|this) {_KIND}{_NOUN}"
_EMAIL = r"(?:your|the|this) e-?mail(?: address)?"
_NOW = r"(?:has|have) (?:now )?been (?:successfully )?"
_SAYS_SO = [
    re.compile(pattern)
    for pattern in (
        # A request "for a quote" is another matter: see `_says_so`.
        rf"\b{_REQUEST}(?P<what> (?:to|for|of|about) .{{1,80}}?)? (?:{_NOW}(?:confirmed|verified|"
        r"validated|received|submitted|processed|completed)|is (?:now )?(?:confirmed|verified|"
        r"complete))\b",
        rf"\b(?:we have (?:confirmed|verified|received|processed)|successfully (?:confirmed|"
        rf"verified|submitted)|thank you for (?:confirming|verifying)) {_REQUEST}\b"
        r"(?P<what> (?:to|for|of|about) .{1,80})?",
        r"\byou have (?:been )?(?:successfully )?opted out\b|"
        r"\byou have been (?:successfully )?removed\b",
        r"\byour (?:data|information|details|record|listing) (?:has|have) been "
        r"(?:deleted|removed|erased)\b",
    )
]
_EMAIL_SO = re.compile(
    rf"\b{_EMAIL} (?:{_NOW}(?:confirmed|verified|validated)|is (?:now )?(?:confirmed|verified))\b|"
    rf"\b(?:we have (?:confirmed|verified)|successfully (?:confirmed|verified)|"
    rf"thank you for (?:confirming|verifying)) {_EMAIL}\b"
)
# The page still wants something, so nothing on it is finished.
_STILL_ASKS = re.compile(
    r"\b(?:please|must|need to|have to|required to)(?: \w+){0,2} (?:confirm|verify|click|press|"
    r"check your (?:e-?mail|inbox)|enter|upload|sign in|log in|complete|submit)\b"
)

# Words that make an email, a link or a page about something other than the request.
_CANCELS = (
    r"\bcancel\w*|\bwithdr[ae]w\w*|\bchang\w+ (?:your |my )?mind\b|"
    r"\bkeep(?:ing)?\b(?! this (?:e-?mail|message|page|reference)\b)|"
    r"\b(?:stop\w*|undo|reverse|revoke)(?: \w+){0,3} (?:requests?|removal|erasure|deletion|"
    r"opt[- ]?out)\b|"
    r"\b(?:restore|reinstate|retain)(?: \w+){0,3} (?:data|details|information|listing|records?)\b"
)
_ACCOUNTS = (
    r"(?<!into )\baccounts?\b|\bactivat\w+|\bpasswords?\b|\bsign(?:ing)?[- ]?up\b|"
    r"(?<!open )(?<!edited )(?<!electoral )\bregister(?:ing)?\b|"
    r"\bregistration\b(?! (?:number|no)\b)"
)
_SIGNS_UP = r"\bsubscri\w*|\bnewsletters?\b|\bopt(?:ing|ed)?[- ]?in\b|\boffers\b"
_MARKETS = rf"{_SIGNS_UP}|\bmarketing\b|\bpartners?\b|\bpromotion\w*|\badvertis\w*"
_CHARGES = (
    r"\b(?:pay|paying|paid|payments?|cards?|prices?|pricing|fees?)\b|(?<!free of )\bcharg\w+|"
    r"[£$€]\s?\d|\b\d+(?:\.\d\d)? ?(?:gbp|eur|usd|pounds)\b"
)
_WELCOMES = r"(?<!you are )(?<!you're )(?<!most )\bwelcome\b|\bstart receiving\b|\bjoin our\b"
Topics = tuple[tuple[re.Pattern[str], str], ...]
_WRONG_EMAIL: Topics = (
    (re.compile(_CANCELS), "cancelling the request or keeping your data"),
    (re.compile(_ACCOUNTS), "an account"),
    (re.compile(f"{_SIGNS_UP}|{_WELCOMES}"), "signing up for something"),
)
_WRONG_PAGE: Topics = (
    *_WRONG_EMAIL[:2],
    (re.compile(_MARKETS), "marketing"),
    (re.compile(_CHARGES), "a payment"),
)
_WRONG_DONE = re.compile(
    rf"{_CANCELS}|{_ACCOUNTS}|{_SIGNS_UP}|{_CHARGES}|\bunsubscri\w*|\borders?\b|\bbookings?\b|"
    r"\bpurchases?\b|\bmembership\b|\bappointments?\b"
)
# The same, for an address, a field's name or its value, where words run together
# ("emailOptIn", "/deletion/cancel"). The short ones count only as a word of their own.
_WRONG_IN_NAMES = _set(
    "cancel withdraw keepmy keepdata account activat password register registration signup "
    "subscri newsletter marketing optin offers partner promotion advertis payment consent"
)
_WRONG_ALONE = _set(
    "keep stop undo reverse revoke restore reinstate retain decline reject deny pay paid card "
    "charge price fee join promo"
)


def _flat(text: str) -> str:
    return " ".join(text.lower().replace("\u2019", "'").split())


def _wrong_topic(text: str, topics: Topics) -> str | None:
    flat = _flat(text)
    return next((what for pattern, what in topics if pattern.search(flat)), None)


def _wrong_name(name: str) -> bool:
    name = unquote(name)
    words = {w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", name)}
    joined = re.sub(r"[^a-z]", "", name.lower())
    return bool(words & _WRONG_ALONE) or any(w in joined for w in _WRONG_IN_NAMES)


def _sentences(text: str) -> list[str]:
    """One per sentence, never running on from one block of the page into the next."""
    found = (
        _flat(s) for line in text.split("\n") for s in re.split(r"(?<![.!?])[.!?]+(?:\s|$)", line)
    )
    return [s for s in found if s]


def _says_so(sentence: str) -> bool:
    for pattern in _SAYS_SO:
        match = pattern.search(sentence)
        if match:
            what = match.groupdict().get("what")
            return not what or _ABOUT.search(what) is not None
    return False


def _done(words: str) -> bool:
    """Whether a page says the request is confirmed, and asks for nothing more. `words` is its
    visible text, one line for each block."""
    flat = _flat(words)
    broadly = False
    for sentence in re.split(r"[.!?]+", flat):
        if "link" in sentence and _BROKEN.search(sentence):
            return False
        if DONE.search(sentence) and not _NEGATIVE.search(sentence):
            broadly = True
    if not broadly:
        return False
    # An email address is only ever verified "for the request" on a page that is about one.
    email_counts = (
        _ABOUT.search(flat) or re.search(r"\b(?:your|this) request\b", flat)
    ) and not _wrong_topic(flat, _WRONG_PAGE)
    said = False
    for sentence in _sentences(words):
        if len(sentence) > MAX_SENTENCE:
            return False  # nobody writes one, and looking for a meaning in it takes a while
        if re.search(r"\bif\b", sentence):
            continue
        if _STILL_ASKS.search(sentence):
            return False
        if (
            _CONDITIONAL.search(sentence)
            or _NEGATIVE.search(sentence)
            or _WRONG_DONE.search(sentence)
        ):
            continue
        said = said or _says_so(sentence)
        said = said or bool(email_counts and _EMAIL_SO.search(sentence))
    return said


def wrong_email(words: str) -> str | None:
    """Why an email isn't one to follow a link from, going by its own words, or None."""
    topic = _wrong_topic(words, _WRONG_EMAIL)
    if topic:
        return f"the email mentions {topic}, so Stealth didn't open its link"
    # "If you don't confirm, we will delete your details" isn't about a request. An email's
    # lines break anywhere, so its sentences run on until a blank one.
    whole = "\n".join(" ".join(part.split()) for part in re.split(r"\n\s*\n", words))
    asked = [s for s in _sentences(whole) if not re.search(r"\b(?:if|unless|otherwise)\b", s)]
    if not any(_ABOUT.search(s) for s in asked):
        return (
            "the email doesn't say it's about removing your data, so Stealth didn't open its link"
        )
    return None


class _Anchors(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[str, str]] = []
        self.reading = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.found.append((dict(attrs).get("href") or "", ""))
            self.reading = True

    def handle_endtag(self, tag: str) -> None:
        self.reading = self.reading and tag != "a"

    def handle_data(self, data: str) -> None:
        if self.reading and len(self.found[-1][1]) < MAX_SENTENCE:
            self.found[-1] = (self.found[-1][0], self.found[-1][1] + data)


def anchors(html: str) -> list[tuple[str, str]]:
    """The links in an HTML email, each with the text it shows."""
    parser = _Anchors()
    with suppress(AssertionError):
        parser.feed(html)  # never closed: see `_Page.read`
    return parser.found


def _robot(text: str, words: str) -> bool:
    """`words`: the page's text, seen or not, with a mark (a zero byte) where each tag was."""
    decoded = unescape(text)
    return any(
        ROBOT_CHECK.search(" ".join(t.split()))
        for t in (decoded, words.replace("\0", " "), words.replace("\0", ""))
    )


FAILED_CHECK = re.compile(r"\b(spf|dkim|dmarc)\s*=\s*(fail|softfail|permerror)\b", re.I)


@dataclass(frozen=True)
class Page:
    url: str  # where it ended up
    status: int
    text: str


@dataclass(frozen=True)
class Result:
    done: bool
    url: str | None  # the link chosen, if any
    why: str  # for the case history, and Needs you when not done

    hops: tuple[str, ...] = ()
    pressed: bool = False
    # Not done, and stopped where this version holds the next step back (see RELAYS_ALLOWED).
    # `why` also says so when Stealth couldn't confirm who sent the email.
    held: bool = False
    opened: tuple[str, ...] = ()  # `fingerprint` of each link opened, never the link
    repeat: str | None = None  # `fingerprint` of a link opened before, so not opened again


Get = Callable[[str, set[str]], Page]


def fingerprint(url: str) -> str:
    """What Stealth keeps of a link it opened. The link itself can carry a token."""
    return hashlib.sha256(unescape(url).split("#", 1)[0].encode()).hexdigest()


def _under(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _on(host: str, domains: Iterable[str]) -> bool:
    """Whether `host` is one of the company's `domains`, or a name under one. Where anyone can
    have a name of their own (web hosts, mail providers), only the exact name listed counts,
    even for the company that runs the service."""
    host, domains = host.lower(), {d.lower() for d in domains}
    if host in domains:
        return True
    if "xn--" in host or _under(host, _SHARED) or PUBLIC_MAIL.fullmatch(host):
        return False
    return any(host.endswith("." + d) for d in domains)


def safe_url(url: str, domains: set[str], *, reserved: bool = False) -> bool:
    """Whether `url` is a plain HTTPS address on one of `domains`.

    `reserved` lets through names that can never be real websites (`.example`, `.test`), for
    callers that only compare names and reach the network some other way.
    """
    try:
        return _on(_host(url, reserved=reserved), domains)
    except (ValueError, _Stop):
        return False


def confirmation_links(urls: Iterable[str]) -> list[str]:
    """Links that look like "confirm your request", not the logo, policy or unsubscribe."""
    links = [unescape(u) for u in urls if CONFIRM_URL.search(u) and not NOT_CONFIRM_URL.search(u)]
    return list(dict.fromkeys(links))


def _results(value: str) -> str:
    server, _, results = value.partition(";")
    return results if re.fullmatch(r"[\w.-]+(?:\s+\d+)?", server.strip(), re.ASCII) else ""


def checks_failed(headers: Message | None) -> bool:
    return headers is not None and any(
        FAILED_CHECK.search(_results(str(value)))
        for value in headers.get_all("Authentication-Results", [])
    )


_PROPERTIES = {"dkim": {"header.d", "header.i"}, "dmarc": {"header.from"}}


def _bare(results: str) -> str | None:
    """The results with comments dropped, and quoted text (part of a signature, say) swapped for
    a mark that no domain can match. None if a quote or bracket is left open."""
    kept: list[str] = []
    depth, quoted, skip = 0, False, False
    for char in results:
        if skip:
            skip = False
        elif char == "\\" and (depth or quoted):
            skip = True
        elif quoted:
            quoted = char != '"'
        elif char == "(":
            depth += 1
            kept.append(" ")
        elif char == ")":
            depth -= 1
            if depth < 0:
                return None
        elif depth:
            continue
        elif char == '"':
            quoted = True
            kept.append("*")
        else:
            kept.append(char)
    return None if depth or quoted or skip else "".join(kept)


def vouched_for(
    headers: Message | None, domains: Iterable[str], authserv: Iterable[str] = ()
) -> bool:
    """Whether the person's mail provider says DKIM or DMARC passed for the company's domain.

    `authserv`: the names the provider signs its own checks with (`providers.authserv_ids`).
    Only the top header counts, and only under one of those names: where a provider adds none of
    its own, the top one is whatever the sender wrote. With no names, nothing is vouched for.
    Anything unusual in it means no.
    """
    if headers is None:
        return False
    # Anyone can have an address at a mail provider, so its domain vouches for nobody.
    domains = {d for d in domains if not PUBLIC_MAIL.fullmatch(d.lower())}
    value = str(headers.get("Authentication-Results", "")).lower()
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
            if not re.fullmatch(r"(?:reason|[\w-]+\.[\w-]+)=[^\s()\";]+", field):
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
                matched |= _on(domain, domains)
    # A provider gives one SPF and one DMARC verdict. A second is something slipped in.
    return matched and methods.count("spf") <= 1 and methods.count("dmarc") <= 1


_UNKNOWN_SENDER = "Stealth couldn't confirm the email really came from them"


def follow(
    urls: Iterable[str],
    domains: set[str],
    headers: Message | None = None,
    get: Get | None = None,
    *,
    proven: bool = False,
    confident: bool = False,
    fetch: Fetch | None = None,
    resolve: Resolve | None = None,
    relays: Iterable[str] = (),
    authserv: Iterable[str] = (),
    words: str | None = None,
    anchors: Iterable[tuple[str, str]] = (),
    opened: Iterable[str] = (),
    opening: Callable[[str], None] | None = None,
) -> Result:
    """Visit the confirmation link if the rules allow, and say whether it's done.

    `headers`: the email's. Its sender must be vouched for (`vouched_for`, with the `authserv`
    names of the mailbox it was read from). None means there is no email to check, and the caller
    answers for the sender: the inbox always passes the email.
    `proven`: the email is tied to the request (see `processor`).
    `confident`: the classifier confidently identified a verification email. Only then
    may a single opaque external link stand in for a recognisable confirmation link.
    `words`: the email's own words, subject included; `anchors`: its links, with the text shown.
    `opened`: the `fingerprint` of each link opened before; `opening` is told each new one just
    before it is visited, so it can be put on record first.
    """
    if checks_failed(headers):
        return Result(False, None, "the email failed its sender checks, so Stealth didn't open it")
    if not proven:
        return Result(
            False,
            None,
            "Stealth couldn't match this email to our letter, or to a web form sent lately",
        )
    domains = {d for d in domains if not PUBLIC_MAIL.fullmatch(d.lower())}
    known_relays = RELAYS.union(relays)
    vouched = headers is None or vouched_for(headers, domains, authserv)
    try:
        if get is None:
            links = _candidates(urls, domains, confident)
        else:
            found = confirmation_links(urls)
            links = [u for u in found if safe_url(u, domains)]
        host = _hostname(links[0]) if links else ""
    except ValueError:
        return Result(False, None, "the link was not a valid web address")
    if not vouched:
        # Said together, so nobody takes "left for you to open" as "this one is fine".
        plain = len(links) == 1 and safe_url(links[0], set(known_relays))
        if plain and not RELAYS_ALLOWED:
            return Result(
                False,
                links[0],
                f"the link goes through another website ({host}), and {_UNKNOWN_SENDER}",
                held=True,
            )
        return Result(False, None, _UNKNOWN_SENDER)
    if len(links) > 1:
        return Result(False, None, "there was more than one link, so Stealth didn't guess")
    if not links:
        if get is not None and found:
            return Result(False, found[0], "the link isn't on the company's own website over HTTPS")
        return Result(False, None, "Stealth couldn't find the confirmation link")
    link = links[0]
    if words is not None:
        shown = " ".join(text for href, text in anchors if unescape(href) == link)
        wrong = wrong_email(f"{words}\n{shown}")
        if wrong:
            return Result(False, link, wrong)
    if _wrong_name(urlsplit(link).path + "?" + urlsplit(link).query):
        return Result(False, link, "the link's address suggests it does something else")
    if get is None:
        return _visit(
            link,
            domains,
            fetch or _fetch,
            resolve or _resolve,
            known_relays,
            frozenset(opened),
            opening,
        )

    mark = fingerprint(link)
    if mark in set(opened):
        return Result(False, link, _REPEAT, repeat=mark)
    if opening is not None:
        opening(mark)
    origin = "https://" + _hostname(link)

    def legacy(done: bool, why: str) -> Result:
        return Result(done, link, why, (origin,), opened=(mark,))

    try:
        page = get(link, domains)
    except (OSError, ValueError):
        return legacy(False, "the page didn't open")
    if not safe_url(page.url, domains):
        return legacy(False, "the link went to another website, so Stealth stopped")
    if not 200 <= page.status < 300:
        return legacy(False, f"the page didn't open (error {page.status})")
    try:
        _check_page(page.text, page.url, domains, pressed=True)
    except _Stop as exc:
        if "robot" in str(exc):
            return legacy(False, str(exc))
        return legacy(False, "the page didn't say it was confirmed; it may need a click")
    return legacy(True, f"opened the confirmation link on {urlsplit(link).hostname}")


class _SameSite(urllib.request.HTTPRedirectHandler):
    """Follows redirects only while they stay on HTTPS and the company's own domain."""

    def __init__(self, domains: set[str]) -> None:
        self.domains = domains

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if not safe_url(newurl, self.domains):
            raise urllib.error.HTTPError(
                newurl, code, "redirect off the company's site", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass(frozen=True)
class Request:
    url: str
    address: str
    deadline: float
    method: str = "GET"
    body: bytes | None = None


@dataclass(frozen=True)
class Response:
    status: int
    text: str = ""
    location: str | None = None


Fetch = Callable[[Request], Response]
Resolve = Callable[[str], list[str]]

_NO_SITE = (
    "local",
    "internal",
    "lan",
    "home",
    "test",
    "localhost",
    "invalid",
    "example",
    "onion",
    "arpa",
    "corp",
    "private",
    "localdomain",
)
_SKIP = re.compile(
    r"\.(?:png|jpe?g|gif|svg|ico|webp|avif|css|js|woff2?|pdf)(?:$|[?#])|/(?:assets?|images?|social|unsubscribe|app-store)/",
    re.I,
)
_SOCIAL = {
    "facebook.com",
    "instagram.com",
    "linkedin.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "tiktok.com",
    "apps.apple.com",
    "itunes.apple.com",
    "play.google.com",
    "pinterest.com",
    "t.co",
    "youtu.be",
}


def _hostname(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _candidates(urls: Iterable[str], domains: set[str], confident: bool) -> list[str]:
    links = []
    for raw in urls:
        url = unescape(raw)
        host = _hostname(url)
        decoded = unquote(url)
        if NOT_CONFIRM_URL.search(decoded) or _SKIP.search(decoded) or _under(host, _SOCIAL):
            continue
        if confirmation_links([raw]) or (
            confident and urlsplit(url).scheme == "https" and not _on(host, domains)
        ):
            links.append(url)
    return list(dict.fromkeys(links))


class _Stop(Exception):
    pass


class _Held(_Stop):
    """Nothing was found wrong: this version leaves the next step to the person."""


class _Repeat(_Stop):
    """The link was opened before. Its message is the link's fingerprint."""


_REPEAT = "Stealth had already opened this link, so it didn't open it again"


def _relay(host: str, relays: Iterable[str]) -> str | None:
    """The listed email service `host` belongs to."""
    return max((r for r in relays if host == r or host.endswith("." + r)), key=len, default=None)


_BAD_URL = re.compile(r"[\s\x00-\x1f\x7f-\x9f\\]")


def _join(url: str, target: str) -> str:
    if _BAD_URL.search(target):
        raise _Stop("the link was not a valid web address")
    return urljoin(url, target)


def _host(url: str, *, reserved: bool = False) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https":
        raise _Stop("the link didn't use HTTPS")
    if (
        parts.username is not None
        or parts.port not in (None, 443)
        or parts.netloc.lower() not in (host, host + ":443")
    ):
        raise _Stop("the link included sign-in details or an unusual port")
    if (
        not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})", host
        )
        or (not reserved and host.split(".")[-1] in _NO_SITE)
        or _BAD_URL.search(url)
        or not parts.netloc.isascii()
    ):
        raise _Stop("the link didn't point to a public website")
    return host


def _public(address: str) -> bool:
    ip = ip_address(address)
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped:
            return _public(str(ip.ipv4_mapped))
        # Reject transition and translation prefixes, including both NAT64 ranges.
        if ip.packed[0] & 0xE0 != 0x20 or ip.sixtofour or ip.teredo or ip.scope_id:
            return False
    return ip.is_global and not (
        ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_private
    )


# The system resolver has no cancellation API. Bound outstanding lookups as well
# as the caller's wait, even when the OS takes longer to abandon DNS.
_DNS_SLOTS = BoundedSemaphore(4)


def _resolve(host: str) -> list[str]:
    if not _DNS_SLOTS.acquire(blocking=False):
        raise TimeoutError
    try:
        return [str(item[4][0]) for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    finally:
        _DNS_SLOTS.release()


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


T = TypeVar("T")


def _bounded(call: Callable[[], T], deadline: float) -> T:
    # Neither getaddrinfo nor a trickling HTTP response has a wall-clock timeout.
    _remaining(deadline)
    future: Future[T] = Future()

    def run() -> None:
        try:
            future.set_result(call())
        except Exception as exc:
            future.set_exception(exc)

    Thread(target=run, daemon=True).start()
    result = future.result(timeout=_remaining(deadline))
    _remaining(deadline)
    return result


def _fetch(request: Request) -> Response:
    parts = urlsplit(request.url)
    host = parts.hostname or ""
    context = tls.context()
    family = socket.AF_INET6 if ":" in request.address else socket.AF_INET
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html", "Accept-Encoding": "identity"}
    if request.body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    # Supply the already connected TLS socket. No second lookup, proxy or cookie jar.
    with socket.socket(family, socket.SOCK_STREAM) as raw:
        raw.settimeout(_remaining(request.deadline))
        raw.connect((request.address, 443))
        raw.settimeout(_remaining(request.deadline))
        with context.wrap_socket(raw, server_hostname=host) as secure:
            # SocketIO calls recv_into for every buffer refill, including headers
            # and chunk framing. A slow trickle cannot restart the full timeout.
            receive = secure.recv_into

            def read_into(buffer: bytearray) -> int:
                secure.settimeout(_remaining(request.deadline))
                return receive(buffer)

            secure.recv_into = read_into  # type: ignore[assignment]
            conn = HTTPSConnection(host, context=context)
            conn.sock = secure
            secure.settimeout(_remaining(request.deadline))
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            conn.request(request.method, path, request.body, headers)
            with conn.getresponse() as response:
                encodings = response.headers.get_all("Content-Encoding", [])
                if any(e.strip().lower() != "identity" for e in encodings):
                    raise _Stop("the page used an unsupported encoding")
                locations = response.headers.get_all("Location", [])
                if len(locations) > 1:
                    raise _Stop("the page gave more than one redirect")
                data = response.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise _Stop("the page was too large to check")
                if locations and response.status in _REDIRECTS:
                    return Response(response.status, location=locations[0])
                charset = response.headers.get_content_charset() or "utf-8"
                if charset not in {"iso-8859-1", "latin-1", "windows-1252"}:
                    charset = "utf-8"
                return Response(response.status, data.decode(charset, errors="replace"))


def http_get(url: str, domains: set[str]) -> Page:
    """Compatibility entry point for a single company GET."""
    if not safe_url(url, domains):
        raise ValueError("not a safe link")
    deadline = time.monotonic() + TIMEOUT
    address = _address(_host(url), _resolve, deadline)
    answer = _bounded(lambda: _fetch(Request(url, address, deadline)), deadline)
    return Page(url, answer.status, answer.text)


def _address(host: str, resolve: Resolve, deadline: float) -> str:
    addresses = _bounded(lambda: resolve(host), deadline)
    if not addresses:
        raise _Stop("Stealth couldn't find the website")
    if not all(_public(a) for a in addresses):
        raise _Stop("the link pointed at a private address")
    return addresses[0]


_CLICK = "the page needs a click Stealth isn't sure about"
_LABELS = {
    "confirm",
    "verify",
    "confirm request",
    "confirm my request",
    "confirm email",
    "confirm my email",
    "confirm my email address",
    "verify email",
    "verify my email",
    "verify my email address",
    "confirm deletion",
    "confirm removal",
    "confirm opt-out",
    "confirm opt out",
    "confirm my opt-out",
    "yes, confirm",
    "yes, delete",
    "yes, delete my data",
    "yes, remove",
    "yes, remove my data",
    "complete request",
    "complete my request",
}
_UNSAFE_FIELD = re.compile(
    r"marketing|newsletter|subscribe|advertising|promotions|"
    r"\b(?:offers|partners|consent|opt[ -]?in|terms)\b",
    re.I,
)


_ASKS_TO_CONFIRM = re.compile(r"\b(?:confirm|verify|validate|complete|finish|finali[sz]e)\b")
_BUTTON_ASKS = re.compile(
    rf"{_ASKS_TO_CONFIRM.pattern}|\b(?:submit|send|continue|proceed|next|yes|agree|approve)\b|"
    rf"{_ABOUT.pattern}"
)
# What a page says when its button is for the request: one sentence with both.
_BUTTON_IS_FOR = re.compile(
    r"\b(?:confirm|verif|validat|complet|finish|finali[sz]|submit|proceed|click|press|yes\b)"
)
_BUTTON_IS_NOT = re.compile(r"\b(?:if|unless|not|never|no|without|except|\w+n't)\b")

_VOID = _set("area base br col embed hr img input link meta param source track wbr")
_BLOCKS = _set(
    "address article aside blockquote body br button dd details dialog div dl dt fieldset figure "
    "footer form h1 h2 h3 h4 h5 h6 header hr label legend li main nav ol option p pre section "
    "summary table tbody td tfoot th thead tr ul"
)
_ENDS_PARAGRAPH = _BLOCKS - _set("br button label legend option summary body")
# Never on show as text, whatever their attributes.
_UNSEEN = _set(
    "script style template noscript title noframes iframe object textarea select datalist"
)
_HIDING_CLASSES = _set(
    "hidden hide d-none is-hidden invisible visually-hidden sr-only w-form-done w-form-fail"
)


def _hides(tag: str, a: dict[str, str]) -> bool:
    """Whether an element, going by its own tag, is out of sight. Doubt counts as hidden."""
    style = "".join(a.get("style", "").lower().split())
    return (
        tag in _UNSEEN
        or "hidden" in a
        or a.get("aria-hidden", "").strip().lower() == "true"
        or (tag in {"dialog", "details"} and "open" not in a)
        or not _HIDING_CLASSES.isdisjoint(a.get("class", "").lower().split())
        or "display:none" in style
        or "visibility:hidden" in style
        or "visibility:collapse" in style
        or any(part in {"opacity:0", "font-size:0"} for part in style.split(";"))
        or "\\" in style
        or "/*" in style  # written to be hard to read
    )


class _Page(HTMLParser):
    """One read of a page: the words a person would see, and its buttons and form.

    For a form it accepts a narrow subset of HTML, and rejects ambiguous form ownership and
    overrides."""

    def __init__(self) -> None:
        super().__init__()
        self.open: list[tuple[str, bool]] = []  # each open element, and whether it's out of sight
        self.count: dict[str, int] = {}
        self.pieces: list[str] = []  # every word, seen or not, with a mark at each tag
        self.seen: list[str] = []  # the words in sight, a new line at each block
        self.outside: list[str] = []  # of those, the ones outside any form
        self.asks = False  # it still has a form to send, or a button that asks to confirm
        self.link: list[str] | None = None  # the words of the <a> or loose button being read
        self.link_is_button = False
        self.forms = 0
        self.inside = False
        self.button = False
        self.label = ""
        self.controls = 0
        self.fields: list[tuple[str, str]] = []
        self.action = ""
        self.method = ""
        self.invalid = False

    def read(self, text: str) -> None:
        if len(text.split()) + sum(text.count(c) for c in "\"'/") > MAX_PARTS:
            raise _Stop("the page was too large to check")
        # Fed once and never closed: closing makes the parser start again at every "<" of an
        # unfinished tag, which on a hostile page takes minutes. An unfinished tag is refused.
        self.feed(text + " ")
        if self.rawdata.strip():
            raise _Stop("Stealth couldn't read the page")
        if len(self.words) > MAX_WORDS:
            raise _Stop("the page was too large to check")
        self._end_link()

    def _add(self, piece: str) -> None:
        self.pieces.append(piece)
        if len(self.pieces) > MAX_PIECES:
            raise _Stop("the page was too large to check")

    @property
    def every_word(self) -> str:
        return "".join(self.pieces)

    @property
    def words(self) -> str:
        return "".join(self.seen)

    @property
    def hidden(self) -> bool:
        return bool(self.open) and self.open[-1][1]

    def _close(self, tag: str) -> None:
        """Close the nearest open `tag`, and everything left open inside it."""
        while self.count.get(tag):
            name, _hidden = self.open.pop()
            self.count[name] -= 1
            if name == tag:
                return

    def _break(self, tag: str) -> None:
        if tag in _BLOCKS:
            self.seen.append("\n")
            self.outside.append("\n")

    def _end_link(self) -> None:
        if self.link is None:
            return
        label = _flat("".join(self.link))
        asks = _BUTTON_ASKS if self.link_is_button else _ASKS_TO_CONFIRM
        self.asks = self.asks or asks.search(label) is not None
        self.link = None

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # A browser ignores the "/" in "<div/>": what follows is still inside it.
        self.handle_starttag(tag, attrs)
        if self.count.get("svg") or self.count.get("math"):
            self._close(tag)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        self._add("\0")
        if tag in _ENDS_PARAGRAPH:
            self._close("p")
        if self.open and self.open[-1][0] == tag and tag in {"li", "dt", "dd", "tr", "td", "th"}:
            self._close(tag)
        self._break(tag)
        out_of_sight = self.hidden or _hides(tag, a)
        if tag not in _VOID:
            self.open.append((tag, out_of_sight))
            self.count[tag] = self.count.get(tag, 0) + 1
        if not out_of_sight:
            self._look_for_buttons(tag, a)
        self._read_form(tag, a, len(a) != len(attrs), out_of_sight)

    def _look_for_buttons(self, tag: str, a: dict[str, str]) -> None:
        kind = a.get("type", "submit" if tag == "button" else "text").lower()
        looks = a.get("role", "").lower() == "button" or re.search(
            r"\bbtn|\bbutton|\bcta\b", a.get("class", "").lower()
        )
        sends = kind in {"submit", "image"} and (self.inside or "form" in a)
        if tag in {"button", "input"} and sends:
            self.asks = True
        elif tag == "input" and kind in {"submit", "image", "button"}:
            self.asks = self.asks or bool(_BUTTON_ASKS.search(_flat(a.get("value", ""))))
        elif tag in {"a", "button"} or looks:
            self._end_link()
            self.link, self.link_is_button = [], tag == "button" or bool(looks)

    def _read_form(self, tag: str, a: dict[str, str], repeated: bool, out_of_sight: bool) -> None:
        if self.button or tag in {
            "base",
            "template",
            "noscript",
            "select",
            "textarea",
            "object",
            "fieldset",
            "iframe",
            "plaintext",
            "xmp",
        }:
            self.invalid = True
        if tag not in {"form", "input", "button"}:
            return
        if (
            repeated
            or a.keys()
            & {
                "form",
                "formaction",
                "formmethod",
                "formenctype",
                "disabled",
                "hidden",
                "target",
                "enctype",
            }
            or any(k.startswith("on") for k in a)
        ):
            self.invalid = True
        if tag == "form":
            self.forms += 1
            self.inside = True
            self.method = a.get("method", "get").upper()
            self.action = a.get("action", "")
            self.invalid = self.invalid or out_of_sight
            return
        if not self.inside:
            self.invalid = True
        kind = a.get("type", "submit" if tag == "button" else "text").lower()
        if kind == "submit":
            self.controls += 1
            self.button = tag == "button"
            self.label = "" if self.button else a.get("value", "")
            self.invalid = self.invalid or out_of_sight
            if not self.button:
                self.seen.append(f"\n{self.label}\n")
            # What a screen reader or a pointer would be told, if it's different.
            self.seen.append(f"\n{a.get('aria-label', '')}\n{a.get('title', '')}\n")
        elif tag != "input" or kind != "hidden":
            self.invalid = True
        name, value = a.get("name", ""), a.get("value", "")
        if any(_UNSAFE_FIELD.search(x.replace("_", " ")) or _wrong_name(x) for x in (name, value)):
            self.invalid = True
        if kind == "hidden" and (
            len(value) > 4096 or len(value.split()) > 1 or value.lower() in {"no", "false"}
        ):
            self.invalid = True  # a token or an id, not a sentence or a "no"
        if name:
            self.fields.append((name, value))

    def handle_data(self, data: str) -> None:
        self._add(data)
        if self.button:
            self.label += data
        if self.hidden:
            return
        self.seen.append(data)
        if not self.inside:
            self.outside.append(data)
        if self.link is not None:
            self.link.append(data)

    def handle_endtag(self, tag: str) -> None:
        self._add("\0")
        self._break(tag)
        self._close(tag)
        if tag in {"a", "button"} or (self.link is not None and tag in _BLOCKS):
            self._end_link()
        if tag == "button":
            self.button = False
        if tag == "form":
            if not self.inside or self.button:
                self.invalid = True
            self.inside = False

    def submission(self, url: str, domains: set[str]) -> tuple[str, str, bytes | None]:
        if (
            self.invalid
            or self.inside
            or self.forms != 1
            or self.controls != 1
            or self.method != "POST"
            or len(self.label) > 256
            or re.search(r"marketing|newsletter|subscribe|advertising|promotions", self.label, re.I)
            or self.label.strip().lower().removesuffix(".") not in _LABELS
        ):
            raise _Stop(_CLICK)
        try:
            target = _join(url, self.action)
            if not safe_url(target, domains) or _hostname(target) != _hostname(url):
                raise _Stop(_CLICK)
        except (ValueError, _Stop) as exc:
            raise _Stop(_CLICK) from exc
        parts = urlsplit(target)
        if _wrong_name(parts.path) or _wrong_name(parts.query):
            raise _Stop(_CLICK)
        topic = _wrong_topic(self.words, _WRONG_PAGE)
        if topic:
            raise _Stop(f"the page mentions {topic}, so Stealth didn't press its button")
        data = urlencode(self.fields)
        return target, "POST", data.encode("ascii")

    def button_is_for_the_request(self) -> bool:
        """The page says, in one sentence, that the button confirms a removal or the like."""
        return any(
            _BUTTON_IS_FOR.search(s) and _ABOUT.search(s) and not _BUTTON_IS_NOT.search(s)
            for s in _sentences(self.words)
            if len(s) <= MAX_SENTENCE
        )


def _check_page(
    text: str, url: str, domains: set[str], pressed: bool
) -> tuple[str, str, bytes | None] | None:
    """None if the page says it's done, or the button press to make. Raises `_Stop` if neither."""
    page = _Page()
    try:
        page.read(text)
    except AssertionError as exc:
        raise _Stop(_CLICK) from exc
    if _robot(text, page.every_word):
        raise _Stop("the page asks you to prove you're not a robot")
    # A page that still has a button to press is never finished, whatever else it says. If it
    # also says it's done, which of the two is true is anyone's guess: never press after success.
    done = _done("".join(page.outside))
    if not page.asks:
        if done:
            return None
        raise _Stop("the page didn't say it was confirmed")
    if pressed or done:
        raise _Stop(_CLICK)
    submission = page.submission(url, domains)
    if not PRESS_ALLOWED:
        raise _Held(
            "the page has a button to press to confirm, and this version of Stealth leaves that "
            "for you"
        )
    if not page.button_is_for_the_request():
        raise _Stop("the page doesn't say what its button confirms, so Stealth didn't press it")
    return submission


def _visit(
    link: str,
    domains: set[str],
    fetch: Fetch,
    resolve: Resolve,
    relays: frozenset[str],
    opened: frozenset[str] = frozenset(),
    opening: Callable[[str], None] | None = None,
) -> Result:
    """`follow` has checked the sender, that the email is tied to the request, and its words."""
    hops: list[str] = []
    marks: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    submitting = False
    pressed = False
    redirects = 0
    held = False
    repeat = None
    service: str | None = None  # the email service the link is still going through
    end = time.monotonic() + 30
    url = link
    method = "GET"
    body: bytes | None = None
    try:
        while True:
            deadline = min(end, time.monotonic() + TIMEOUT)
            host = _host(url)
            url = url.split("#", 1)[0]
            own = _on(host, domains)
            # A service may pass the link along inside itself. It can't pass it to another one,
            # and the company's site can't pass it back.
            within = service is not None and _relay(host, [service]) is not None
            if hops and not own and not within:
                raise _Stop(f"the link went to another website ({host}), so Stealth stopped")
            arriving = not hops or (own and service is not None)
            if own:
                service = None
            elif not hops:
                service = _relay(host, relays)
                if service is None:
                    raise _Stop(f"the link goes through {host}, which Stealth doesn't know")
                if not RELAYS_ALLOWED:  # before anything is looked up or fetched
                    raise _Held(
                        f"the link goes through another website ({host}), and this version "
                        "of Stealth leaves those for you to open"
                    )
            parts = urlsplit(url)
            key = (host, parts.path or "/", parts.query)
            if key in seen:
                raise _Stop("the link went back to a page already visited")
            seen.add(key)
            if arriving:  # the email's own link, and where a service's link comes out
                mark = fingerprint(url)
                if mark in opened:
                    raise _Repeat(mark)
                if opening is not None:
                    opening(mark)
                marks.append(mark)
            address = _address(host, resolve, deadline)
            request = Request(url, address, deadline, method, body)
            _remaining(deadline)
            hops.append("https://" + host)
            pressed |= submitting
            response = _bounded(partial(fetch, request), deadline)
            if len(response.text) > MAX_BYTES:
                raise _Stop("the page was too large to check")
            if response.status in _REDIRECTS and response.location:
                redirects += 1
                if redirects > 5:
                    raise _Stop("there were too many redirects")
                if method == "POST" and response.status in {307, 308}:
                    raise _Stop("the page asked Stealth to submit the form again")
                url = _join(url, response.location)
                method, body = "GET", None
                continue
            if not own:
                raise _Stop(f"the link ended on another website ({host}), so Stealth stopped")
            if not 200 <= response.status < 300:
                raise _Stop(f"the page didn't open (error {response.status})")
            submission = _bounded(
                partial(_check_page, response.text, url, domains, pressed), deadline
            )
            if submission is not None:
                url, method, body = submission
                submitting = True
                continue
            return Result(
                True,
                link,
                f"opened the confirmation link on {host}",
                tuple(hops),
                pressed,
                opened=tuple(marks),
            )
    except _Repeat as exc:
        why, repeat = _REPEAT, str(exc)
    except _Stop as exc:
        why = str(exc)
        held = isinstance(exc, _Held)
    except TimeoutError:
        why = "the website took too long to respond"
        if pressed:
            why += ", so it may or may not have gone"
    except (OSError, HTTPException, ValueError, LookupError):
        why = "Stealth couldn't safely open the page"
        if pressed:
            why = "the connection was lost, so it may or may not have gone"
    if pressed:
        why = f"Stealth pressed the confirm button, but couldn't tell whether it worked: {why}"
    return Result(False, link, why, tuple(hops), pressed, held, opened=tuple(marks), repeat=repeat)
