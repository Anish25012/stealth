"""Looking up a company that isn't on Stealth's list: find its privacy policy, then its address.

Given a website, Stealth reads the home page, follows links that look like a privacy policy, and
tries the usual addresses (/privacy, /privacy-policy). It reads a handful of pages at most, only on
that company's own site, only over HTTPS, and not at all where the site's robots.txt says no. The
person always sees what was found and where, and picks the address themselves.
"""

from __future__ import annotations

import http.client
import re
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from html import unescape
from ipaddress import IPv6Address, ip_address
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from stealth import __version__
from stealth.core import tls
from stealth.core.errors import StealthError
from stealth.custom.email_extract import Candidate, find_addresses, registrable

USER_AGENT = (
    f"Stealth/{__version__} (privacy request helper; +https://github.com/Anish25012/stealth)"
)
MAX_PAGES = 6
MAX_ATTEMPTS = 24  # pages asked for in one look-up, whether or not they answered
MAX_REDIRECTS = 5
REDIRECTS = (301, 302, 303, 307, 308)
MAX_BYTES = 2_000_000
TIMEOUT = 10
COMMON_PATHS = ("privacy", "privacy-policy", "privacy-notice", "legal/privacy", "privacy.html")
POLICY_LINK = re.compile(r"privacy|data[ -]?protection|gdpr|your[ -]data", re.IGNORECASE)
FORM_LINK = re.compile(
    r"data[ -]?(subject|rights)?[ -]?request|subject[ -]access|dsar|privacy[ -]?(request|portal|"
    r"centre|center)|opt[ -]?out|do[ -]not[ -]sell|remove[ -]my|erasure",
    re.IGNORECASE,
)
LINK_RE = re.compile(r"<a\b[^>]*\bhref\s*=\s*[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
SITE_NAME_RE = re.compile(
    r"<meta[^>]+property=[\"']og:site_name[\"'][^>]+content=[\"']([^\"']+)", re.IGNORECASE
)
DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


@dataclass(frozen=True)
class Page:
    url: str  # after redirects
    status: int
    text: str


Fetch = Callable[[str], Page]


@dataclass
class Lookup:
    domain: str
    name: str
    candidates: list[Candidate] = field(default_factory=list)
    policy_url: str | None = None
    forms: list[str] = field(default_factory=list)
    pages_checked: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)  # pages robots.txt asked us not to read

    @property
    def best(self) -> Candidate | None:
        return self.candidates[0] if self.candidates else None


def normalise_domain(site: str) -> str:
    """ "https://www.Acme.co.uk/about" or "acme.co.uk" -> "acme.co.uk"."""
    text = site.strip().lower()
    if "@" in text and "/" not in text:
        text = text.rsplit("@", 1)[1]  # someone pasted an email address
    if "://" not in text:
        text = f"https://{text}"
    host = (urlsplit(text).hostname or "").strip(".")
    host = host.removeprefix("www.")
    if not DOMAIN_RE.match(host) or "." not in host:
        raise StealthError(
            "That doesn't look like a website address.",
            hint="Type the company's website, for example acme.co.uk.",
        )
    return host


def public_address(address: str) -> bool:
    """Whether an IP address is on the public internet: not this computer, the home network,
    a router, or any other private or special range. The same test as for confirmation links
    (`inbox/verify.py`)."""
    ip = ip_address(address)  # an address with a scope ("fe80::1%eth0") is local: refused below
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped:
            return public_address(str(ip.ipv4_mapped))
        # Only ordinary global addresses (2000::/3): no site-local, transition or NAT64 forms.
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


def _addresses(host: str, port: int = 443) -> list[str]:
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(item[4][0]) for item in found))


@dataclass(frozen=True)
class _Reply:
    status: int
    location: str | None
    text: str


class _Pinned(http.client.HTTPSConnection):
    """Connects only to addresses that were checked, so a second DNS answer can't swap in a
    private one. The certificate is still checked against the site's name."""

    def __init__(self, host: str, port: int, addresses: list[str], context: ssl.SSLContext):
        super().__init__(host, port, timeout=TIMEOUT, context=context)
        self._addresses, self._tls = addresses, context

    def connect(self) -> None:
        failure: OSError | None = None
        for address in self._addresses:  # as a browser would: the next one if this won't answer
            try:
                raw = socket.create_connection((address, self.port), TIMEOUT)
            except OSError as exc:
                failure = exc
                continue
            self.sock = self._tls.wrap_socket(raw, server_hostname=self.host)
            return
        raise failure or OSError("no address to connect to")


