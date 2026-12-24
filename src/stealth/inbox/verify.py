"""Following a company's "click to confirm your request" link, on Autopilot, only when it's safe.

A link is followed only if all of these hold:

- the email belongs to that company's case: it answers our letter (threaded, or quotes the case
  reference), or it comes from their domain *and* the provider vouches for that (DMARC, or DKIM or
  SPF passing for their domain, in Authentication-Results), since anyone can fake a From line;
- the email didn't fail its sender checks (SPF, DKIM or DMARC "fail");
- one clear HTTPS link, optionally through a tracking service, ends on their site;
- each visit uses a checked public address and never leaves their site once there;
- only a single unambiguous confirmation button with hidden fields may be pressed.

Relays and button presses also require a reply to our own letter. Only a specific
affirmative statement without a robot check settles the case.
"""

from __future__ import annotations

import re
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import Future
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

_REDIRECTS = {301, 302, 303, 307, 308}
TIMEOUT = 20
MAX_BYTES = 512 * 1024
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
# both off, the only site ever visited is the company's own, as in 0.4.1. A link that passed
# every check up to the held-back step is recorded as `held`, apart from those refused for
# a reason of their own. Either way the reply goes to the person to read.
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
    ]
)

ROBOT_CHECK = re.compile(
    r"captcha|turnstile|challenge-platform|challenges\.cloudflare\.com|just a moment|cf-chl|"
    r"arkoselabs|geetest|datadome|perimeterx|press and hold|awswaf|aws-waf-token|"
    r"_abck|verify you are human|are you a robot|not a robot|unusual traffic|security check",
    re.I,
)
DONE = re.compile(
    r"\b(?:has been (?:confirmed|verified|validated|received|submitted|processed|completed)|"
    r"is (?:now )?(?:confirmed|verified|complete)|"
    r"we have (?:confirmed|verified|received|processed) (?:your|the) "
    r"(?:request|email|address|identity)|successfully (?:confirmed|verified|submitted)|"
    r"thank you for (?:confirming|verifying)|"
    r"you have (?:been )?(?:successfully )?(?:opted out|unsubscribed|removed)|"
    r"your (?:data|information|details|record|listing) "
    r"(?:has|have) been (?:deleted|removed|erased)|"
    r"will be (?:deleted|removed|erased|processed))\b",
    re.I,
)
_NEGATIVE = re.compile(
    r"\b(?:not|unable|cannot|couldn't|could not|failed|expired|invalid|error|no longer valid|"
    r"yet to|pending|in order to|to confirm|please confirm|click|must|need to|never|"
    r"\w+n't)\b",
    re.I,
)
_BROKEN = re.compile(r"\b(?:expired|invalid|error|no longer valid)\b", re.I)


def _done(words: str) -> bool:
    words = " ".join(words.lower().replace("\u2019", "'").split())
    success = False
    for sentence in re.split(r"[.!?]+", words):
        if "link" in sentence and _BROKEN.search(sentence):
            return False
        if DONE.search(sentence) and not _NEGATIVE.search(sentence):
            success = True
    return success


def _robot(text: str) -> bool:
    decoded = unescape(text)
    return any(ROBOT_CHECK.search(" ".join(t.split())) for t in (decoded, TAGS.sub(" ", decoded)))


FAILED_CHECK = re.compile(r"\b(spf|dkim|dmarc)\s*=\s*(fail|softfail|permerror)\b", re.I)
TAGS = re.compile(r"<(script|style)[\s\S]*?</\1>|<[^>]+>", re.IGNORECASE)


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
    # Not done, and for one reason only: this version holds the next step back (see
    # RELAYS_ALLOWED). Every check that comes before that step had passed.
    held: bool = False


Get = Callable[[str, set[str]], Page]


def _on(host: str, domains: Iterable[str]) -> bool:
    host = host.lower()
    for domain in domains:
        domain = domain.lower()
        if host == domain:
            return True
        if "xn--" in host or any(domain == d or domain.endswith("." + d) for d in _SHARED):
            continue
        if host.endswith("." + domain):
            return True
    return False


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


_PROPERTIES = {"dkim": {"header.d", "header.i"}, "spf": {"smtp.mailfrom"}, "dmarc": {"header.from"}}


