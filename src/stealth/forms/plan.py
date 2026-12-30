"""Decide what can safely be entered before touching any controls."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlsplit

from stealth.core.jurisdictions import Jurisdiction
from stealth.inbox.verify import safe_url
from stealth.profiles.models import MailAccount, Person
from stealth.registry.details import Details
from stealth.templates.render import international


@dataclass(frozen=True)
class Field:
    key: str
    label: str  # for a tick box or a choice, only the words a person can see
    name: str = ""
    type: str = "text"
    required: bool = False
    options: list[tuple[str, str]] = field(default_factory=list)  # value, displayed text
    visible: bool = True
    autocomplete: str = ""
    max_length: int = -1
    checked: bool = False
    value: str = field(default="", repr=False)  # what it holds now and would send
    hint: str = ""  # words for this box that aren't on show, such as an aria-label


@dataclass(frozen=True)
class Seen:
    url: str
    action: str
    method: str
    fields: list[Field]
    buttons: dict[str, str]
    robot_check: bool = False
    other_forms: bool = False
    purpose: bool = True  # the form says it is for deleting, removing or opting out
    hidden: tuple[str, ...] = ()  # names of the form's hidden boxes
    # Everything the form would send as it stands, and what a script would slip in as it goes.
    sends: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    adds: bool = False
    words: str = field(default="", repr=False)  # the form's own visible words
    heading: str = ""  # its heading and legends
    # The form and what stands round it, line by line, and whether each is a heading; every word
    # drawn on the page; and any a script could have kept from the reading of it.
    near: tuple[tuple[str, bool], ...] = field(default=(), repr=False)
    page: str = field(default="", repr=False)
    aside: str = field(default="", repr=False)
    clear: tuple[str, ...] = field(default=(), repr=False)  # words with nothing lying over them
    huge: bool = False  # far more than a form needs, so it wasn't read
    off: tuple[str, ...] = ()  # buttons switched off, perhaps until the form is filled in
    others: tuple[str, ...] = ()  # words on buttons that don't send the form by themselves
    invalid: tuple[str, ...] = ()  # boxes that don't hold what the form accepts


@dataclass
class Plan:
    values: dict[str, str | bool]
    send: str | None
    blockers: list[str]
    robot_check: bool
    filled: list[str]
    # What was typed or chosen, as the person reads it: which box, and the words in it.
    typed: list[tuple[str, str]] = field(default_factory=list, repr=False)


def listed_as(url: str, listed: Collection[str]) -> bool:
    """Whether `url` is one of these exact addresses, whatever comes after a "?" or "#"."""
    return not re.search(r"[\s\\\x00-\x1f]", url) and re.split(r"[?#]", url)[0] in listed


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


# Words that make a form more than a removal request. Boxes are sent by name and value, hidden
# ones without anyone seeing them, so their names and values are read as well as the page.
MARKETING = re.compile(
    r"\b(?:e ?)?marketing\b|newsletter|mailing list|subscri|\bopt ?in\b|\boffers?\b|"
    r"\bpartners?\b|\bpromo|third part(?:y|ies)"
)
# Where to go instead if you are in business with them, or how to end their emails: no word
# about sharing or sending anything.
NOT_FOR_YOU = re.compile(
    r"\bif you are a (?:customer or partner|partner or customer) of\b|"
    r"\bfor information on how to unsubscribe\b"
)
UNWANTED_HIDDEN = re.compile(
    MARKETING.pattern + r"|\bconsent|\bsign ?up\b|\bregister\b|create ?account|\bterms\b|"
    r"\b(?:keep|cancel|undo|withdraw) |\bpay(?:ment)?\b|\bdonat"
)
# What Stealth itself never put there but is no choice of anybody's: proof that the form is the
# site's own, and which form it is. By name, and only with a value that says nothing.
HARMLESS_NAMES = re.compile(
    r"(?:csrf|xsrf|authenticity|request verification|form)(?: ?(?:middleware)? ?token)|"
    r"csrf|xsrf|token|nonce|wpnonce|wp nonce|form ?id|form (?:key|build id)|charset|utf8"
)
OPAQUE = re.compile(r"[\w+/=.:|~%\u2713-]{1,1000}")
# The answers a robot check puts in a form, by their exact names.
ROBOT_FIELDS = ("g-recaptcha-response", "h-captcha-response", "cf-turnstile-response")
# A value nobody typed that reads as agreeing to something, or as another kind of request.
AGREED = re.compile(
    UNWANTED_HIDDEN.pattern + r"|\bnews\b|\bmailing ?list|\breceive\b|\bupdates?\b|\bagree|"
    r"\ballow\b|"
    r"\bpermission|\bopt(?:ed)? ?in\b|\baccept|\bshar(?:e|ing)\b|\baffiliate|\bauthori[sz]|"
    r"\b(?:e ?mail|sms|text|call|phone|contact) ?(?:me|ok|alerts?|consent)\b"
)
OTHER_KIND = re.compile(
    r"\b(?:access|copy|correct(?:ion)?|rectif\w*|restrict\w*|portab\w*|object(?:ion)?|transfer|"
    r"know|enquir\w*|inquir\w*|complain\w*|question|sales|support)\b"
)
TOO_BIG = "Their page is far bigger than a form needs, so please check it yourself."
WORDS: tuple[tuple[re.Pattern[str], str], ...] = (
    (MARKETING, "The form mentions marketing, so please read it yourself."),
    (
        re.compile(
            r"\b(?:cancel|withdraw|stop|undo|reverse|revoke|pause)\b[^.\n]{0,30}"
            r"\b(?:delet|eras|remov|request)|\bkeep (?:my|your) (?:account|data|details|record)|"
            r"\bchanged your mind"
        ),
        "The form looks like one for cancelling a removal.",
    ),
    (
        re.compile(
            r"\bcreate (?:an|your|my) account|\bsign up\b|\bby registering\b|"
            r"\bpay(?:ment)? (?:of|a|an|the|by|with|now|\d|£)|\bcharged? (?:a|you)\b|"
            r"[£$€] ?\d|\b\d+ (?:pounds|dollars|euros)|\b(?:credit|debit) card"
        ),
        "The form mentions an account or a payment, so please read it yourself.",
    ),
    (
        re.compile(
            r"\b(?:upload|attach|enclose|provide|include|send|supply)\b[^.\n]{0,50}"
            r"\b(?:photo|passport|driving licen[cs]e|identification|proof of (?:id|identity|"
            r"address)|your id)\b|\bsign (?:here|below)\b|\byour signature\b"
        ),
        "The form asks for a file or proof of identity.",
    ),
)
# Agreeing to something by sending the form, wherever on the page it says so. Tighter than the
# words above, which are for the form itself: a page's footer may mention its newsletter.
_BY_SENDING = (
    r"\b(?:submit\w*|send(?:ing)?|click\w*|press\w*|complet\w*|provid\w*|enter(?:ing)?|"
    r"continu\w*|fill\w*|using|this form|you will|we will|you'll|we'll)\b"
)
AGREES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:agree|consent|opt in|authori[sz]e|permission|accept|happy|allow)\b[^.]{0,120}"
            r"(?:\breceiv|marketing|newsletter|\boffers?\b|\bpromo|\be?-?mails? (?:and|or)\b|"
            r"\bcalls?\b|\btexts?\b|\bsms\b|\bpartners?\b|\baffiliates?\b|third part|"
            r"\bshar(?:e|ing)\b|"
            r"\bcontact(?:ed)? (?:you|me) (?:about|with|by)|\bbe contacted\b)|"
            + _BY_SENDING
            + r"[^.]{0,80}(?:marketing|newsletter|\bsubscri|mailing list)"
        ),
        "The page says that sending the form agrees to marketing or sharing, so please read it "
        "yourself.",
    ),
    (
        re.compile(
            r"\b(?:submitting|sending|clicking|pressing|click|press|submit)\b[^.]{0,80}"
            r"\b(?:agree\w*|accept\w*|consent\w*|bound)\b[^.]{0,80}"
            r"\b(?:terms|conditions|user agreement)\b"
        ),
        "The page says that sending the form agrees to their terms, so please read them yourself.",
    ),
    (
        re.compile(
            r"\b(?:electronic|digital|e-?) ?signature|\be-?sign(?:ed|ing)?\b|penalty of perjury|"
            r"\b(?:is|as|constitutes?|counts? as|be) (?:your|my|a) (?:legal )?signature|"
            r"\btyping your (?:full )?name\b"
        ),
        "The page treats sending the form as a signature, so please do it yourself.",
    ),
    (
        re.compile(
            _BY_SENDING + r"[^.]{0,60}\b(?:open|creat|start|set|activat|regist)\w*\b[^.]{0,30}"
            r"\b(?:account|membership|subscription|trial)\b"
        ),
        "The page says that sending the form opens an account, so please read it yourself.",
    ),
    (
        re.compile(
            _BY_SENDING + r"[^.]{0,60}(?:\bpay\b|\bpayment\b|\bbe (?:charged|billed)|"
            r"\b(?:charge|bill) (?:you|your)\b|[£$€] ?\d)|\bagree to pay\b"
        ),
        "The page mentions a payment, so please read it yourself.",
    ),
)
# A heading that says the form is for something else.
OTHER_PURPOSE = re.compile(
    r"\bcontact (?:us|sales|form|our)|\bget in touch|\bdemo\b|\bquote\b|\bsales\b|"
    r"\bstay (?:up to date|in touch|informed)|\bjoin (?:us|our)|\bnews\b|\bfeedback\b|"
    r"\benquir|\binquir|\bsupport request"
)
# What a removal form says about itself: in its heading, button, labels or choices. Not in the
# page's title, its address or the text around it: a privacy policy says all of this too.
REMOVAL = re.compile(
    r"\beras|\bdelet|\bremov|\bopt(?:ing)?[- ]?out\b|\bright to be forgotten|"
    r"\bdo not sell|\bsuppress|\bunlist"
)
# A heading that belongs under a bigger one, which then says what the form is.
NEUTRAL = re.compile(
    r"\b(?:your|personal|contact|my) (?:details|information|request)\b|\babout you\b|"
    r"\bstep \d|\brequest details\b|\brequest form\b|\byour rights\b"
)


def plain(text: str) -> str:
    """Words as a person reads them: no letters that aren't drawn, and one kind of each."""
    text = "".join(
        c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf"
    )
    return re.sub(r"[ \t]+", " ", text.replace("\u2019", "'").lower())


