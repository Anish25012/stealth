"""Turning templates into letters.

The first line of every template is `Subject: ...`, so a letter's subject and body are reviewed
together in one file. Rendering is strict: a missing value is an error, never a blank in a legal
letter.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

import jinja2

from stealth.core.errors import TemplateRenderError
from stealth.core.jurisdictions import Jurisdiction
from stealth.profiles.models import MailAccount, Person

_ENV = jinja2.Environment(
    loader=jinja2.PackageLoader("stealth", "templates"),
    undefined=jinja2.StrictUndefined,
    autoescape=False,  # noqa: S701 - plain-text email, not HTML
    keep_trailing_newline=True,
)


@dataclass(frozen=True)
class Letter:
    subject: str
    body: str


def format_date(value: date) -> str:
    """A date the way a UK letter writes it: 3 March 2027."""
    return f"{value.day} {value.strftime('%B %Y')}"


def has_letter(jurisdiction: Jurisdiction, template: str) -> bool:
    """Whether this country's letters include `template` (some follow-ups are UK-only)."""
    try:
        _ENV.get_template(f"{jurisdiction.template_dir}/{template}.j2")
    except jinja2.TemplateNotFound:
        return False
    return True


def render(jurisdiction: Jurisdiction, template: str, **context: Any) -> Letter:
    name = f"{jurisdiction.template_dir}/{template}.j2"
    try:
        text = _ENV.get_template(name).render(**context)
    except jinja2.TemplateNotFound as exc:
        raise TemplateRenderError(f"Stealth has no letter called {template}.") from exc
    except jinja2.UndefinedError as exc:
        raise TemplateRenderError(f"A letter is missing a detail: {exc.message}") from exc
    first, _, rest = text.partition("\n")
    if not first.startswith("Subject: "):
        raise TemplateRenderError(f"Template {name} must start with a Subject line.")
    return Letter(subject=first.removeprefix("Subject: ").strip(), body=rest.lstrip("\n"))


# Calling codes for the countries Stealth writes from, and whether numbers there start with a 0
# that the international form drops.
CALLING_CODES = {
    "GB": ("44", True),
    "IE": ("353", True),
    "FR": ("33", True),
    "DE": ("49", True),
    "ES": ("34", False),
    "IT": ("39", False),
    "NL": ("31", True),
    "BE": ("32", True),
    "CH": ("41", True),
    "AU": ("61", True),
    "US": ("1", False),
    "CA": ("1", False),
}


def international(phone: str, country: str) -> str:
    """A phone number as companies abroad can use it: "07700 900123" becomes "+44 7700 900123".

    Numbers already starting with + or 00 keep their own country code. Anything Stealth can't
    place is left exactly as the person typed it.
    """
    number = phone.strip()
    if number.startswith("+"):
        return number
    if number.startswith("00") and len(number) > 2:
        return "+" + number[2:].lstrip()
    code = CALLING_CODES.get(country.upper())
    if code is None:
        return number
    digits, trunk = code
    if trunk:
        if not number.startswith("0") or number.startswith("00"):
            return number
        return f"+{digits} {number[1:].lstrip()}"
    if country.upper() in ("US", "CA") and len([c for c in number if c.isdigit()]) == 10:
        return f"+1 {number}"
    if country.upper() in ("ES", "IT") and number[:1].isdigit():
        return f"+{digits} {number}"
    return number


def identity_context(
    person: Person,
    account: MailAccount,
    *,
    extended: bool,
    details: frozenset[str] = frozenset({"name", "email", "phone", "address", "date_of_birth"}),
) -> dict[str, Any]:
    """The personal details a letter may contain.

    This is the single choke point for what leaves the computer. `details` is what this company
    may be sent (see `stealth.registry.details`). Extended-tier companies may owe this person
    nothing, so they get name and email only, the least they need to find a record. Date of
    birth appears only after an explicit opt-in.
    """
    if not person.names or not person.emails:
        raise TemplateRenderError(
            "Add at least one name and one email address to your profile first."
        )
    if extended:
        details = details & {"name", "email"}
    include_dob = person.dob_opt_in and person.date_of_birth and "date_of_birth" in details
    return {
        "person_name": person.display_name,
        "sign_off": person.display_name
        if account.is_own_mailbox
        else f"On behalf of {person.display_name}",
        "on_behalf": not account.is_own_mailbox,
        "extended": extended,
        "names": person.names,
        "emails": person.emails,
        "addresses": person.addresses if "address" in details else [],
        "phones": [international(p, person.country) for p in person.phones]
        if "phone" in details
        else [],
        "date_of_birth": person.date_of_birth if include_dob else None,
    }