def vouched_for(headers: Message | None, domains: set[str]) -> bool:
    """Check only the first header and fail closed on unsupported syntax."""
    if headers is None:
        return False
    results = _results(str(headers.get("Authentication-Results", ""))).lower()
    results = re.sub(r"\([^()]*\)", " ", results)
    matched = False
    for clause in results.strip().removesuffix(";").split(";"):
        fields = re.sub(r"\s*=\s*", "=", clause).split()
        if not fields or not re.fullmatch(r"[a-z][\w-]*=[a-z]+", fields[0]):
            return False
        method, verdict = fields[0].split("=")
        seen = set()
        for field in fields[1:]:
            if not re.fullmatch(r"(?:reason|[\w-]+\.[\w-]+)=[^\s()\";]+", field):
                return False
            key, value = field.split("=", 1)
            if key in seen:
                return False
            seen.add(key)
            if verdict == "pass" and key in _PROPERTIES.get(method, set()):
                if value.count("@") > int(key in {"header.i", "smtp.mailfrom"}):
                    return False
                domain = value.rsplit("@", 1)[-1]
                if not re.fullmatch(r"[\w-]+(?:\.[\w-]+)*", domain, re.ASCII):
                    return False
                matched |= _on(domain, domains)
    return matched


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
) -> Result:
    """Visit the confirmation link if the rules allow, and say whether it's done.

    `confident`: the classifier confidently identified a verification email. Only then
    may a single opaque external link stand in for a recognisable confirmation link.
    `proven`: the email answers our own letter. Otherwise its sender must be vouched for.
    """
    if checks_failed(headers):
        return Result(False, None, "the email failed its sender checks, so Stealth didn't open it")
    if not proven and not vouched_for(headers, domains):
        return Result(False, None, "Stealth couldn't confirm the email really came from them")
    if get is None:
        try:
            links = _candidates(urls, domains, confident)
        except ValueError:
            return Result(False, None, "the link was not a valid web address")
        if len(links) > 1:
            return Result(False, None, "there was more than one link, so Stealth didn't guess")
        if not links:
            return Result(False, None, "Stealth couldn't find the confirmation link")
        return _visit(
            links[0], domains, fetch or _fetch, resolve or _resolve, proven, RELAYS.union(relays)
        )

    links = confirmation_links(urls)
    theirs = [u for u in links if safe_url(u, domains)]
    if len(theirs) > 1:
        return Result(False, None, "there was more than one link, so Stealth didn't guess")
    if not theirs:
        if links:
            return Result(False, links[0], "the link isn't on the company's own website over HTTPS")
        return Result(False, None, "Stealth couldn't find the confirmation link")
    link = theirs[0]
    origin = "https://" + _hostname(link)

    def legacy(done: bool, why: str) -> Result:
        return Result(done, link, why, (origin,))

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
        if NOT_CONFIRM_URL.search(decoded) or _SKIP.search(decoded) or _on(host, _SOCIAL):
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


class _Form(HTMLParser):
    """Accept a narrow subset of HTML. Reject ambiguous form ownership and overrides."""

    def __init__(self) -> None:
        super().__init__()
        self.words: list[str] = []
        self.ignore_text = False
        self.forms = 0
        self.inside = False
        self.button = False
        self.label = ""
        self.controls = 0
        self.fields: list[tuple[str, str]] = []
        self.action = ""
        self.method = ""
        self.invalid = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.ignore_text = True
        a = {k: v or "" for k, v in attrs}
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
            len(a) != len(attrs)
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
            return
        if not self.inside:
            self.invalid = True
        kind = a.get("type", "submit" if tag == "button" else "text").lower()
        if kind == "submit":
            self.controls += 1
            self.button = tag == "button"
            self.label = "" if self.button else a.get("value", "")
        elif tag != "input" or kind != "hidden":
            self.invalid = True
        if any(_UNSAFE_FIELD.search(a.get(k, "").replace("_", " ")) for k in ("name", "value")):
            self.invalid = True
        if a.get("name"):
            self.fields.append((a["name"], a.get("value", "")))

    def handle_data(self, data: str) -> None:
        if self.button:
            self.label += data
        elif not self.inside and not self.ignore_text:
            self.words.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.ignore_text = False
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
        data = urlencode(self.fields)
        return target, "POST", data.encode("ascii")


def _check_page(
    text: str, url: str, domains: set[str], pressed: bool
) -> tuple[str, str, bytes | None] | None:
    if _robot(text):
        raise _Stop("the page asks you to prove you're not a robot")
    form = _Form()
    try:
        form.feed(text)
        form.close()
    except AssertionError as exc:
        raise _Stop(_CLICK) from exc
    # Never press after success. A button itself can say "Complete my request",
    # so only count words outside the form.
    if _done(" ".join(form.words)):
        return None
    if not form.forms:
        raise _Stop("the page didn't say it was confirmed")
    if pressed:
        raise _Stop(_CLICK)
    return form.submission(url, domains)


def _visit(
    link: str,
    domains: set[str],
    fetch: Fetch,
    resolve: Resolve,
    proven: bool,
    relays: frozenset[str],
) -> Result:
    hops: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    submitting = False
    pressed = False
    redirects = 0
    held = False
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
            if hops and not own:
                raise _Stop(f"the link went to another website ({host}), so Stealth stopped")
            if not own:
                if not _on(host, relays):
                    raise _Stop(f"the link goes through {host}, which Stealth doesn't know")
                if not proven:
                    raise _Stop("Stealth couldn't match this email to our letter")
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
                if not proven:
                    raise _Stop(_CLICK)
                if not PRESS_ALLOWED:
                    raise _Held(
                        "the page has a button to press to confirm, and this version of "
                        "Stealth leaves that for you"
                    )
                url, method, body = submission
                submitting = True
                continue
            return Result(
                True, link, f"opened the confirmation link on {host}", tuple(hops), pressed
            )
    except _Stop as exc:
        why = str(exc)
        held = isinstance(exc, _Held)
    except TimeoutError:
        why = "the website took too long to respond"
        if pressed:
            why += " and the confirmation may or may not have gone"
    except (OSError, HTTPException, ValueError, LookupError):
        why = "Stealth couldn't safely open the page"
    return Result(False, link, why, tuple(hops), pressed, held)