def heading_of(headings: Iterable[str], legends: Iterable[str]) -> str:
    """The form's own heading, from those above it, nearest first."""
    own = []
    for heading in headings:
        own.append(heading)
        asks = NEUTRAL.search(plain(heading)) or ASKS_EMAIL.fullmatch(normal(heading))
        if REMOVAL.search(plain(heading)) or not asks:
            break
    return "\n".join([*own, *legends])


def is_removal(heading: str, fields: Iterable[Field], buttons: Iterable[str]) -> bool:
    said = [heading, *buttons]
    for f in fields:
        if f.visible:
            said += [f.label, *(text for _, text in f.options)]
    return any(REMOVAL.search(plain(s)) for s in said)


Pair = tuple[str, str]


def extras(seen: Seen, ours: Iterable[Pair] = ()) -> list[Pair]:
    """What the form would send, or puts in its address, that Stealth didn't type (`ours`), and
    that isn't on the short list of things that never matter."""
    left = [(n, v.replace("\r\n", "\n")) for n, v in ours]
    found = []
    for name, value in [*seen.sends, *parse_qsl(urlsplit(seen.action).query)]:
        if (name, value.replace("\r\n", "\n")) in left:
            left.remove((name, value.replace("\r\n", "\n")))
        elif not value or name in ROBOT_FIELDS:
            continue
        elif not (HARMLESS_NAMES.fullmatch(normal(name)) and OPAQUE.fullmatch(value)):
            found.append((name, value))
    return found


