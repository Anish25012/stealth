"""Validation and editing of personal details."""

from __future__ import annotations

import dataclasses
import re

from stealth.core.errors import ProfileError
from stealth.profiles.models import Person

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


CLEARABLE = {"other-names": "names", "addresses": "addresses", "phones": "phones"}


def _cleaned(values: list[str]) -> list[str]:
    """Trimmed, blanks dropped, repeats (ignoring case) dropped, order kept."""
    seen: set[str] = set()
    kept = []
    for value in (" ".join(v.split()) for v in values):
        if value and value.lower() not in seen:
            seen.add(value.lower())
            kept.append(value)
    return kept


def changed_person(
    person: Person,
    *,
    name: str | None,
    other_names: list[str] | None,
    emails: list[str] | None,
    addresses: list[str] | None,
    phones: list[str] | None,
    clear: list[str],
) -> Person:
    """The person's details with the given lists replaced. Anything not given stays as it was."""
    unknown = set(clear) - set(CLEARABLE)
    if unknown:
        raise ProfileError(
            f"Stealth can't clear {', '.join(sorted(unknown))}.",
            hint="Use --clear other-names, --clear addresses or --clear phones.",
        )
    full_name = " ".join((name or person.display_name).split())
    if not full_name:
        raise ProfileError("Your full name can't be empty.")
    current_others = [n for n in person.names if n != person.display_name]
    others = (
        []
        if "other-names" in clear
        else (other_names if other_names is not None else current_others)
    )
    new_emails = _cleaned(emails) if emails is not None else person.emails
    for address in new_emails:
        if not EMAIL_RE.fullmatch(address):
            raise ProfileError(f"{address!r} isn't an email address.")
    if not new_emails:
        raise ProfileError("Keep at least one email address: companies find you by it.")
    return dataclasses.replace(
        person,
        display_name=full_name,
        names=_cleaned([full_name, *others]),
        emails=new_emails,
        addresses=[]
        if "addresses" in clear
        else (_cleaned(addresses) if addresses is not None else person.addresses),
        phones=[]
        if "phones" in clear
        else (_cleaned(phones) if phones is not None else person.phones),
    )
