"""Decide what can safely be entered before touching any controls."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from stealth.core.jurisdictions import Jurisdiction
from stealth.inbox.verify import safe_url
from stealth.profiles.models import MailAccount, Person
from stealth.registry.details import Details
from stealth.templates.render import international


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    name: str = ""
    type: str = "text"
    required: bool = False
    options: list[tuple[str, str]] = field(default_factory=list)  # value, displayed text
    visible: bool = True
    autocomplete: str = ""
    max_length: int = -1
    checked: bool = False


@dataclass(frozen=True)
class Seen:
    url: str
    action: str
    method: str
    fields: list[Field]
    buttons: dict[str, str]
    robot_check: bool = False
    other_forms: bool = False
    purpose: bool = True  # the page says it is for deleting, removing or opting out
    hidden: tuple[str, ...] = ()  # names of the form's hidden boxes (never their values)


@dataclass
class Plan:
    values: dict[str, str | bool]
    send: str | None
    blockers: list[str]
    robot_check: bool
    filled: list[str]


def allowed(url: str, domains: Iterable[str], demo_origin: str | None = None) -> bool:
    if re.search(r"[\s\\\x00-\x1f]", url):
        return False
    try:
        parts = urlsplit(url)
        if demo_origin is not None:
            return bool(
                re.fullmatch(r"http://127\.0\.0\.1:[1-9]\d{0,4}", demo_origin)
                and parts.port
                and f"{parts.scheme}://{parts.netloc}" == demo_origin
            )
        host = (parts.hostname or "").rstrip(".")
        return bool(
            re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", host)
            and not host.endswith((".localhost", ".local", ".internal"))
            and safe_url(
                url,
                {d.lower().rstrip(".") for d in domains if "." in d.strip(".")},
                reserved=True,
            )
        )
    except ValueError:
        return False


# Hidden boxes are sent with the form without anyone seeing them. Their names say enough.
UNWANTED_HIDDEN = re.compile(
    r"market|newsletter|subscri|opt[-_ ]?in|offers?\b|promo|partner|consent|sign[-_ ]?up|"
    r"register|create[-_ ]?account|terms",
    re.I,
)

LAWS = {
    "uk": "the UK GDPR",
    "eu": "the GDPR",
    "ch": "the Swiss FADP",
    "us-ca": "the CCPA",
    "ca": "PIPEDA",
    "au": "the Privacy Act 1988",
}
ALIASES = {
    "name": "name|full name|first and last name|contact name",
    "first": "first name|given name|forename|firstname",
    "last": "last name|family name|surname|lastname",
    "email": "(?:(?:confirm|repeat|re enter|retype|contact) )?e ?mail(?: address)?"
    "|email confirmation",
    "phone": "(?:mobile|telephone|phone|tel|contact)(?: number)?|mobile phone number",
    "address": "address|street address|postal address|home address|mailing address",
    "line1": "(?:street )?address ?(?:line ?)?1|address line one",
    "line2": "(?:street )?address ?(?:line ?)?2|address line two",
    "town": "town|city|town city|town or city|address level2",
    "postcode": "post ?code|postal code|zip(?: code)?",
    "country": "country|country name|country of residence",
    "message": "message|request details|details of (?:your |my )?request|describe your request",
    "request": "request type|type of request|requesttype|request|privacy request type",
}
DELETE = (
    r"(?:right to )?(?:erasure|deletion|delete|erase)"
    r"(?: (?:my |personal |my personal )?data| request|information)?"
)
CONSENT = (
    r"i (?:confirm (?:that )?(?:i am the person this request is about|"
    r"the information (?:provided )?is accurate)|"
    r"agree to the privacy notice for (?:handling|processing) this request)"
)
MARKET = (
    r"market|offer|newsletter|partner|update|promot|advert|subscribe|news|campaign|commercial|sales"
)


def normal(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", re.sub("([a-z])([A-Z])", r"\1 \2", text).lower()).strip()


def identify(f: Field) -> str:
    matches = set()
    for raw in (f.label, f.name, f.autocomplete):
        token = normal(raw).removeprefix("your ").removesuffix(" required")
        for key, pattern in ALIASES.items():
            if re.fullmatch(pattern, token):
                matches.add(key)
        if raw == f.label and token and not matches and f.type != "select":
            return ""
    if f.type in ("email", "tel"):
        matches.add("email" if f.type == "email" else "phone")
    if len(matches) != 1 or f.type not in ("text", "textarea", "select", "email", "tel"):
        return ""
    return matches.pop()


def data(person: Person, details: Details, j: Jurisdiction) -> dict[str, str]:
    result = {"message": f"Please erase my personal data under {LAWS[j.template_dir]}."}
    if "name" in details:
        result["name"] = person.display_name
        names = person.display_name.split()
        if len(names) == 2:
            result.update(first=names[0], last=names[1])
    if "email" in details and person.emails:
        result["email"] = person.emails[0]
    if "phone" in details and person.phones:
        result["phone"] = international(person.phones[0], person.country)
    if "address" in details:
        result["country"] = "United Kingdom" if person.country == "GB" else person.country
        if person.addresses:
            address = person.addresses[0]
            result["address"] = address
            lines = re.split(r"\s*[,\n]\s*", address.strip())
            if len(lines) in (3, 4):
                result.update(line1=lines[0], town=lines[-2], postcode=lines[-1])
                if len(lines) == 4:
                    result["line2"] = lines[1]
    return result


def plan(
    seen: Seen,
    person: Person,
    account: MailAccount | None,
    details: Details,
    jurisdiction: Jurisdiction,
    domains: Iterable[str],
    *,
    demo_origin: str | None = None,
) -> Plan:
    p = Plan({}, None, [], seen.robot_check, [])
    domains = set(domains)
    if not all(allowed(u, domains, demo_origin) for u in (seen.url, seen.action)):
        p.blockers.append("The page or its send address is outside the company's approved site.")
        return p
    if seen.other_forms:
        p.blockers.append("Stealth cannot tell which form to use.")
    if not seen.purpose:
        # A contact, sign-up or newsletter form on the right site is still the wrong form.
        p.blockers.append("Stealth cannot tell that this is the company's removal form.")
    if any(UNWANTED_HIDDEN.search(name) for name in seen.hidden):
        p.blockers.append("The form quietly adds a marketing or sign-up choice.")
    if seen.method.lower() != "post":
        p.blockers.append("The form does not send details privately by POST.")
    if len(seen.buttons) != 1 or normal(next(iter(seen.buttons.values()))) not in {
        "submit",
        "submit request",
        "send",
        "send request",
        "submit my request",
        "submit erasure request",
    }:
        p.blockers.append("Stealth cannot identify a single send button.")
    else:
        p.send = next(iter(seen.buttons))
    if account and not account.is_own_mailbox:
        p.blockers.append("Please make this request on the person's behalf yourself.")
    available = data(person, details, jurisdiction)
    radios = [f for f in seen.fields if f.visible and f.type == "radio"]
    choices = [
        f
        for f in radios
        if re.fullmatch(DELETE, normal(f.label))
        and normal(f.name) in ("request", "request type", "requesttype", "type of request")
    ]
    for f in seen.fields:
        if not f.visible:
            if f.checked:
                p.blockers.append("A hidden choice is already ticked.")
            if f.required:
                p.blockers.append("A required box is hidden.")
            continue
        label = normal(f.label)
        text = normal(f.label + " " + f.name + " " + f.autocomplete)
        key = identify(f)
        value: str | bool = available.get(key, "")
        if f.type == "password" or re.search(r"password|create (?:an )?account|sign up", text):
            p.blockers.append("The form wants you to create an account or enter a password.")
            continue
        if f.type == "file" or re.search(
            r"\b(id|passport|photo|identification|upload|identity document)\b", text
        ):
            p.blockers.append("The form asks for a file or proof of identity.")
            continue
        if re.search(
            r"signature|sign here|payment|credit card|debit card|\b(pay|card|cc|billing)\b", text
        ):
            p.blockers.append("The form asks for a signature or payment.")
            continue
        if re.search(MARKET, text):
            if f.required or f.checked:
                p.blockers.append("A box about marketing needs your attention.")
            continue
        if f.type == "checkbox":
            key = "declaration"
            value = bool(re.fullmatch(CONSENT, label))
            if not value and f.checked:
                p.blockers.append("An unfamiliar declaration is already ticked.")
        elif f.type == "radio":
            key = "request"
            value = len(choices) == 1 and f == choices[0]
            if not value and len(choices) == 1 and choices[0].name == f.name:
                continue
        elif f.type == "select":
            options = [
                v
                for v, t in f.options
                if (key == "request" and re.fullmatch(DELETE, normal(t)))
                or (
                    key == "country"
                    and value
                    and normal(t) in {normal(str(value)), normal(person.country)}
                )
            ]
            value = options[0] if len(options) == 1 else ""
        if not value or (isinstance(value, str) and 0 <= f.max_length < len(value)):
            if f.required or (key == "request" and f.type != "radio") or f.checked:
                p.blockers.append(
                    "Stealth cannot safely fill the required " + (key or "unrecognised") + " box."
                )
            continue
        p.values[f.key] = value
        if key not in p.filled:
            p.filled.append(key)
    if not p.values and not p.blockers:
        p.blockers.append("Stealth could not identify any boxes to fill.")
    if p.blockers:
        return Plan({}, None, p.blockers, p.robot_check, [])
    return p