def show_extras(p: Plan, seen: Seen, ours: Iterable[Pair] = ()) -> None:
    """List those with what Stealth filled in, for the person to see before they agree."""
    p.typed = [t for t in p.typed if t[0] != "hidden"]
    p.typed += [("hidden", f"{name}: {value}") for name, value in extras(seen, ours)]


def unwanted(seen: Seen, ours: Iterable[Pair] = ()) -> list[str]:
    """Why this form should be left to the person: what it says, and what it would send that
    Stealth didn't put there. Read before anything is typed and again afterwards."""
    found = []
    everything = re.sub(r"\s+", " ", plain("\n".join([seen.page, seen.words, seen.aside])))
    found += [reason for pattern, reason in AGREES if pattern.search(everything)]
    words = plain("\n".join([seen.heading, seen.words, *seen.buttons.values()]))
    words = NOT_FOR_YOU.sub("", words)
    found += [reason for pattern, reason in WORDS if pattern.search(words)]
    if OTHER_PURPOSE.search(plain(seen.heading)):
        found.append("The form looks like a contact or sign-up form.")
    ours = list(ours)
    typed = {name for name, _ in ours}
    quiet = list(seen.hidden) + [t for p in seen.sends if p[0] not in typed for t in p]
    quiet.append(urlsplit(seen.action).path.lower().replace("unsubscri", ""))
    added = extras(seen, ours)
    if any(UNWANTED_HIDDEN.search(normal(text) + " ") for text in quiet) or any(
        AGREED.search(normal(text) + " ") for pair in added for text in pair
    ):
        found.append("The form quietly adds a marketing or sign-up choice.")
    if any(OTHER_KIND.search(normal(v)) and not REMOVAL.search(plain(v)) for _, v in added):
        found.append("The form is already set to ask for something other than removal.")
    if any(len(n) + len(v) > 300 or not (n + v.replace("\n", " ")).isprintable() for n, v in added):
        found.append("The form sends something Stealth can't show you.")
    if BY_HAND.search(everything):
        found.append("The company asks for this form to be done by hand, so please do it yourself.")
    if seen.adds:
        found.append("The form adds something of its own when it's sent.")
    return found