def _send(host: str, port: int, addresses: list[str], target: str) -> _Reply:
    """One GET to checked addresses only. No proxy, no cookies, and no redirect is followed."""
    conn = _Pinned(host, port, addresses, tls.context())
    try:
        conn.request("GET", target, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
        response = conn.getresponse()
        location = response.headers.get("Location")
        if response.status >= 400 or (response.status in REDIRECTS and location):
            return _Reply(response.status, location, "")  # the body isn't wanted: don't wait
        body = response.read(MAX_BYTES)
        charset = response.headers.get_content_charset() or "utf-8"
        try:
            text = body.decode(charset, errors="replace")
        except LookupError:
            text = body.decode("utf-8", errors="replace")
        return _Reply(response.status, location, text)
    finally:
        conn.close()


def http_get(url: str) -> Page:
    """One polite HTTPS request: a clear user agent, a timeout and a size limit.

    Only public websites are read. A company's site (or a redirect from it) that points at this
    computer, the home network or a router is refused before anything is sent there, and every
    redirect is checked the same way.
    """
    for _hop in range(MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        try:
            port = parts.port or 443
        except ValueError:
            port = 0
        if parts.scheme != "https" or not host or not port:
            raise StealthError(f"Stealth only reads websites over HTTPS: {url}")
        if parts.username or parts.password:
            raise StealthError(f"Stealth doesn't read addresses with a sign-in in them: {host}")
        try:
            found = _addresses(host, port)
            if not found or not all(public_address(a) for a in found):
                raise StealthError(
                    f"{host} isn't a public website, so Stealth didn't read it.",
                    hint="Stealth only reads websites on the public internet.",
                )
            target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            reply = _send(host, port, found, target)
        except (http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
            if tls.refused(exc):
                # Who signed it is asked of the address that was checked as public, not of
                # wherever the name points by now.
                message, hint = tls.blocked(
                    host, host, port, exc=exc, address=found[0], browse=f"https://{parts.netloc}"
                )
                raise StealthError(message, hint=hint) from exc
            reason = getattr(exc, "reason", exc)
            raise StealthError(
                f"Couldn't reach {host}.",
                hint=f"Check the address and your internet connection. ({reason})",
            ) from exc
        if reply.status in REDIRECTS and reply.location:
            url = urljoin(url, reply.location.strip())
            continue
        return Page(url, reply.status, "" if reply.status >= 400 else reply.text)
    raise StealthError(f"{urlsplit(url).hostname} sent Stealth round in circles.")


def _robots(base: str, fetch: Fetch) -> RobotFileParser:
    parser = RobotFileParser()
    try:
        page = fetch(urljoin(base, "/robots.txt"))
    except StealthError:
        page = Page("", 404, "")
    # No robots.txt (or an unreadable one) means no rules.
    parser.parse([] if page.status >= 400 else page.text.splitlines())
    return parser


def _site_name(html: str, domain: str) -> str:
    found = SITE_NAME_RE.search(html)
    if found:
        return unescape(found.group(1)).strip()[:60]
    title = TITLE_RE.search(html)
    if title:
        parts = [p.strip() for p in re.split(r"\s[|\-\u2013\u2014:]\s", unescape(title.group(1)))]
        parts = [p for p in parts if 1 < len(p) <= 40]
        if parts:
            return min(parts, key=len) if len(parts) > 1 else parts[0]
    return domain


def _links(html: str, page_url: str) -> list[tuple[str, str]]:
    return [
        (urljoin(page_url, unescape(href.strip())), re.sub(r"<[^>]+>|\s+", " ", text).strip())
        for href, text in LINK_RE.findall(html)
    ]


def look_up(site: str, fetch: Fetch = http_get) -> Lookup:
    domain = normalise_domain(site)
    home = f"https://{domain}/"
    robots = _robots(home, fetch)
    lookup = Lookup(domain=domain, name=domain)
    own_site = registrable(domain)

    def ours(url: str) -> bool:
        parts = urlsplit(url)
        return parts.scheme == "https" and registrable(parts.hostname or "") == own_site

    queue = [home, *(urljoin(home, path) for path in COMMON_PATHS)]
    seen: set[str] = set()
    best_score = -99
    attempts = 0
    while queue and len(lookup.pages_checked) < MAX_PAGES and attempts < MAX_ATTEMPTS:
        url = queue.pop(0)
        if url in seen or not ours(url):
            continue
        seen.add(url)
        if not robots.can_fetch(USER_AGENT, url):
            lookup.blocked.append(url)
            continue
        attempts += 1  # a page that fails still counts: a site can't keep Stealth busy
        try:
            page = fetch(url)
        except StealthError:
            if url == home:
                raise
            continue
        if page.status >= 400 or not ours(page.url):
            continue
        lookup.pages_checked.append(page.url)
        if url == home:
            lookup.name = _site_name(page.text, domain)
        for found in find_addresses(page.text, domain):
            candidate = replace(found, page=page.url)
            known = next((c for c in lookup.candidates if c.address == candidate.address), None)
            if known is None or known.score < candidate.score:
                lookup.candidates = [c for c in lookup.candidates if c is not known]
                lookup.candidates.append(candidate)
            if candidate.score > best_score:
                best_score, lookup.policy_url = candidate.score, page.url
        for link, text in _links(page.text, page.url):
            if FORM_LINK.search(text) or FORM_LINK.search(link):
                if link.startswith("https://") and link not in lookup.forms:
                    lookup.forms.append(link)
            elif (POLICY_LINK.search(text) or POLICY_LINK.search(link)) and ours(link):
                queue.insert(0, link)  # a policy link beats guessing at paths
    lookup.candidates.sort(key=lambda c: (-c.score, c.address))
    lookup.candidates = lookup.candidates[:6]
    lookup.forms = lookup.forms[:4]
    return lookup
