"""Following a company's "click to confirm your request" link, on Autopilot, only when it's safe.

A link is followed only if all of these hold:

- the email belongs to that company's case: it answers our letter (threaded, or quotes the case
  reference), or it comes from their domain *and* the provider vouches for that (DMARC, or DKIM or
  SPF passing for their domain, in Authentication-Results), since anyone can fake a From line;
- the email didn't fail its sender checks (SPF, DKIM or DMARC "fail");
- one clear HTTPS link, optionally through a tracking service, ends on their site;
- each visit uses a checked public address and never leaves their site once there;
- only a single unambiguous confirmation button with hidden fields may be pressed.

The visit counts as done only when the page says so ("confirmed", "verified", "thank you") and
shows no CAPTCHA. Otherwise the link goes to the person, with the reason.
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
from threading import Thread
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
CAPTCHA = re.compile(r"captcha|turnstile|challenge-platform|are you a robot|not a robot", re.I)
DONE = re.compile(
    r"\b(confirmed|verified|validated|thank you|thanks|success(fully)?|has been (received|"
    r"submitted|processed|removed)|will be (removed|processed)|complete[d]?)\b",
    re.IGNORECASE,
)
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


Get = Callable[[str, set[str]], Page]


def _on(host: str, domains: Iterable[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith(f".{d}") for d in domains)


def safe_url(url: str, domains: set[str]) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and port in (None, 443)
        and _on(parts.hostname or "", domains)
    )


def confirmation_links(urls: Iterable[str]) -> list[str]:
    """Links that look like "confirm your request", not the logo, policy or unsubscribe."""
    links = [
        unescape(u).rstrip(".,;:!")
        for u in urls
        if CONFIRM_URL.search(u) and not NOT_CONFIRM_URL.search(u)
    ]
    return list(dict.fromkeys(links))


def checks_failed(headers: Message | None) -> bool:
    if headers is None:
        return False
    results = " ".join(str(v) for v in headers.get_all("Authentication-Results", []))
    return bool(FAILED_CHECK.search(results))


PASSED = re.compile(r"\b(?P<check>dmarc|dkim|spf)\s*=\s*pass\b(?P<rest>[^;]*)", re.IGNORECASE)
FOR_DOMAIN = re.compile(r"\b(header\.from|header\.d|header\.i|smtp\.mailfrom)=@?([^\s;()]+)", re.I)


def vouched_for(headers: Message | None, domains: set[str]) -> bool:
    """The receiving provider confirmed the email really came from the company's domain."""
    # Only the topmost header: that's the one the person's own provider added on arrival. Anyone
    # sending the email can put more below it.
    results = str(headers.get("Authentication-Results", "")) if headers is not None else ""
    for found in PASSED.finditer(results):
        for _key, value in FOR_DOMAIN.findall(found["rest"]):
            if _on(value.rsplit("@", 1)[-1], domains):
                return True
    return False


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
        return _visit(links[0], domains, fetch or _fetch, resolve or _resolve)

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
    if CAPTCHA.search(page.text):
        return legacy(False, "the page asks you to prove you're not a robot")
    words = " ".join(TAGS.sub(" ", page.text).split())
    if not DONE.search(unescape(words)):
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
        url = unescape(raw).rstrip(".,;:!")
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


def _host(url: str) -> str:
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
        not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
        or host.split(".")[-1] in _NO_SITE
        or re.search(r"[\x00-\x20\\]", url)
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


def _resolve(host: str) -> list[str]:
    return [str(item[4][0]) for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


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
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html"}
    if request.body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    # Supply the already connected TLS socket. No second lookup, proxy or cookie jar.
    with socket.socket(family, socket.SOCK_STREAM) as raw:
        raw.settimeout(_remaining(request.deadline))
        raw.connect((request.address, 443))
        with context.wrap_socket(raw, server_hostname=host) as secure:
            conn = HTTPSConnection(host, context=context)
            conn.sock = secure
            secure.settimeout(_remaining(request.deadline))
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            conn.request(request.method, path, request.body, headers)
            with conn.getresponse() as response:
                locations = response.headers.get_all("Location", [])
                if len(locations) > 1:
                    raise _Stop("the page gave more than one redirect")
                data = response.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise _Stop("the page was too large to check")
                if locations and response.status in _REDIRECTS:
                    return Response(response.status, location=locations[0])
                charset = response.headers.get_content_charset() or "utf-8"
                return Response(response.status, data.decode(charset))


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
_LABEL = re.compile(
    r"\s*(confirm|verify|yes,? (confirm|delete|remove)[\w\s]*|"
    r"confirm (my )?(request|email|deletion|removal|opt[- ]out)[\w\s]*|complete (my )?request)\s*",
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
        if re.search(
            r"marketing|newsletter|subscribe|advertising|promotions", a.get("name", ""), re.I
        ):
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
            or self.method not in {"POST", "GET"}
            or len(self.label) > 256
            or re.search(r"marketing|newsletter|subscribe|advertising|promotions", self.label, re.I)
            or not _LABEL.fullmatch(self.label)
        ):
            raise _Stop(_CLICK)
        try:
            target = urljoin(url, self.action)
            same = {d for d in domains if _on(_hostname(url), [d])}
            if not _on(_host(target), same):
                raise _Stop(_CLICK)
        except (ValueError, _Stop) as exc:
            raise _Stop(_CLICK) from exc
        data = urlencode(self.fields)
        if self.method == "GET":
            return urlsplit(target)._replace(query=data).geturl(), "GET", None
        return target, "POST", data.encode("ascii")


def _check_page(
    text: str, url: str, domains: set[str], pressed: bool
) -> tuple[str, str, bytes | None] | None:
    if CAPTCHA.search(unescape(text)):
        raise _Stop("the page asks you to prove you're not a robot")
    form = _Form()
    try:
        form.feed(text)
        form.close()
    except AssertionError as exc:
        raise _Stop(_CLICK) from exc
    # Never press after success. A button itself can say "Complete my request",
    # so only count words outside the form.
    if DONE.search(" ".join(" ".join(form.words).split())):
        return None
    if not form.forms:
        raise _Stop("the page didn't say it was confirmed")
    if pressed:
        raise _Stop(_CLICK)
    return form.submission(url, domains)


def _visit(link: str, domains: set[str], fetch: Fetch, resolve: Resolve) -> Result:
    hops: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    submitting = False
    pressed = False
    redirects = 0
    end = time.monotonic() + 30
    url = link
    method = "GET"
    body: bytes | None = None
    try:
        while True:
            deadline = min(end, time.monotonic() + TIMEOUT)
            url = url.split("#", 1)[0]
            host = _host(url)
            own = _on(host, domains)
            if hops and not own:
                raise _Stop(f"the link went to another website ({host}), so Stealth stopped")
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
                url = urljoin(url, response.location)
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
                True, link, f"opened the confirmation link on {host}", tuple(hops), pressed
            )
    except _Stop as exc:
        why = str(exc)
    except TimeoutError:
        why = "the website took too long to respond"
    except (OSError, HTTPException, ValueError, LookupError):
        why = "Stealth couldn't safely open the page"
    return Result(False, link, why, tuple(hops), pressed)