# The words on a button that sends the request, and on one that only leads to the next step.
SENDS = {
    "submit", "submit request", "send", "send request", "submit my request",
    "submit erasure request", "submit your request", "send my request", "submit removal request",
    "submit deletion request", "submit opt out request", "submit opt out", "opt out", "opt me out",
    "remove me", "remove yourself", "remove my data", "remove my information", "delete my data",
    "delete my information", "erase my data", "request removal", "request deletion",
    "request erasure",
}  # fmt: skip
STEPS = re.compile(
    r"(?:save and )?continue|next(?: step)?|proceed|start|get started|search|find(?: me| my .*)?|"
    r"begin(?: (?:the |my )?(?:removal|opt out|deletion))?(?: process| request)?|"
    r"(?:get|send|request|email me)(?: me)?(?: an?| the| my)? (?:verification |confirmation )?"
    r"(?:code|link|information|email)|"
    r"(?:get|send|request) (?:verification|confirmation)(?: .*)?|"
    r"verify(?: my| your)?(?: e ?mail(?: address)?| identity)?"
)
FIRST_STEP = "This is only the first step of the company's form, so please do it yourself."
# The page says that more comes after this form.
MORE_STEPS = re.compile(
    r"\bstep (?:1|one) of\b|\bthen be (?:prompted|asked|taken|shown)\b|"
    r"\bto find the (?:data|records?|listings?|profiles?) (?:to|you)\b"
)
# Or that only a person may fill it in.
BY_HAND = re.compile(
    r"\b(?:automated (?:tools?|requests?|submissions?|programs?|software|means)|automation|bots?|"
    r"ai agents?|scripts)\b[^.]{0,60}\b(?:(?:is|are|will be) (?:blocked|prohibited|forbidden|"
    r"banned|rejected|refused|ignored|not (?:allowed|permitted|accepted)))|"
    r"\b(?:must|should|has to|have to|needs? to|can only|may only) (?:only )?be (?:completed|"
    r"filled (?:in|out)|submitted|done|made) (?:manually|by hand|by an? (?:person|human)\b)|"
    r"\bcomplete (?:the|this) form (?:manually|by hand)\b|"
    r"\b(?:do not|don't|may not|must not|cannot) use (?:any )?(?:automated|automation|bots?\b|"
    r"scripts\b|ai agents?)"
)
# "Leave this field empty": a trap for robots, and there for nobody to fill in.
TRAP = re.compile(
    r"(?:please )?(?:leave|keep) (?:this |it )?(?:field |box )?(?:blank|empty)|"
    r"(?:please )?(?:do not|don t) fill (?:this |it )?(?:field |box )?(?:in|out)?"
)
# Every box is needed, whatever the box itself says.
ALL_NEEDED = re.compile(
    r"\ball (?:the )?(?:fields|boxes) (?:(?:below|above) )?(?:(?:are|must be) )?"
    r"(?:required|mandatory|needed|completed|filled)\b|"
    r"\b(?:complete|fill (?:in|out))\b[^.]{0,40}\b(?:in (?:its entirety|full)\b|"
    r"all (?:the )?(?:fields|boxes)\b)"
)
ASKS_EMAIL = re.compile(
    r"(?:please )?(?:input|enter|type|provide|give us) your e ?mail(?: address)?(?: here| below)?"
)
# Who the request is for.
MYSELF = re.compile(
    r"(?:yes )?(?:(?:this request is |i am (?:submitting|making) this request |it is )?"
    r"(?:for |on behalf of )?(?:myself|me)|on my own behalf|"
    r"i am the (?:consumer|data subject|individual|person)(?: this request is about)?)"
)
SOMEBODY = re.compile(
    r"\b(?:someone|somebody|another|agent|behalf|guardian|parent|child|minor|household|family|"
    r"represent\w*|third party|other)\b"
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
    "first": "first name|given name|forename|firstname|fname",
    "last": "last name|family name|surname|lastname|lname",
    "email": "(?:(?:confirm|repeat|re enter|retype|contact) )?e ?mail(?: address)?"
    "|email confirmation",
    "phone": "(?:mobile|telephone|phone|tel)(?: number)?|contact number|mobile phone number",
    "address": "address|street address|postal address|home address|mailing address",
    "line1": "street address|(?:street )?address ?(?:line ?)?1|address line one",
    "line2": "(?:street )?address ?(?:line ?)?2|address line two",
    "town": "town|city|town city|town or city|address level2",
    "county": "county",
    "state": "(?:us )?state(?: (?:or )?(?:province|region))?|(?:us )?state of residence",
    "postcode": "post ?code|postal code|zip(?: code)?",
    "country": "country|country name|country of residence",
    "message": "message|request details|details of (?:your |my )?request|describe your request",
    "request": "request type|type of request|requesttype|request|privacy request type",
}
DELETE = (
    r"(?:right to )?(?:erasure|deletion|delete|erase)"
    r"(?: (?:my )?(?:personal )?(?:data|information)| request)?"
    r"|(?:personal )?(?:data|information) (?:deletion|erasure)(?: request)?"
    r"|remove me from your (?:database|records)"
)
# A choice about what kind of request this is, whichever kind.
KIND = re.compile(
    r"\b(?:delet|eras|remov|access|copy|correct|rectif|restrict|portab|object|transfer)|"
    r"\bopt ?out\b|\bdo not sell|\bknow\b|\bright to"
)
# A choice that plainly asks for removal: these words, and none that make it something else.
WANTS = re.compile(
    r"\b(?:delet|eras|remov)\w*\b.*\b(?:data|information|records?|profile|listing|me)\b|"
    r"\b(?:data|information|records?|profile|listing) (?:deletion|erasure|removal)\b|"
    r"\bright to (?:erasure|deletion|delete|be forgotten)\b|"
    r"\bdo not (?:sell|share)\b.*\b(?:data|information)\b|"
    r"\bopt(?:ing)? ?out of (?:the )?(?:sale|sharing)\b"
)
NOT_PLAIN = re.compile(
    r"\b(?:not|never|cancel|withdraw|undo|keep|unless|except|opt(?:ing)? ?in|access|copy|correct|"
    r"rectif\w*|updat\w*|restrict\w*|object\w*|transfer|port|portab\w*|know|account|e ?mails?|"
    r"newsletters?|marketing|mailing|texts?|calls?|behalf|someone|agent|agree\w*|confirm\w*|"
    r"certify|declare|consent\w*|understand|acknowledge|authori[sz]\w*)\b"
)
# An example or an instruction where the name of an email box should be.
EXAMPLE_EMAIL = re.compile(
    r"\s*(?:e\.?g\.?,? *)?[^\s@]+@[^\s@]+\.[a-z]+\s*|"
    r"\s*(?:please )?(?:enter|type) (?:your )?e-?mail(?: address)?(?: here)?\W*",
    re.I,
)
# Not proof of who somebody is: a site's own number for them, and why a box is there.
NOT_AN_ID = re.compile(
    r"\b(?:pseudonymous|user|customer) (?:user )?id\b(?! (?:card|document|photo))|"
    r"\bfor identification (?:(?:and )?(?:quality|correspondence) )?purposes\b"
)
# "Update my data" is asking for it to be put right, not for news.
PUT_RIGHT = re.compile(
    r"\bupdate (?:my|your) (?:personal )?(?:data|information|details|records?)\b"
)
DEVICE_ID = re.compile(
    r"\b(?:digital|android|device|advertis(?:ing|er)|mobile ad\w*|ad|cookie) (?:id|identifier)s?\b|"
    r"\b(?:idfa|gaid|aaid|maid)\b"
)
CONSENT = (
    r"i confirm (?:that )?(?:i am the person this request is about|"
    r"the information (?:provided )?is accurate)"
)
MARKET = (
    r"market|offer|newsletter|partner|update|promot|advert|subscribe|news|campaign|commercial|"
    r"sales|third part|mailing list|\bopt ?in\b"
)
# The name of each box in a sentence.
BOXES = {
    "name": "your name",
    "first": "your first name",
    "last": "your surname",
    "email": "your email address",
    "phone": "your phone number",
    "address": "your address",
    "line1": "the first line of your address",
    "line2": "the second line of your address",
    "town": "your town",
    "county": "your county",
    "state": "a US state",
    "postcode": "your postcode",
    "country": "your country",
    "message": "your message",
    "request": "the type of request",
    "declaration": "a declaration",
    "whose": "who the request is for",
    "law": "which law applies",
}
CONFIRM = re.compile(r"\b(?:confirm|confirmation|repeat|re ?enter|re ?type|again|verify)\b")
# To do with their emails only, so no kind of request about data at all.
EMAILS_ONLY = re.compile(
    r"(?:i want to )?opt(?:ing)? ?out of (?:marketing )?e ?mails(?: from \w+)?"
)
# Which law the request is made under, and the answer that is true of somebody in the UK or EU.
LAW_ASKED = re.compile(
    r"(?:applicable |relevant |privacy |data protection )?(?:regulation|law|legislation)|"
    r"(?:under )?which (?:privacy |data protection )?(?:regulation|law)(?: applies(?: to you)?)?"
)
LAWS_GDPR = ("uk", "eu")
GDPR = re.compile(r"(?:uk |eu )?(?:gdpr|general data protection regulation)(?: non us requests?)?")
# Answers to "which US state?" that are true of somebody who lives in none of them.
NO_STATE = re.compile(
    r"(?:i (?:am|live) )?(?:outside|not in)(?: of)? (?:the )?(?:us|usa|u s|u s a|united states)"
    r"(?: of america)?|non us(?:a)?(?: resident)?|international|not applicable|n a|"
    r"nationwide|all states"
)
# A list's first line when nothing is chosen yet, whatever value sits behind it.
NOT_CHOSEN = re.compile(r"(?:please )?(?:select|choose|pick)\b.*|none selected|")
# Words that make a box somebody else's, or about another time, whatever its label says: the
# label can be "Full name" and only the box's own name say that it is an agent's.
NOT_THEIRS = re.compile(
    r"\b(?:agent|representative|on behalf|guardian|parent|relative|spouse|partner|friend|"
    r"manager|employer|referee|witness|someone else|third party|previous|former|old|maiden|"
    r"alternat(?:e|ive))s?\b"
)
UK_POSTCODE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}$", re.I)
UK_NAMES = {
    "uk", "united kingdom", "great britain", "gb", "england", "scotland", "wales",
    "northern ireland",
}  # fmt: skip
STREET = re.compile(
    r"\d|\b(?:road|rd|street|st|avenue|ave|lane|close|drive|court|crescent|way|place|terrace|"
    r"gardens|grove|house|flat|apartment|floor|square|hill|row|mews)$|"
    r"^(?:flat|apartment|apt|unit|suite|room)\b",
    re.I,
)
# Counties, which people write after the town. Left out: names that are a town's as well, such
# as Durham, so an address with one of those may be the person's to fill in.
COUNTIES = {
    # England
    "avon", "bedfordshire", "beds", "berkshire", "berks", "buckinghamshire", "bucks",
    "cambridgeshire", "cambs", "cheshire", "cleveland", "cornwall", "county durham", "co durham",
    "cumberland", "cumbria", "derbyshire", "derbys", "devon", "dorset", "east riding of yorkshire",
    "east sussex", "east yorkshire", "essex", "gloucestershire", "glos", "greater london",
    "greater manchester", "hampshire", "hants", "herefordshire", "hertfordshire", "herts",
    "humberside", "huntingdonshire", "isle of wight", "kent", "lancashire", "lancs",
    "leicestershire", "leics", "lincolnshire", "lincs", "merseyside", "middlesex", "middx",
    "norfolk", "north humberside", "north yorkshire", "northamptonshire", "northants",
    "northumberland", "nottinghamshire", "notts", "oxfordshire", "oxon", "rutland", "salop",
    "shropshire", "somerset", "south humberside", "south yorkshire", "staffordshire", "staffs",
    "suffolk", "surrey", "sussex", "tyne and wear", "warwickshire", "west midlands",
    "west sussex", "west yorkshire", "westmorland", "wiltshire", "wilts", "worcestershire",
    "worcs", "yorkshire",
    # Wales
    "anglesey", "blaenau gwent", "caernarfonshire", "carmarthenshire", "ceredigion", "clwyd",
    "denbighshire", "dyfed", "flintshire", "glamorgan", "gwent", "gwynedd", "isle of anglesey",
    "mid glamorgan", "monmouthshire", "pembrokeshire", "powys", "south glamorgan",
    "west glamorgan",
    # Scotland
    "aberdeenshire", "angus", "argyll", "argyll and bute", "ayrshire", "banffshire",
    "berwickshire", "caithness", "clackmannanshire", "dumfriesshire", "dunbartonshire",
    "east ayrshire", "east lothian", "fife", "inverness shire", "kincardineshire",
    "kirkcudbrightshire", "lanarkshire", "midlothian", "morayshire", "north ayrshire",
    "north lanarkshire", "peeblesshire", "perthshire", "renfrewshire", "ross shire",
    "roxburghshire", "selkirkshire", "south ayrshire", "south lanarkshire", "stirlingshire",
    "sutherland", "west lothian", "wigtownshire",
    # Northern Ireland
    "county antrim", "county armagh", "county down", "county fermanagh", "county londonderry",
    "county tyrone", "co antrim", "co armagh", "co down", "co fermanagh", "co londonderry",
    "co tyrone",
}  # fmt: skip
ADDRESS = ("address", "line1", "line2", "town", "county", "postcode")
MIXED_UP = "Stealth can't tell which part of your address goes in which box."


