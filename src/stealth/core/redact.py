"""Blanking a person's details out of text before anyone but them reads it.

Used by the maintainer's read-only reports on a real profile. `blank` removes the details;
`leaks` is the check that nothing got through, and `safe` does both and refuses to return text
that still holds any of them. Company addresses and web hosts are kept: they aren't the person's.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

from stealth.profiles.models import Person

MARK = "[hidden]"
EMAIL = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+", re.IGNORECASE)
NUMBER = re.compile(r"\+?\d[\d ().-]{6,}\d")
POSTCODE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}\b", re.IGNORECASE)
REFERENCE = re.compile(r"\bSTL-[0-9A-F]+\b", re.IGNORECASE)
URL = re.compile(r"(https?://[^/\s<>\"')\]]+)[^\s<>\"')\]]*", re.IGNORECASE)
# "Dear Sam Sample," or "Hi Sam": a name Stealth may not hold in that spelling.
GREETING = re.compile(
    r"\b(dear|hello|hi|hey|attn:?|attention:?)[ \t]+(?!sir\b|madam\b|data\b|customer\b|there\b)"
    r"((mr|mrs|ms|miss|mx|dr)\.?[ \t]+)?[^\W\d_][\w'\u2019-]*([ \t]+[^\W\d_][\w'\u2019-]*){0,3}",
    re.IGNORECASE,
)
# A title and the name after it, and a capitalised word straight after something blanked: the
# rest of a name Stealth holds only part of.
TITLED = re.compile(r"\b(mr|mrs|ms|miss|mx|dr)\.?[ \t]+[^\W\d_][\w'\u2019-]*", re.IGNORECASE)
BESIDE = re.compile(re.escape(MARK) + r"[ \t]+[A-Z][\w'\u2019-]*")
SHORTEST = 3  # shorter pieces ("Jo", "12") would blank half of any text


class LeakError(ValueError):
    """Text that was meant to be blanked still holds one of the person's details."""


def details(person: Person, extra: Iterable[str] = ()) -> list[str]:
    """Every piece of the person's details worth hiding, longest first."""
    whole = [person.display_name, *person.names, *person.emails, *person.addresses]
    whole += [*person.phones, person.date_of_birth or "", *extra]
    found: set[str] = set()
    for value in whole:
        value = value.strip()
        if not value:
            continue
        found.add(value)
        if "@" not in value:
            found.update(re.split(r"[,\n]+", value))  # each line of a postal address
            found.update(re.split(r"[^\w']+", value))  # each word of a name or address
        else:
            local = value.split("@", 1)[0]
            found.add(local)
            found.update(re.split(r"[\W\d_]+", local))  # "sam.sample99" -> sam, sample
    for phone in person.phones:
        digits = re.sub(r"\D", "", phone)
        found.update({digits, digits.lstrip("0"), digits[-9:]})
    pieces = {p.strip() for p in found}
    return sorted(
        (p for p in pieces if (len(p) >= SHORTEST and not p.isdigit()) or len(p) >= 6),
        key=len,
        reverse=True,
    )


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def leaks(text: str, person: Person, extra: Iterable[str] = ()) -> list[str]:
    """The person's details still readable in `text` (each named by kind, never by value)."""
    lowered = text.lower()
    squeezed = _digits(text)
    found = []
    for piece in details(person, extra):
        if piece.isdigit():
            if piece in squeezed:
                found.append("a number")
        elif re.search(r"(?<![^\W_])" + re.escape(piece.lower()) + r"(?![^\W_])", lowered):
            found.append("an email address" if "@" in piece else "a name or address")
    return sorted(set(found))


def blank(
    text: str, person: Person, keep_domains: Iterable[str] = (), extra: Iterable[str] = ()
) -> str:
    """`text` with the person's details, and anything that looks like someone's, blanked.

    Email addresses survive only on `keep_domains` (the company's own). Phone-like numbers,
    postcodes, Stealth references, greetings by name and the paths of web links all go.
    """
    kept = {d.lower().lstrip("@") for d in keep_domains if d}

    def address(match: re.Match[str]) -> str:
        domain = match.group(0).rsplit("@", 1)[1].lower()
        mine = any(domain == d or domain.endswith("." + d) for d in kept)
        return match.group(0) if mine else MARK

    text = URL.sub(lambda m: m.group(1) + "/…", text)
    text = EMAIL.sub(address, text)
    for piece in details(person, extra):
        if piece.isdigit():
            continue
        text = re.sub(
            r"(?<![^\W_])" + re.escape(piece) + r"(?![^\W_])", MARK, text, flags=re.IGNORECASE
        )
    text = GREETING.sub(lambda m: f"{m.group(1)} {MARK}", text)
    text = TITLED.sub(lambda m: f"{m.group(1)} {MARK}", text)
    while BESIDE.search(text):  # "Sam Sample-Jones" where only "Sam" is held: the rest goes too
        text = BESIDE.sub(MARK, text)
    text = NUMBER.sub(MARK, text)
    text = POSTCODE.sub(MARK, text)
    return REFERENCE.sub("STL-" + MARK, text)


def blank_value(
    value: Any, person: Person, keep_domains: Iterable[str] = (), extra: Iterable[str] = ()
) -> Any:
    """The same for stored JSON: every string in it, at any depth, keys included."""
    if isinstance(value, str):
        return blank(value, person, keep_domains, extra)
    if isinstance(value, dict):
        return {
            blank(str(k), person, keep_domains, extra): blank_value(v, person, keep_domains, extra)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [blank_value(v, person, keep_domains, extra) for v in value]
    return value


def safe(
    value: Any, person: Person, keep_domains: Iterable[str] = (), extra: Iterable[str] = ()
) -> str:
    """Blanked text (JSON for anything that isn't a string), or LeakError. Never a leak."""
    cleaned = blank_value(value, person, keep_domains, extra)
    text = cleaned if isinstance(cleaned, str) else json.dumps(cleaned, ensure_ascii=False)
    found = leaks(text, person, extra)
    if found:
        raise LeakError("blanking missed " + ", ".join(found))
    return text
