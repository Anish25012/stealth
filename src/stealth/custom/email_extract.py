"""Finding the right address in a privacy policy.

Policies list many addresses: sales, press, jobs, a parent company's lawyers. The one that matters
is the privacy or data protection contact, usually named near words like "data protection officer"
or "your rights". Each address found gets a score from its name, its domain and the words around
it, so the likeliest one is offered first, with the sentence it came from as evidence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html import unescape
from itertools import islice

EMAIL_RE = re.compile(
    r"(?<![\w.+-])[A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@"
    r"[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24}\b"
)
# "privacy [at] acme [dot] com" and "privacy(at)acme(dot)com"
_AROUND = r"\s{0,9}(?:\[\s{0,9}%s\s{0,9}\]|\(\s{0,9}%s\s{0,9}\)|\{\s{0,9}%s\s{0,9}\})\s{0,9}"
AT_RE = re.compile(_AROUND % (("at",) * 3), re.IGNORECASE)
DOT_RE = re.compile(_AROUND % (("dot",) * 3), re.IGNORECASE)
SKIPPED_RE = re.compile(r"<(script|style)\b", re.IGNORECASE)
MAILTO_RE = re.compile(r"mailto:([^\"'?>\s]{1,320})", re.IGNORECASE)
MOST = 50  # addresses on one page
LOOKED_AT = 1_000  # places on it where there is one

PRIVACY_NAMES = (
    "dpo",
    "privacy",
    "dataprotection",
    "data.protection",
    "data-protection",
    "dataprivacy",
    "data.privacy",
    "gdpr",
    "dsar",
    "dsr",
    "rights",
    "compliance",
    "legal",
)
UNLIKELY_NAMES = (
    "noreply",
    "no-reply",
    "donotreply",
    "sales",
    "marketing",
    "press",
    "media",
    "jobs",
    "careers",
    "recruitment",
    "hr",
    "invoice",
    "billing",
    "abuse",
    "webmaster",
)
CONTEXT_WORDS = re.compile(
    r"data protection officer|\bdpo\b|privacy|personal (data|information)|gdpr|erasure|"
    r"delete|your rights|subject access|data subject|opt[- ]out",
    re.IGNORECASE,
)
NOT_EMAIL_ENDINGS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")


@dataclass(frozen=True)
class Candidate:
    address: str
    score: int
    context: str  # the words around it on the page
    same_site: bool
    page: str = ""  # the page it was found on, once a lookup has placed it

    @property
    def reasons(self) -> list[str]:
        local = self.address.split("@", 1)[0]
        found = []
        if any(name in local for name in PRIVACY_NAMES):
            found.append("a privacy address")
        if CONTEXT_WORDS.search(self.context):
            found.append("named near privacy wording")
        if not self.same_site:
            found.append("on a different website")
        return found


def without_tags(html: str) -> str:
    """A page with every tag, script and style sheet turned into a space.

    Each part of the page is looked at a fixed number of times, whatever is on it. (One pattern
    for the lot takes minutes over a small page of nothing but "<style".)"""
    parts, at = [], 0
    unclosed: set[str] = set()
    while (start := html.find("<", at)) >= 0:
        parts.append(html[at:start])
        end = -1
        skipped = SKIPPED_RE.match(html, start)
        if skipped and (name := skipped.group(1).lower()) not in unclosed:
            closing = re.compile(rf"</{name}\s{{0,9}}>", re.IGNORECASE).search(html, skipped.end())
            if closing:
                end = closing.end() - 1
            else:
                unclosed.add(name)  # nor is there one for any that come after it
        if end < 0:
            end = html.find(">", start + 2)  # "<>" is no tag
        if end < 0:
            at = start
            break
        parts.append(" ")
        at = end + 1
    return "".join([*parts, html[at:]])


def page_text(html: str) -> str:
    return re.sub(r"[ \t\r\f\v]+", " ", unescape(without_tags(html)))


def _deobfuscate(text: str) -> str:
    return DOT_RE.sub(".", AT_RE.sub("@", text))


def registrable(domain: str) -> str:
    """Near enough for matching: "privacy.acme.co.uk" and "acme.co.uk" give "acme.co.uk"."""
    labels = domain.lower().strip(".").split(".")
    second_level = {"co", "org", "ac", "gov", "me", "ltd", "plc", "net", "com"}
    if len(labels) >= 3 and labels[-2] in second_level and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def find_addresses(html: str, site_domain: str) -> list[Candidate]:
    """Every plausible contact on the page, likeliest first, up to `MOST`."""
    text = _deobfuscate(page_text(html))
    found: dict[str, Candidate] = {}
    hits = [(m.group(), m.start()) for m in islice(EMAIL_RE.finditer(text), LOOKED_AT)]
    links = dict.fromkeys(unescape(m.group(1)) for m in MAILTO_RE.finditer(html))
    hits += [(link, -1) for link in islice(links, MOST)]
    lowered = text.lower()
    site = registrable(site_domain)
    for raw, at in hits:
        address = raw.strip(".").lower()
        if address.endswith(NOT_EMAIL_ENDINGS) or "@" not in address:
            continue
        local, domain = address.split("@", 1)
        context = _around(text, at if at >= 0 else lowered.find(address))
        same_site = registrable(domain) == site
        score = 0
        if any(name in local for name in PRIVACY_NAMES):
            score += 3
        if any(local.startswith(name) for name in UNLIKELY_NAMES):
            score -= 4
        if CONTEXT_WORDS.search(context):
            score += 2
        score += 2 if same_site else -1
        candidate = Candidate(address, score, context, same_site)
        if address not in found or found[address].score < score:
            found[address] = candidate
    return sorted(found.values(), key=lambda c: (-c.score, c.address))[:MOST]


def _around(text: str, at: int, width: int = 110) -> str:
    if at < 0:
        return ""
    start, end = max(0, at - width), min(len(text), at + width)
    return re.sub(r"\s+", " ", text[start:end]).strip()