def normal(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", re.sub("([a-z])([A-Z])", r"\1 \2", text).lower()).strip()


def _said(f: Field) -> str:
    return normal(" ".join((f.label, f.name, f.autocomplete, f.hint)))


def _takes_text(f: Field) -> bool:
    return f.visible and f.type != "select"


EMAIL_NAME = re.compile(r"\be ?mail(?: address)?$")


def identify(f: Field) -> str:
    """Which of the person's details a box is for, or nothing if Stealth isn't sure."""
    matches: set[str] = set()
    by_label: set[str] = set()
    if NOT_THEIRS.search(_said(f)):
        return ""
    if f.type == "email" and EXAMPLE_EMAIL.fullmatch(f.label):
        # The words are only an example, so the box's own name has to say what it is for.
        named = [normal(raw) for raw in (f.name, f.autocomplete) if raw]
        ours = any(re.fullmatch(ALIASES["email"], n.removeprefix("your ")) for n in named)
        return "email" if ours or EMAIL_NAME.search(normal(f.name)) else ""
    for raw in (f.label, f.name, f.autocomplete):
        token = normal(raw).removesuffix(" required")
        # "Enter your email address": plain enough if the box is one for emails, by its kind or
        # by its own name.
        for_email = f.type == "email" or (
            f.type == "text"
            and token.endswith("email address")
            and EMAIL_NAME.search(normal(f.name))
        )
        if raw == f.label and for_email:
            token = re.sub(r"^(?:please )?(?:enter|type|input) ", "", token)
        token = token.removeprefix("your ")
        for key, pattern in ALIASES.items():
            if re.fullmatch(pattern, token):
                matches.add(key)
        if raw == f.label and token and not matches and f.type != "select":
            return ""
        if raw == f.label:
            by_label = set(matches)
    # Where the label and the box's own name differ, the label is right about these two: a box
    # for a county is often called "state", and one for a street just "address".
    if {"state", "county"} <= matches and by_label == {"county"}:
        matches.remove("state")
    if {"address", "line1"} <= matches:
        matches.remove("line1" if by_label == {"address"} else "address")
    if f.type in ("email", "tel"):
        matches.add("email" if f.type == "email" else "phone")
    if len(matches) != 1 or f.type not in ("text", "textarea", "select", "email", "tel"):
        return ""
    return matches.pop()


def own_email(person: Person, account: MailAccount | None) -> str:
    """The address to give: the mailbox Stealth reads if it's one of the person's, so that
    the company's answer can be found."""
    if account:
        for email in person.emails:
            if email.lower() == account.address.lower():
                return email
    return person.emails[0]


@dataclass(frozen=True)
class Address:
    lines: tuple[str, ...]  # all of it but the postcode, if there is one Stealth can tell
    street: tuple[str, ...] = ()  # the lines before the town; empty if Stealth isn't sure
    town: str = ""
    county: str = ""
    postcode: str = ""

    @property
    def whole(self) -> str:
        return ", ".join([*self.lines, self.postcode] if self.postcode else self.lines)


def address_parts(address: str, uk: bool) -> Address:
    """What each line of an address is. Only the postcode is ever told by its look; the town is
    named only when the lines round it leave no doubt, and then every line has its place."""
    lines = [x for x in re.split(r"\s*[,\n]\s*", address.strip()) if x]
    while uk and len(lines) > 1 and normal(lines[-1]) in UK_NAMES:
        lines.pop()
    found = UK_POSTCODE.search(lines[-1]) if uk and lines else None
    if not found:
        return Address(tuple(lines))
    rest, postcode = lines[:-1], found[0]
    if before := lines[-1][: found.start()].strip():  # "Bristol BS1 4DJ"
        rest.append(before)
    unsure = Address(tuple(rest), postcode=postcode)
    county = rest.pop() if len(rest) > 2 and normal(rest[-1]) in COUNTIES else ""
    if len(rest) < 2:
        return unsure
    *street, town = rest
    if STREET.search(town) or normal(town) in COUNTIES:
        return unsure
    # "..., Clifton, Bristol" and "..., Reading, Royal Berks" look the same: a place, and then
    # either its town or a county Stealth doesn't know.
    after_street = len(street) == 1 or STREET.search(street[-1])
    if not (after_street or county or normal(town) == "london"):
        return unsure
    return Address(unsure.lines, tuple(street), town, county, postcode)


def place(address: Address, boxes: Iterable[str]) -> dict[str, str] | None:
    """What goes in each of a form's address boxes, or None if some part would be lost, or be
    in the wrong box. One box for the whole address gets all of it. Lines get the street, and
    after it whatever has no box of its own, as long as that keeps the address in order."""
    asked = set(boxes) & set(ADDRESS)
    parts = {"town": address.town, "county": address.county, "postcode": address.postcode}
    placed = {key: value for key, value in parts.items() if key in asked and value}
    first = "line1" if "line1" in asked else "address" if "line2" in asked else ""
    if "address" in asked and first != "address":
        placed["address"] = address.whole
    if first not in asked:
        return placed  # no lines to fill in ("line2" by itself says too little)
    if asked & {"town", "county"}:
        if not address.street:
            return None
        lines = list(address.street)
        left = [key for key, value in parts.items() if value]
    else:  # which line is the town makes no difference
        if "postcode" in asked and not address.postcode:
            return None
        lines = list(address.lines)
        left = ["postcode"] if address.postcode else []
    while left and left[0] not in asked:
        lines.append(parts[left.pop(0)])
    if any(key not in asked for key in left):
        return None
    if "line2" in asked:
        placed[first] = lines[0]
        if len(lines) > 1:
            placed["line2"] = ", ".join(lines[1:])
    else:
        placed[first] = ", ".join(lines)
    return placed


def data(
    person: Person, details: Details, j: Jurisdiction, account: MailAccount | None = None
) -> dict[str, str]:
    """What may be typed, by box, all but the address, which depends on the form's boxes."""
    result = {"message": f"Please erase my personal data under {LAWS[j.template_dir]}."}
    if "name" in details:
        result["name"] = person.display_name
        names = person.display_name.split()
        if len(names) == 2:
            result.update(first=names[0], last=names[1])
    if "email" in details and person.emails:
        result["email"] = own_email(person, account)
    if "phone" in details and person.phones:
        result["phone"] = international(person.phones[0], person.country)
    if "address" in details:
        result["country"] = "United Kingdom" if person.country == "GB" else person.country
    return result


def plain_kind(options: Iterable[str]) -> str:
    """The one choice that plainly asks for removal, where the others plainly don't, or ""."""
    wanted = []
    for option in options:
        words = normal(option)
        if not REMOVAL.search(words) or EMAILS_ONLY.fullmatch(words):
            continue
        if not WANTS.search(words) or NOT_PLAIN.search(
            re.sub(r"\bdo not (?=sell|share)", "", words)
        ):
            return ""  # it may or may not be what the person wants
        wanted.append(option)
    return wanted[0] if len(wanted) == 1 else ""


def for_myself(options: Iterable[str]) -> str:
    """The choice that says the request is the person's own, where every other is somebody
    else's, or ""."""
    options = list(options)
    own = [o for o in options if MYSELF.fullmatch(normal(o))]
    others = [o for o in options if o not in own]
    return own[0] if len(own) == 1 and others and all(map(_somebody, others)) else ""


def _somebody(option: str) -> bool:
    return bool(SOMEBODY.search(normal(option)))


def _needs(f: Field) -> bool:
    """Whether the form looks as if it won't do without this box."""
    return f.required or "*" in f.label or bool(re.search(r"\brequired\b", f.label, re.I))


def plan(
    seen: Seen,
    person: Person,
    account: MailAccount | None,
    details: Details,
    jurisdiction: Jurisdiction,
    domains: Iterable[str],
    *,
    demo_origin: str | None = None,
    listed: Collection[str] = (),
) -> Plan:
    p = Plan({}, None, [], seen.robot_check, [])
    domains = set(domains)
    if seen.huge:
        p.blockers.append(TOO_BIG)
        return p
    if seen.other_forms:
        p.blockers.append("There is more than one form on the page, so Stealth can't tell which.")
        return p
    if not seen.action and not seen.method:
        p.blockers.append("Stealth can't find a form on the page.")
        return p
    if not all(
        allowed(u, domains, demo_origin) or listed_as(u, listed) for u in (seen.url, seen.action)
    ):
        p.blockers.append("The page or its send address is outside the company's approved site.")
        return p
    if not seen.purpose:
        # A contact, sign-up or newsletter form on the right site is still the wrong form.
        p.blockers.append("Stealth cannot tell that this is the company's removal form.")
    p.blockers += unwanted(seen)
    if seen.method.lower() != "post":
        p.blockers.append("The form does not send details privately by POST.")
    around = " ".join(plain("\n".join([seen.words, *(t for t, _ in seen.near)])).split())
    said = [normal(words) for words in seen.buttons.values()]
    others = [normal(words) for words in seen.others]
    if any(words in SENDS or STEPS.fullmatch(words) for words in others):
        said.append("")  # another button, which a script may send the form with
    if (len(said) == 1 and STEPS.fullmatch(said[0])) or MORE_STEPS.search(around):
        p.blockers.append(FIRST_STEP)
    elif len(said) != 1 or said[0] not in SENDS:
        p.blockers.append("Stealth cannot identify a single send button.")
    else:
        p.send = next(iter(seen.buttons))
    if account and not account.is_own_mailbox:
        p.blockers.append("Please make this request on the person's behalf yourself.")
    available = data(person, details, jurisdiction, account)
    asked = [identify(f) for f in seen.fields if f.visible and not CONFIRM.search(_said(f))]
    if any(key and asked.count(key) > 1 for key in asked):
        # Two of the same box: one may be somebody else's, such as an agent's.
        p.blockers.append("The form asks for the same thing twice, so please check whose is whose.")
    if "address" in details and person.addresses:
        address = address_parts(person.addresses[0], person.country == "GB")
        placed = place(address, [identify(f) for f in seen.fields if _takes_text(f)])
        if placed is None:
            p.blockers.append(MIXED_UP)
        available.update(placed or {})
    radios = [f for f in seen.fields if f.visible and f.type == "radio"]
    groups: dict[str, list[str]] = {}
    for f in radios:
        groups.setdefault(f.name, []).append(f.label)
    picked = {name: ("request", plain_kind(labels)) for name, labels in groups.items() if name}
    picked |= {
        name: ("whose", for_myself(labels))
        for name, labels in groups.items()
        if name and for_myself(labels)
    }
    boxes = [f for f in seen.fields if f.visible and f.type == "checkbox"]
    names = [f.name for f in boxes]
    # Which request this is can be tick boxes as well: the ones that say so, and their group.
    ticks = [
        f for f in boxes if KIND.search(normal(f.label)) or (f.name and names.count(f.name) > 1)
    ]
    ticked = plain_kind(f.label for f in ticks) if len(ticks) > 1 else ""
    needs_all = bool(ALL_NEEDED.search(around))
    shown_boxes = [f for f in seen.fields if f.visible]
    choices = [
        f
        for f in radios
        if re.fullmatch(DELETE, normal(f.label))
        and normal(f.name) in ("request", "request type", "requesttype", "type of request")
    ]
    for f in seen.fields:
        if TRAP.fullmatch(normal(f.label or f.hint)) and not f.value and not f.checked:
            continue  # for robots to fall into: left empty, whatever it says about being needed
        if not f.visible:
            if f.checked:
                p.blockers.append("A hidden choice is already ticked.")
            elif f.value and f.type not in ("checkbox", "radio"):
                p.blockers.append("A hidden box is already filled in.")
            if f.required:
                p.blockers.append("A required box is hidden.")
            continue
        label = normal(f.label)
        text = _said(f)
        key = identify(f)
        if not key and shown_boxes == [f] and f.type == "email" and not NOT_THEIRS.search(text):
            # The only box there is: the heading over it may say what goes in it.
            asked_for = any(ASKS_EMAIL.fullmatch(normal(h)) for h in seen.heading.split("\n"))
            key = "email" if asked_for else ""
        value: str | bool = available.get(key, "")
        shown = str(value)
        if f.type == "password" or re.search(r"password|create (?:an )?account|sign up", text):
            p.blockers.append("The form wants you to create an account or enter a password.")
            continue
        if f.type != "file" and DEVICE_ID.search(text):
            p.blockers.append("The form asks for a device or advertising ID Stealth doesn't hold.")
            continue
        if f.type == "file" or re.search(
            r"\b(id|passport|photo|identification|upload|identity document)\b",
            NOT_AN_ID.sub("", text),
        ):
            p.blockers.append("The form asks for a file or proof of identity.")
            continue
        if re.search(
            r"signature|sign here|payment|credit card|debit card|\b(pay|card|cc|billing)\b", text
        ):
            p.blockers.append("The form asks for a signature or payment.")
            continue
        chosen = next((t for v, t in f.options if v == f.value), "")
        if re.search(MARKET, PUT_RIGHT.sub("", text)) or MARKETING.search(
            normal(f"{f.value} {chosen}")
        ):
            p.blockers.append("A box about marketing needs your attention.")
            continue
        if f.type == "checkbox":
            key = "declaration"
            value, shown = bool(re.fullmatch(CONSENT, label)), f.label
            if not value and f.checked:
                p.blockers.append("An unfamiliar declaration is already ticked.")
            elif ticked and f in ticks:
                key, value = "request", f.label == ticked
                if not value and not f.required:
                    continue
            elif not value and KIND.search(label):
                # Which request this is, as tick boxes: never left blank, and never guessed.
                p.blockers.append("Stealth can't tell which of the form's choices to pick.")
                continue
        elif f.type == "radio":
            key, pick = picked.get(f.name, ("request", ""))
            if len(choices) == 1 and choices[0].name == f.name:
                pick = choices[0].label
            value, shown = bool(pick) and f.label == pick, f.label
            if not pick or groups[f.name].count(pick) != 1:
                p.blockers.append("Stealth can't tell which of the form's choices to pick.")
                continue
            if not value:
                continue
        elif f.type == "select":
            options = [
                (v, t)
                for v, t in f.options
                if (key == "request" and re.fullmatch(DELETE, normal(t)))
                or (
                    key == "country"
                    and value
                    and normal(t) in {normal(str(value)), normal(person.country)}
                )
            ]
            offered = [(v, t) for v, t in f.options if not NOT_CHOSEN.fullmatch(normal(t))]
            if key == "request" and not options:
                pick = plain_kind(t for _, t in offered)
                options = [(v, t) for v, t in offered if pick and t == pick]
            elif key == "state" and person.country != "US":
                options = [(v, t) for v, t in offered if NO_STATE.fullmatch(normal(t))]
            elif not key and LAW_ASKED.fullmatch(label) and jurisdiction.template_dir in LAWS_GDPR:
                key = "law"
                options = [(v, t) for v, t in offered if GDPR.fullmatch(normal(t))]
            elif not key and (pick := for_myself(t for _, t in offered)):
                key, options = "whose", [(v, t) for v, t in offered if t == pick]
            value, shown = options[0] if len(options) == 1 else ("", "")
        if not value or (isinstance(value, str) and 0 <= f.max_length < len(value)):
            if (
                _needs(f)
                or needs_all
                or key in ("name", "first", "last", "email", "request")
                or (key in ADDRESS and value)  # too long for it: part of an address isn't one
            ):
                p.blockers.append(
                    f"Stealth can't safely fill in the box for {BOXES[key]}."
                    if key
                    else "The form needs something Stealth doesn't know how to answer."
                )
            elif f.value and not (f.type == "select" and NOT_CHOSEN.fullmatch(normal(chosen))):
                p.blockers.append("The form has something already chosen or filled in.")
            continue
        p.values[f.key] = value
        if key not in p.filled:
            p.filled.append(key)
        p.typed.append((key, shown))
    if not p.values and not p.blockers:
        p.blockers.append("Stealth could not identify any boxes to fill.")
    if p.blockers:
        return Plan({}, None, list(dict.fromkeys(p.blockers)), p.robot_check, [])
    show_extras(p, seen)
    return p
