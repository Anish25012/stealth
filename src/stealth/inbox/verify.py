"""Following a company's "click to confirm your request" link, on Autopilot, only when it's safe.

A link is opened only if all of these hold:

- the sender is vouched for (`sender.vouched_for`): the person's own mail provider says, in the
  Authentication-Results header it stamps itself, that DKIM or DMARC passed for the company's own
  domain, the From address is on that domain too, and no check failed. Quoting our reference or
  answering our letter proves nothing about who wrote it;
- it was addressed to the person. A genuine, signed email to somebody else can be sent on;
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
import unicodedata
import urllib.error
import urllib.request
from base64 import b64decode
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass, field, replace
from email.message import Message
from functools import partial
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from ipaddress import IPv6Address, ip_address
from itertools import pairwise
from threading import BoundedSemaphore, Thread
from typing import TypeVar
from urllib.parse import unquote, urlencode, urljoin, urlsplit

from stealth.core import tls
from stealth.inbox.classifier import PUBLIC_MAIL
from stealth.inbox.sender import checks_failed, on, sent_to, under, vouched_for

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
# "/unsubscribe/confirm-removal" is about a removal; any other unsubscribe link isn't.
_UNSUBSCRIBE = r"unsubscribe(?![^?#]*(?:remov|privacy|delet|eras|gdpr))"
NOT_CONFIRM_URL = re.compile(rf"{_UNSUBSCRIBE}|privacy-policy|privacy_policy|/terms|/help", re.I)
# Held back in this version, for everyone, until this file's second safety review has passed
# them: a link that starts on another site's tracking address (HubSpot and the like), and
# pressing a confirmation button on the page. Nothing in the app can switch either on. With
# both off, the only site ever visited is the company's own, as in 0.4.1. A link stopped at the
# held-back step is recorded as `held`, apart from those refused for a reason of their own.
# Either way the reply goes to the person to read.
RELAYS_ALLOWED = False
PRESS_ALLOWED = False
# Held back in the same way: a link in an email that doesn't answer our letter, and is tied to the
# person only by a web form sent to that company lately. Anyone can fill in the same form, or type
# the person's address into another one, and the company then sends a genuine email about that.
FORM_TIE_ALLOWED = False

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
ROBOT_CHECK = re.compile(
    r"captcha|turnstile|challenge-platform|challenges\.cloudflare\.com|just a moment|cf-chl|"
    r"arkoselabs|geetest|datadome|perimeterx|press and hold|awswaf|aws-waf-token|"
    r"_abck|verify you are human|are you a robot|not a robot|unusual traffic|security check",
    re.I,
)


def _set(words: str) -> frozenset[str]:
    return frozenset(words.split())


_NEGATIVE = re.compile(
    r"\b(?:not|unable|cannot|couldn't|could not|failed|expired|invalid|error|no longer valid|"
    r"yet to|pending|in order to|to confirm|please confirm|click|must|need to|never|"
    r"declined|rejected|refused|\w+n't)\b",
    re.I,
)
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
_NOW = r"(?:(?:has|have) (?:now |already )?been|was) (?:now )?(?:successfully )?"
_DONE_TO_IT = r"(?:confirmed|verified|validated|received|submitted|processed|completed)"
_SAYS_SO = [
    re.compile(pattern)
    for pattern in (
        # A request "for a quote" is another matter: see `_says_so`.
        rf"\b{_REQUEST}(?P<what> (?:to|for|of|about) .{{1,80}}?)? (?:{_NOW}{_DONE_TO_IT}|"
        r"is (?:now )?(?:confirmed|verified|complete))\b",
        r"\b(?:we (?:have|had) (?:now |already )?(?:confirmed|verified|received|processed)|"
        r"we've (?:now |already )?(?:confirmed|verified|received|processed)|"
        r"successfully (?:confirmed|verified|submitted)|"
        rf"(?:thank you|thanks) for (?:confirming|verifying)) {_REQUEST}\b"
        r"(?P<what> (?:to|for|of|about) .{1,80})?",
        r"\byou have (?:been )?(?:successfully )?opted out\b|"
        r"\byou have been (?:successfully )?removed\b",
        r"\byour (?:data|information|details|record|listing) (?:has|have) been "
        r"(?:deleted|removed|erased)\b",
        # A heading: nothing but this.
        r"^(?:(?:removal|erasure|deletion|opt[- ]?out|suppression|data (?:removal|deletion)) )"
        r"request (?:successfully )?(?:confirmed|verified|received|submitted|complete)$",
    )
]
_EMAIL_SO = re.compile(
    rf"\b{_EMAIL} (?:{_NOW}(?:confirmed|verified|validated)|is (?:now )?(?:confirmed|verified))\b|"
    r"\b(?:we (?:have|had) (?:confirmed|verified)|we've (?:confirmed|verified)|"
    r"successfully (?:confirmed|verified)|"
    rf"(?:thank you|thanks) for (?:confirming|verifying)) {_EMAIL}\b|"
    r"^e-?mail(?: address)? (?:successfully )?(?:confirmed|verified)$"
)

# Anything of this kind, anywhere on the page (a part a script would show later included), and
# nothing on it is finished. When in doubt, it isn't: the person looks.
_WANTS_MORE = re.compile(
    r"\bupload\w*|\bpassports?\b|\bdriving licen[cs]e\b|\bproof of\b|\bphotos?\b|\bidentity\b|"
    r"(?<!request )(?<!reference )(?<!case )(?<!ticket )\bids?\b(?! ?(?:number|no\b|is\b|[:#0-9]))|"
    r"\b(?:next|more|further|final|last) steps?\b|"
    r"(?<!reference )(?<!post )\bcode\b|\bcheck your (?:e-?mails?|inbox|junk|spam|phone)\b|"
    r"\bsent (?:you )?(?:an? |another )(?:e-?mail|code|link|text)\b|"
    r"\b(?:click|follow|open|use|tap|press)(?: on)? (?:the|this|that|its|your)(?: \w+){0,2} "
    r"(?:links?|buttons?)\b|\bwaiting (?:for|on) you\b|\bone more thing\b|"
    r"\b(?:select|choose|pick|tick|tell us) (?:which|what|the|your|one|those|any|all)\b|"
    r"\bwhat would you like\b|\bwe have a question\b|\b(?:log|sign) in (?:here|below|now)\b"
)
_REFUSES = re.compile(
    r"\b(?:declined|rejected|refused|unable|cannot|fail(?:ed|ure)?|errors?|expired|(?<!/)invalid|"
    r"den(?:ied|ies|ial)|(?:un|not )successful(?:ly)?|ineligible|not eligible|"
    r"retain(?:s|ed|ing)?|retention|duplicates?|closed|on hold|(?<!be )cancell?ed|withdrawn|"
    r"disapproved|not (?:approved|accepted|granted|possible|able)|"
    r"(?:we|will|must|may|shall|still) (?:\w+ ){0,2}(?:keep|hold|store)(?:ing)? "
    r"(?!your (?:data|information|details) (?:safe|secure))(?:your|the|this|some|any|all|it|them)|"
    r"no longer valid|went wrong|try again|pending|not yet|yet to)\b|"
    r"\b(?:not|never|\w+n't)(?: \w+){0,3} (?:confirm|verif|validat|process|complet|receiv|submit|"
    r"remov|delet|eras|accept|find|found)\w*|"
    r"\bawait\w*|\bunverified\b|\bunconfirmed\b|\b(?:visible|listed|published|public) again\b|"
    r"\bre-?list\w*|\bre-?publish\w*|\brestored\b|\breinstated\b|\bunsuppress\w*|"
    # Being added to one is what was asked for. Being taken off it isn't.
    r"(?<!added to our )(?<!added to the )(?<!added to a )(?<!on our )(?<!on the )(?<!on a )"
    r"\bsuppression list\b|"
    # The link has run out, or there was a mistake, in French, German, Spanish and Italian.
    r"\bexpir(?:\u00e9e?|ad[oa]|at[oa])\b|\babgelaufen\b|\bung\u00fcltig\w*|\bcaducad[oa]\b|"
    r"\binvalide\b|\berreur\b|\bfehler\w*|\bscadut[oa]\b|"
    # And "refused", in those, Dutch, Portuguese and Polish.
    r"\babgelehnt\w*|\babgewiesen\w*|\bverweigert\w*|\b(?:refus|rejet)\u00e9e?s?\b|"
    r"\brechazad[oa]s?\b|\bdenegad[oa]s?\b|\b(?:rifiutat|respint)[oaie]\b|\bafgewezen\b|"
    r"\bgeweigerd\b|\b(?:recusad|negad|rejeitad)[oa]s?\b|\bodrzucon\w*"
)
# "We have received your request" is said as well by a page that is waiting for something. Alone,
# it is enough only where nothing else speaks of how far the request has got.
_ONLY_ARRIVED = re.compile(r"\b(?:received|submitted)\b")
_SETTLED = re.compile(r"\b(?:confirmed|verified|validated|completed?|processed|deleted|removed)\b")
_MORE_TO_COME = re.compile(
    r"\bstatus\b|\bstages?\b|\breply(?:ing)?\b|\brespond\b|\bdate of birth\b|\bdocuments?\b|"
    r"\b(?:second|another|further|new|final) (?:e-?mail|message)\b|\b(?:links?|codes?)\b|"
    r"\bto (?:confirm|verify|validate|finish|start)\b|\bcall you\b|\brepeat\b|\bno match\b|"
    r"\bstarts? in\b|\b(?:sign|log) in\b"
)
_STILL_ASKS = re.compile(
    r"\b(?:please|must|need to|have to|required to)(?: \w+){0,2} (?:confirm|verify|click|press|"
    r"check your (?:e-?mail|inbox)|enter|upload|sign in|log in|complete|submit)\b|"
    r"\b(?:click|finish|provide|send us)\b|\benter (?:the|your|a|an)\b|"
    r"\b(?:to|please|must|now) complete\b|\bcomplete (?:the|this|your|our|a|an)\b|"
    r"\b(?:we|you)(?: \w+){0,2} need\b|\b(?:log|sign) in to\b"
)
# None of the above, though it sounds like it.
_HARMLESS = re.compile(
    r"(?:,? ?\b(?:and|so) )?\byou (?:do not|don't) (?:need|have) to (?:do anything|take any"
    r"(?: further)? action)(?: else| more| further)?\b|"
    r"\b(?:no (?:further|other|more) action|nothing (?:else|more|further)) (?:is )?"
    r"(?:needed|required|you need to do|for you to do|to do)\b|"
    r"\b(?:please )?click here to (?:return|go(?: back)?) to (?:our|the) "
    r"(?:home ?page|web ?site|site)\b|"
    r"\bplease allow (?:up to )?\w+ (?:working |business |calendar )?(?:hours|days|weeks)"
    r"(?: for us to (?:complete|process|deal with|action) (?:your|this) request)?\b|"
    r"\bwe (?:protect|respect) your identity\b"
)
_NEXT_STEPS = re.compile(r"(?:what are the )?next steps?:?")
_MENU = re.compile(r"(?:sign|log) in(?: to your account)?")  # a link by itself

# Words that make an email, a link or a page about something other than the request.
_CANCELS = (
    r"\bcancel\w*|\bwithdr[ae]w\w*|\bchang\w+ (?:your |my )?mind\b|\bhalt\w*|\bpaus(?:e|ing)\b|"
    r"\bkeep(?:ing)?\b(?! this (?:e-?mail|message|page|reference)\b)"
    r"(?! (?:your|this) (?:data|information|details) (?:safe|secure)\b)|"
    r"\bleav(?:e|ing) (?:your|my|the) (?:data|details|information|listing|records?)\b|"
    r"\bstop(?! (?:(?:our|all|any|these|further|receiving|sending|you) )*(?:marketing|e-?mails?|"
    r"mailings?|contact\w*|selling|sharing|using|processing (?:of )?(?:your|my) (?:personal )?"
    r"(?:data|information|details))\b)\b|"
    r"\b(?:exclud|reject)\w*(?: \w+){0,3} (?:requests?|removal|erasure|deletion|opt[- ]?out)\b|"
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
_AGREES = (
    r"\bagree(?:ing)? to receive\b|\be-?mail updates\b|\bthird[- ]part(?:y|ies)\b|"
    r"\bshar(?:e|ing) (?:your|my) (?:personal )?(?:data|details|information)\b|"
    r"\bmembership\b|(?<!in )\bterms\b"
)
_WELCOMES = (
    r"(?<!always )(?<!you are )(?<!you're )(?<!most )\bwelcome\b|\bstart receiving\b|\bjoin our\b"
)
_ASKS_TO_SEE = (
    r"\b(?:subject )?access requests?\b|\bright of access\b|\bportab(?:le|ility)\b|"
    r"\b(?:cop(?:y|ies)|export|download)(?: \w+){0,2} (?:your|the|my|all|any)(?: \w+){0,2} "
    r"(?:data|information|details|records?|files?)\b"
)
_CORRECTS = (
    r"\b(?:correct|rectif|updat|amend|edit)\w*(?! you\b)(?: \w+){0,3} "
    r"(?:data|information|details|records?|address|e-?mail|profile|listing)\b|\brectification\b"
)
_CLAIMS = r"\bclaim\w*(?: \w+){0,3} (?:profile|listing|page|record|business)\b"
_CHOOSES = r"\bpreferences?\b|\balerts?\b"
Topics = tuple[tuple[re.Pattern[str], str], ...]
_WRONG_EMAIL: Topics = (
    (re.compile(_CANCELS), "cancelling the request or keeping your data"),
    (re.compile(_ACCOUNTS), "an account"),
    (re.compile(f"{_SIGNS_UP}|{_WELCOMES}"), "signing up for something"),
    (re.compile(_AGREES), "agreeing to something else"),
    (re.compile(_ASKS_TO_SEE), "seeing or moving your data"),
    (re.compile(_CORRECTS), "changing your details"),
    (re.compile(_CLAIMS), "claiming a profile"),
    (re.compile(_CHOOSES), "preferences or alerts"),
)
# Whole sentences that name one of those things only to say it isn't so, or what happens if the
# request is NOT confirmed. The whole sentence, so nothing else can be said in it.
_HARMLESS_IN_EMAIL = re.compile(
    r"(?:please note:? )?we(?: will|'ll) never ask (?:you )?for your password(?: by e-?mail)?|"
    r"(?:please do not reply(?: to this e-?mail)?:? ?)?this (?:e-?mail )?"
    r"(?:mailbox|inbox|address|account) is not monitored|"
    r"(?:no account is|you (?:do not|don't) need an account) ?(?:needed|required)?"
    r"(?: to (?:make|confirm|submit) (?:this|your) request)?|"
    r"this is (?:a service e-?mail, )?not a (?:newsletter|marketing e-?mail)|"
    r"if you (?:do not|don't) confirm(?: (?:it|this|your request))?(?: (?:with)?in \w+ "
    r"(?:hours|days))?,? (?:then )?(?:your|this) request will (?:be cancelled|expire)|"
    r"(?:unsubscribe )?(?:[|,-] |or )?(?:manage|update|change) (?:your )?(?:e-?mail )?preferences"
)
# The sentence that asks for the click, and what it must be about.
_ASKS_FOR_IT = re.compile(
    r"\b(?:click\w*|follow\w*|press\w*|tap\w*|visit\w*|open\w*|us(?:e|ing)|go to|select\w*)\b"
    r".*\b(?:links?|buttons?|below|here|address|url|page)\b"
)
_CONFIRMS = re.compile(r"\b(?:confirm|verif|validat|complet|finali[sz]|approv|authori[sz])\w*")
_THE_REQUEST = re.compile(
    r"\b(?:removals?|remov(?:e|ed|ing)|erasures?|eras(?:e|ed|ing)|deletions?|delet(?:e|ed|ing)|"
    r"opt(?:ed|ing)?[- ]?outs?|suppress(?:ion|ed)?|right to be forgotten)\b|"
    r"\b(?:your|this) (?:\w+ ){0,3}requests?\b"
)
_ANY_ADDRESS = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}")
_WRONG_PAGE: Topics = (
    *_WRONG_EMAIL[:2],
    (re.compile(_MARKETS), "marketing"),
    (re.compile(_CHARGES), "a payment"),
)
_WRONG_DONE = re.compile(
    r"\bopted out of (?:(?:our|all|any|the|your|receiving) ){0,3}(?:mailing|e-?mail|marketing|news|"
    r"analytics|cookies|tracking|advertis|personali)\w*|"
    rf"{_CANCELS}|{_ACCOUNTS}|{_SIGNS_UP}|{_CHARGES}|\bunsubscri\w*|\borders?\b|\bbookings?\b|"
    rf"\bpurchases?\b|\bmembership\b|\bappointments?\b|{_ASKS_TO_SEE}"
)
# The same, for an address, a field's name or its value, where words run together
# ("emailOptIn", "/deletion/cancel"). The short ones count only as a word of their own, and
# the next few at the start of one ("undoremoval").
# These name another subject, though "/account/privacy/confirm" can still be about the request...
_OTHER_NAMES = _set(
    "account activat password register registration signup subscri newsletter marketing offers "
    "partner promotion advertis payment consent purchase checkout membership"
)
_OTHER_ALONE = _set("pay paid card charge price fee join promo buy order orders")
# ...and these would take it back, whatever else the address says.
_WRONG_IN_NAMES = _OTHER_NAMES | _set(
    "cancel withdraw keepmy keepdata optin optback "
    "abort rescind donotremove donotdelete donoterase unsuppress "
    "republish relist unhide emailchange changeemail magiclink download "
    # The same in French, German and Spanish: cancel, keep, subscribe, sign up.
    "annul abonn inscri conserver garder stornier abbrech widerruf behalten anmeld anular "
    "suscri conservar mantener"
)
_WRONG_ALONE = _OTHER_ALONE | _set(
    "keep stop undo reverse revoke restore reinstate retain decline reject deny "
    "abandon halt pause void discard"
)
_ABOUT_IT = re.compile(r"remov|privacy|opt[-_]?out|delet|eras|gdpr")
_LANGUAGES = _set("locale lang language hl lc country region")
# What a request may be called in an address when it isn't one to be removed, and a "no".
_WRONG_KINDS = _set(
    "access portability rectification correction copy export sar dsar change update"
)
_SAYS_NO = _set("0 off n")
_YES_OR_NO = re.compile(r"opt|remov|delet|eras|confirm|verif|valid|suppress|unsub", re.I)
_WRONG_STARTS = ("undo", "dont", "keep")


# Characters nobody sees, which break up a word for a program and not for a person.
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180e\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\ufe00-\ufe0f\ufeff]"
)
_LATIN, _LOOKS_LATIN = "a-z\u00c0-\u024f", "\u0370-\u03ff\u0400-\u052f\u0530-\u058f\u13a0-\u13ff"
_MIXED = re.compile(f"[{_LATIN}][{_LOOKS_LATIN}]|[{_LOOKS_LATIN}][{_LATIN}]")


def _plain(text: str) -> str:
    """The text as a person sees it: no invisible characters, and one form of each letter."""
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", text))


def _flat(text: str) -> str:
    return " ".join(_plain(text).lower().replace("\u2019", "'").split())


def _wrong_topic(text: str, topics: Topics) -> str | None:
    flat = _flat(text)
    return next((what for pattern, what in topics if pattern.search(flat)), None)


def _decoded(text: str) -> str | None:
    """Percent-decoded until there's nothing left to decode, or None if it goes on and on."""
    for _time in range(3):
        once = unquote(text)
        if once == text:
            return text
        text = once
    return text if unquote(text) == text else None


def _wrong_name(name: str, allowed: frozenset[str] = frozenset()) -> bool:
    decoded = _decoded(name)
    if decoded is None:
        return True
    name = _plain(decoded)
    words = {w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", name)}
    joined = re.sub(r"[^a-z]", "", name.lower())
    return (
        bool(words & (_WRONG_ALONE - allowed))
        or any(w in joined for w in _WRONG_IN_NAMES - allowed)
        or any(w.startswith(_WRONG_STARTS) for w in words)
        or bool(_MIXED.search(name.lower()))
    )


_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def _is_token(value: str) -> bool:
    """A long run of letters and digits with no meaning, where any three letters turn up."""
    return _UUID.fullmatch(value) is not None or any(
        len(part) >= 16 and re.search(r"[0-9]|[a-z][A-Z]", part)
        for part in re.split(r"[^A-Za-z0-9]+", value)
    )


def _wrong_in_token(value: str) -> bool:
    """A wrong word spelt out in a long value ("cancelRemovalRequest2"), and not one that chance
    letters make: in one case throughout, and long enough."""
    words = {w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", value)}
    return (
        any(len(w) > 3 for w in words & _WRONG_ALONE)
        or re.search(r"[Dd]o[-_]?[Nn]ot|DO[-_]?NOT", value) is not None
        or any(form in value for w in _WRONG_IN_NAMES for form in (w, w.capitalize(), w.upper()))
    )


def _wrong_inside(value: str) -> bool:
    """A long value that only wraps up a few plain ones, `{"action": "cancel"}` say."""
    for part in (_decoded(value) or "").split("."):
        if not re.fullmatch(r"eyJ[\w+/-]{1,4096}={0,2}", part):
            continue
        with suppress(ValueError):
            text = b64decode(part.rstrip("=") + "=" * (-len(part.rstrip("=")) % 4), b"-_").decode()
            does = re.findall(r'"(?:action|type|op|intent|event|purpose)"\s*:\s*"([^"]*)"', text)
            if any(_wrong_name(word) or word.lower() in _WRONG_KINDS for word in does):
                return True
    return False


def _wrong_address(url: str, domains: Iterable[str] = ()) -> bool:
    """Whether an address, by its own words, does something other than confirm a request: the
    names under the company's domain, the path, and the query's names and worded values."""
    if re.search(r"%(?![0-9A-Fa-f]{2})", url):  # "%u0063ancel": some servers read it, some don't
        return True
    parts = urlsplit(url)
    if re.search(r"suppress\w*\W+(?:delet|remov)", (_decoded(parts.path) or "").lower()):
        return True  # taken off the list of people to leave alone
    host = (parts.hostname or "").lower()
    ends = [d.lower() for d in domains if host == d.lower() or host.endswith("." + d.lower())]
    under_it = host.removesuffix(max(ends, key=len)) if ends else ""
    # "/marketing-opt-out/confirm" is about opting out, and "/marketing/confirm" isn't.
    about = _ABOUT_IT.search((_decoded(parts.path) or "").lower())
    allowed = _OTHER_NAMES | _OTHER_ALONE if about else frozenset()
    for piece in parts.path.split("/"):
        decoded = _decoded(piece)
        if decoded is not None and _is_token(decoded):
            if _wrong_in_token(decoded):
                return True
        elif _wrong_name(piece, allowed) or (decoded or "").strip().lower() == "no":
            return True
    pieces = under_it.split(".")
    for pair in re.split("[&;]", parts.query):
        name, _, value = pair.partition("=")
        pieces.append(name)
        plain = (_decoded(value) or "").strip().lower()
        if plain == "no" and name.lower() in _LANGUAGES:
            continue  # Norwegian
        if plain in {"no", "false"} or plain in _WRONG_KINDS or _wrong_inside(value):
            return True
        if plain in _SAYS_NO and _YES_OR_NO.search(name):
            return True
        if _decoded(value) is None or not _is_token(value):
            pieces.append(value)
        elif _wrong_in_token(_decoded(value) or ""):
            return True
    return any(_wrong_name(p) or (_decoded(p) or "").strip().lower() == "no" for p in pieces if p)


def _sentences(text: str, *, statements: bool = False) -> list[str]:
    """One per sentence, never running on from one block of the page into the next.
    `statements`: leave out the questions."""
    found = []
    for line in text.split("\n"):
        parts = re.split(r"(?<![.!?])([.!?]+)(?:\s|$)", line)
        for said, end in zip(parts[::2], [*parts[1::2], ""], strict=True):
            if not (statements and "?" in end):
                found.append(_flat(said))
    return [s for s in found if s]


def _says_so(sentence: str) -> bool:
    for pattern in _SAYS_SO:
        match = pattern.search(sentence)
        if match:
            what = match.groupdict().get("what")
            return not what or _ABOUT.search(what) is not None
    return False


def _wants_more(everything: str) -> bool:
    """Whether any part of a page refuses the request, or wants something else done about it."""
    for sentence, following in pairwise([*_sentences(everything), ""]):
        if len(sentence) > MAX_SENTENCE:
            return True  # nobody writes one, and looking for a meaning in it takes a while
        if _MENU.fullmatch(sentence) or (
            _NEXT_STEPS.fullmatch(sentence) and _HARMLESS.match(following[:MAX_SENTENCE])
        ):
            continue  # "Next steps: you don't need to do anything"
        if re.search(r"\bcookies?\b", sentence) and not _ABOUT.search(sentence):
            continue
        said = _HARMLESS.sub(" ", sentence)
        if _WANTS_MORE.search(said) or _MIXED.search(said):
            return True
        if not re.search(r"\bif\b", said) and (_REFUSES.search(said) or _STILL_ASKS.search(said)):
            return True
    return False


# Small words of English, and of the other languages a page may turn up in. Those that are a word
# in English too ("die", "on", "per") are in neither.
_ENGLISH = _set(
    "the your you we our us has been have of and for this it is not will are with request requests "
    "thank thanks was by from be privacy data all rights cookie cookies policy contact terms "
    "personal information confirmed removal home about help"
)
_NOT_ENGLISH = _set(
    "der das und ist wurde wurden ihre ihr ihrer ihren nicht wir sie f\u00fcr eine einen einer "
    "haben hat werden wird mit auf bitte von zu ein dass k\u00f6nnen leider anfrage antrag "
    "le la les est \u00e9t\u00e9 votre vos vous nous une dans sur avec pour pas demande avons "
    "el los las su sus ha sido una con por que solicitud hemos para del lo "
    "il \u00e8 stata stato della sua suo richiesta abbiamo non gli di "
    "het een uw niet wij van voor verzoek werd zijn hebben op "
    "foi seu n\u00e3o pedido uma os sua da dos "
    "si\u0119 zosta\u0142 zosta\u0142a nie tw\u00f3j twoje jest wniosek "
    "har ikke din er og vi av som til har inte och \u00e4r"
)


def _not_english(sentence: str) -> bool:
    """Whether a sentence is in another language, so Stealth can't tell what it says. A name, or
    the menu that offers the page in other languages, isn't a sentence in one."""
    letters = [c for c in sentence if c.isalpha()]
    others = [c for c in letters if c > "\u024f"]
    words = re.findall(r"[^\W\d_]+", sentence)
    if len(others) > len(letters) / 2:  # another alphabet, or one with no spaces between words
        return len(words) > 2 or len(others) > (5 if others[0] > "\u2e80" else 12)
    foreign = sum(w in _NOT_ENGLISH for w in words)
    return len(words) > 2 and foreign > sum(w in _ENGLISH for w in words)


_MASKED = "\ue000"  # where words were that a style rule hides


def _done(
    words: str,
    everything: str | None = None,
    plain: str | None = None,
    *,
    unfinished: bool = False,
) -> bool:
    """Whether a page says the request is confirmed, and asks for nothing more. `words` is its
    visible text, one line for each block, and `everything` its hidden text too. `plain`: its
    visible text with a mark where a style rule hides some: only that can confirm.
    `unfinished`: the page has a gap that a script would fill in."""
    plain = words if plain is None else plain
    if _wants_more(words if everything is None else everything):
        return False
    if any(_not_english(sentence) for sentence in _sentences(words)):
        return False  # it could say anything, and the English part be about something else
    flat = _flat(words)
    # An email address is only ever verified "for the request" on a page that is about one.
    email_counts = (
        _ABOUT.search(_flat(plain)) or re.search(r"\b(?:your|this) request\b", _flat(plain))
    ) and not _wrong_topic(flat, _WRONG_PAGE)
    arrived = False
    for sentence in _sentences(plain, statements=True):
        sentence = _HARMLESS.sub(" ", sentence).strip()
        if len(sentence) > MAX_SENTENCE:
            return False
        if (
            _MASKED in sentence
            or _CONDITIONAL.search(sentence)
            or _NEGATIVE.search(sentence)
            or _WRONG_DONE.search(sentence)
        ):
            continue
        if _says_so(sentence) and (not _ONLY_ARRIVED.search(sentence) or _SETTLED.search(sentence)):
            return True
        # The address alone being verified may be only the first of several steps, too.
        arrived |= _says_so(sentence) or bool(email_counts and _EMAIL_SO.search(sentence))
    return arrived and not unfinished and not _MORE_TO_COME.search(flat)


def wrong_email(
    words: str,
    below: str = "",
    letters: str = "",
    own: Iterable[str] = (),
    domains: Iterable[str] = (),
) -> str | None:
    """Why an email isn't one to follow a link from, going by its own words, or None.

    `below`: what comes after the line where quoted text starts. Anyone can draw one of those, so
    it's read too, apart from what is our own `letters` quoted back. `own`: the person's email
    addresses. One that names somebody else's, not the company's either, is about them."""
    if _MIXED.search(_plain(f"{words}\n{below}").lower()):
        return "the email mixes letters from different alphabets, so Stealth didn't open its link"
    # An email's lines break anywhere, so its sentences run on until a blank one.
    whole = "\n".join(" ".join(part.split()) for part in re.split(r"\n\s*\n", words))
    sentences = _sentences(whole)
    topic = _wrong_topic(
        "\n".join(s for s in sentences if not _HARMLESS_IN_EMAIL.fullmatch(s)), _WRONG_EMAIL
    ) or _wrong_below(below, letters)
    if topic:
        return f"the email mentions {topic}, so Stealth didn't open its link"
    known = {a.strip().lower() for a in own}
    text = f"{words}\n{below}".replace(letters or "\0", "")
    if known and any(
        found.lower() not in known and not on(found.lower().rpartition("@")[2], domains)
        for found in _ANY_ADDRESS.findall(_decoded(text) or text)
    ):
        return "the email names somebody else's address, so Stealth didn't open its link"
    # "If you don't confirm, we will delete your details" isn't about a request.
    said = [s for s in sentences if not re.search(r"\b(?:if|unless|otherwise)\b", s)]
    clicks = [s for s in said if _ASKS_FOR_IT.search(s)]
    asked = [s for s in clicks if _CONFIRMS.search(s)] or clicks
    asked = asked or [s for s in said if _CONFIRMS.search(s)]
    about = any(_ABOUT.search(s) for s in said)
    if not about or not asked or not all(_THE_REQUEST.search(s) for s in asked):
        return (
            "the email doesn't say it's about removing your data, so Stealth didn't open its link"
        )
    return None


def _wrong_below(below: str, letters: str) -> str | None:
    def flat(text: str) -> str:
        return _flat(re.sub(r"(?m)^[ \t]*(?:>[ \t]*)+", "", text))

    text, ours = flat(below), flat(letters)
    for pattern, what in _WRONG_EMAIL:
        for match in pattern.finditer(text):
            before = text[: match.start()].split(" ")[-3:]
            after = text[match.end() :].split(" ")[:3]
            if " ".join(before) + match.group() + " ".join(after) not in ours:
                return what
    return None


class _Anchors(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[str, str]] = []
        self.reading = False
        self.quotes = 0  # how deep inside a quoted email
        self.quoted = True  # whether to keep those as well

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.quotes += tag == "blockquote"
        if tag == "a" and (self.quoted or not self.quotes):
            self.found.append((dict(attrs).get("href") or "", ""))
            self.reading = True

    def handle_endtag(self, tag: str) -> None:
        self.reading = self.reading and tag != "a"
        self.quotes -= tag == "blockquote" and self.quotes > 0

    def handle_data(self, data: str) -> None:
        if self.reading and len(self.found[-1][1]) < MAX_SENTENCE:
            self.found[-1] = (self.found[-1][0], self.found[-1][1] + data)


def anchors(html: str, *, quoted: bool = True) -> list[tuple[str, str]]:
    """The links in an HTML email, each with the text it shows. The address is as it's meant:
    the parser has turned "&amp;" into "&"."""
    parser = _Anchors()
    parser.quoted = quoted
    with suppress(AssertionError):
        parser.feed(html)  # never closed: see `_Page.read`
    return parser.found


# On every page of a great many sites, and no challenge by themselves: Cloudflare's background
# script, and Google's reCAPTCHA script where nothing on the page uses it.
_NO_CHALLENGE = re.compile(
    r"/cdn-cgi/challenge-platform/(?:h/[a-z]/)?scripts/jsd/[\w./-]{0,200}|"
    r"<script\b[^<>]{0,100}\bsrc=[\"']?https://www\.(?:google\.com|recaptcha\.net)/recaptcha/"
    r"(?:api|enterprise)\.js(?:\?(?:hl|render)=(?!explicit)[\w-]{1,100})?[\"']?"
    r"(?: (?:async|defer)(?:=[\"']{2})?){0,2} ?></script>",
    re.I,
)


def _robot(text: str, words: str) -> bool:
    """`words`: the page's text, seen or not, with a mark (a zero byte) where each tag was."""
    decoded = unescape(text)
    return any(
        ROBOT_CHECK.search(_NO_CHALLENGE.sub(" ", " ".join(t.split())))
        for t in (decoded, words.replace("\0", " "), words.replace("\0", ""))
    )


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
    """What Stealth keeps of a link it opened. The link itself can carry a token. One page has
    one fingerprint, however its address is spelt."""
    return hashlib.sha256(_tidy(url).encode()).hexdigest()


def _tidy(url: str) -> str:
    url = url.split("#", 1)[0]
    match = re.match(r"(https?)://([^/?]*)(.*)", url, re.I | re.S)
    if match is None:
        return url
    scheme, host, rest = match.group(1).lower(), match.group(2).lower(), match.group(3)
    host = host.removesuffix(":443" if scheme == "https" else ":80")
    rest = rest.rstrip("?&")
    return f"{scheme}://{host}{rest if rest.startswith('/') else '/' + rest}"


def safe_url(url: str, domains: set[str], *, reserved: bool = False) -> bool:
    """Whether `url` is a plain HTTPS address on one of `domains`.

    `reserved` lets through names that can never be real websites (`.example`, `.test`), for
    callers that only compare names and reach the network some other way.
    """
    try:
        return on(_host(url, reserved=reserved), domains)
    except (ValueError, _Stop):
        return False


def confirmation_links(urls: Iterable[str]) -> list[str]:
    """Links that look like "confirm your request", not the logo, policy or unsubscribe."""
    links = [u for u in urls if CONFIRM_URL.search(u) and not NOT_CONFIRM_URL.search(u)]
    return list(dict.fromkeys(links))


def link_to_copy(urls: Iterable[str], domains: set[str], *, vouched: bool) -> str | None:
    """The one confirmation link in an email, to show the person as text, or None if it isn't
    plain which one that is or what it does. Unless the sender is vouched for, only a link on
    the company's own website."""
    links = _candidates(urls, domains, confident=True)
    if len(links) != 1 or not links[0].isascii() or _wrong_address(links[0], domains):
        return None
    allowed = {_hostname(links[0])} if vouched else domains
    return links[0] if safe_url(links[0], allowed, reserved=True) else None


_UNKNOWN_SENDER = "Stealth couldn't confirm the email really came from them"
_NOT_TO_YOU = "this email wasn't addressed to you"
_WHICH_REQUEST = "Stealth can't tell which request this link belongs to, so it's left for you"
_ONLY_GMAIL = "Stealth can only check who sent an email in a Gmail mailbox"
_CANT_CHECK = f"{_ONLY_GMAIL}, so this link is left for you"
_UNCLEAR = "the link's address doesn't show what it does, so it's left for you"
_WRONG_ADDRESS = "the link's address suggests it does something else"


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
    below: str = "",
    letters: str = "",
    anchors: Iterable[tuple[str, str]] = (),
    opened: Iterable[str] = (),
    opening: Callable[[str], None] | None = None,
    own: Iterable[str] = (),
    by_form: bool = False,
) -> Result:
    """Visit the confirmation link if the rules allow, and say whether it's done.

    `headers`: the email's. Its sender must be vouched for (`vouched_for`, with the `authserv`
    names of the mailbox it was read from). None means there is no email to check, and the caller
    answers for the sender: the inbox always passes the email.
    `proven`: the email is tied to the request (see `processor`). `by_form`: only by a web form
    sent lately, not by answering our letter.
    `confident`: the classifier confidently identified a verification email. Only then
    may a single opaque external link stand in for a recognisable confirmation link.
    `words`: the email's own words, subject included; `below`: what it quotes, or seems to;
    `letters`: ours to the company, to know them by. `anchors`: its links, with the text shown.
    `own`: the person's addresses. An email that isn't to one of them is somebody else's.
    `opened`: the `fingerprint` of each link opened before; `opening` is told each new one just
    before it is visited, so it can be put on record first.
    """
    if checks_failed(headers, domains, authserv):
        return Result(False, None, "the email failed its sender checks, so Stealth didn't open it")
    if not proven:
        return Result(
            False,
            None,
            "Stealth couldn't match this email to our letter"
            + (", or to a web form sent lately" if FORM_TIE_ALLOWED else ""),
        )
    authserv = frozenset(authserv)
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
    if not vouched and not authserv and len(links) == 1 and fingerprint(links[0]) in set(opened):
        # In a mailbox where nobody can be vouched for, the person needn't be asked again.
        return Result(False, links[0], _REPEAT, repeat=fingerprint(links[0]))
    if not vouched:
        # Said together, so nobody takes "left for you to open" as "this one is fine".
        plain = len(links) == 1 and safe_url(links[0], set(known_relays))
        if plain and not RELAYS_ALLOWED:
            return Result(
                False,
                links[0],
                f"the link goes through another website ({host}), and "
                + (_UNKNOWN_SENDER if authserv else _ONLY_GMAIL),
                held=True,
            )
        return Result(False, None, _UNKNOWN_SENDER if authserv else _CANT_CHECK)
    if headers is not None and not sent_to(headers, own):
        return Result(False, None, _NOT_TO_YOU)
    if len(links) > 1:
        return Result(False, None, "there was more than one link, so Stealth didn't guess")
    if not links:
        if get is not None and found:
            return Result(False, found[0], "the link isn't on the company's own website over HTTPS")
        unclear = any(safe_url(u, domains, reserved=True) and _worth_a_look(u) for u in urls)
        return Result(
            False, None, _UNCLEAR if unclear else "Stealth couldn't find the confirmation link"
        )
    link = links[0]
    # Before what the email says: a reminder may well warn of cancelling a request that is, by
    # now, confirmed.
    if fingerprint(link) in set(opened):
        return Result(False, link, _REPEAT, repeat=fingerprint(link))
    if by_form and not FORM_TIE_ALLOWED:
        return Result(False, link, _WHICH_REQUEST, held=True)
    if words is not None:
        shown = " ".join(text for href, text in anchors if href == link)
        wrong = wrong_email(f"{words}\n\n{shown}", below, letters, own, domains)
        if wrong:
            return Result(False, link, wrong)
    if _wrong_address(link, domains):
        return Result(False, link, _WRONG_ADDRESS)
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
    r"\.(?:png|jpe?g|gif|svg|ico|webp|avif|css|js|woff2?|pdf)(?:$|[?#])|"
    rf"/(?:assets?|images?|social|{_UNSUBSCRIBE}|app-store)/",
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


def _worth_a_look(url: str) -> bool:
    """Not a picture, a policy, an unsubscribe link or a social network."""
    decoded = unquote(url)
    return not (
        NOT_CONFIRM_URL.search(decoded) or _SKIP.search(decoded) or under(_hostname(url), _SOCIAL)
    )


def _candidates(urls: Iterable[str], domains: set[str], confident: bool) -> list[str]:
    links = []
    for url in urls:
        host = _hostname(url)
        if not _worth_a_look(url):
            continue
        if confirmation_links([url]) or (
            confident and urlsplit(url).scheme == "https" and not on(host, domains)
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


_ASKS_TO_CONFIRM = re.compile(
    r"\b(?:confirm|verify|validate|complete|finish|finali[sz]e)\b|^yes\b|"
    r"\b(?:it|this|that) (?:was|is) (?:me|mine)\b"
)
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
    "address article aside blockquote body button dd details dialog div dl dt fieldset figure "
    "footer form h1 h2 h3 h4 h5 h6 header hr label legend li main nav ol option p pre section "
    "summary table tbody td tfoot th thead tr ul"
)
_ENDS_PARAGRAPH = _BLOCKS - _set("button label legend option summary body")
# Never on show as text, whatever their attributes.
_UNSEEN = _set(
    "script style template noscript title noframes iframe object textarea select datalist "
    "s strike del"
)
_HIDING_CLASSES = _set(
    "hidden hide d-none is-hidden invisible visually-hidden sr-only w-form-done w-form-fail"
)


# What the common page builders put on a part that is shown only sometimes. The page as it arrives
# holds every message at once, so nothing in such a part says which one is meant.
_SOMETIMES = re.compile(
    r"(?:data-)?(?:v-(?:if|else|else-if|show|cloak)|x-(?:show|if|cloak)|"
    r"ng-(?:if|show|hide|cloak|switch-when|switch-default)|data-bind)|\*ngif|\[hidden\]"
)
_SOMETIMES_CLASSES = _set("modal toast popover tooltip offcanvas collapse tab-pane")
_BUILT_HERE = _set("app root __next __nuxt ___gatsby")  # where a script puts the page
_NAV_TICKS = re.compile(r"nav|menu|toggle|theme|dark|burger|drawer|search", re.I)


def _sometimes(a: dict[str, str]) -> bool:
    return any(_SOMETIMES.fullmatch(name) for name in a) or not _SOMETIMES_CLASSES.isdisjoint(
        a.get("class", "").lower().split()
    )


_NO_SIZE = re.compile(
    r"(?:^|;)(?:(?:opacity|font-size|width|height|max-width|max-height):0(?:\.0*)?(?:[a-z]{2,4}|%)?|"
    r"opacity:0?\.[0-2]\d*|opacity:[0-2]?\d%|font-size:(?:[0-3]?\.\d+|[0-3])(?:px|pt)|"
    r"(?:left|top|right|bottom|text-indent):-(?:\d{3,}(?:\.\d*)?[a-z]{0,4}|"
# Words in no colour at all, though not a heading filled with a pattern of colours instead.
_NO_COLOUR = re.compile(
    r"(?:^|;)(?:color|-webkit-text-fill-color):(?:transparent|"
    r"(?:rgb|hsl)a?\([^()]{1,40}[,/]0?(?:\.0*)?%?\)|#[0-9a-f]{3}0(?![0-9a-f])|#[0-9a-f]{6}00)"
)


def _no_colour(style: str) -> bool:
    if "background-clip:text" in style and "gradient(" in style:
        return False
    if _NO_COLOUR.search(style):
        return True
    colours = dict(re.findall(r"(?:^|(?<=;))(color|background(?:-color)?):([^;!]{1,40})", style))
    behind = colours.get("background-color", colours.get("background"))
    return behind is not None and colours.get("color") == behind
    r"\d{2}(?:\.\d*)?(?:em|rem|vw|vh|%)))(?:!important)?(?:;|$)"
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
        or _CUT_AWAY.search(style) is not None
        or _no_colour(style)
        or "visibility:collapse" in style
        or _NO_SIZE.search(style) is not None
        or "\\" in style
        or "/*" in style  # written to be hard to read
    )


# The same, with an area cut to nothing or the whole thing moved out of view.
_CUT_AWAY = re.compile(
    r"(?:^|;)(?:clip:rect\((?:0|1px)|clip-path:(?:inset\((?:50|100)%|circle\(0|polygon\(00)|"
    r"margin-(?:left|top):-\d{3,}|transform:(?:translate(?:x|y|3d)?\(-\d{3,}|scale\(0\)))"
)
MAX_RULES = 300
MAX_SELECTORS = 5_000  # in one rule


@dataclass(frozen=True)
class _Rule:
    """What one hiding rule in a page's own <style> applies to: an element with all of these."""

    tag: str
    id: str
    classes: frozenset[str]
    attribute: tuple[str, str] = ("", "")  # looked at only in a rule with no class or id
    inside: tuple[_Rule, ...] = ()  # so are the elements it must be inside, in any order

    def covers(self, tag: str, a: dict[str, str], around: frozenset[_Rule] = frozenset()) -> bool:
        """`around`: which of the `inside` ones an element further out answers to."""
        name, value = self.attribute
        return (
            self.tag in ("", tag)
            and self.id in ("", a.get("id", "").strip())
            and self.classes.issubset(a.get("class", "").split())
            and (not name or (name in a and value in ("", a[name])))
            and around.issuperset(self.inside)
        )


def _simple(name: str) -> _Rule | None:
    """One element of a selector, or None for one that says too little to go by."""
    ids = re.findall(r"#((?:\\.|[\w-])+)", name)
    classes = re.findall(r"\.((?:\\.|[\w-])+)", re.sub(r"\[[^\[\]]*\]", "", name))
    tag = re.match(r"[\w-]*", name)
    attribute = re.search(r"\[\s*([\w-]+)\s*(?:=\s*[\"']?([^\"'\]]*))?", name)
    if len(ids) > 1 or not (ids or classes or attribute or name[:1] == "*" or (tag and tag[0])):
        return None
    only = attribute if not (ids or classes) else None
    return _Rule(
        tag.group().lower() if tag else "",
        "".join(ids).replace("\\", ""),
        frozenset(c.replace("\\", "") for c in classes),
        (only.group(1).lower(), (only.group(2) or "").strip()) if only else ("", ""),
    )


def _style_hides(style: str) -> bool:
    style = "".join(style.lower().split())
    return any(
        (
            "display:none" in style,
            "visibility:hidden" in style,
            "visibility:collapse" in style,
            _no_colour(style),
            _NO_SIZE.search(style),
            _CUT_AWAY.search(style),
        )
    )


_ATTRIBUTE = re.compile(r"\[\s*([\w-]{1,60})\s*(?:([~|^$*]?=)([^\[\]]{0,200}))?\]")


def _only_equals(match: re.Match[str]) -> str:
    """`[name=value]` with no spaces, and any other test of an attribute as only `[name]`."""
    name, test, value = match.groups()
    value = re.sub(r"[^\w-]", "", value or "")
    return f"[{name}={value}]" if test == "=" and value else f"[{name}]"


def _hiding_rules(page: str) -> frozenset[_Rule]:
    """The classes and ids the page's own style blocks hide. Not a reader of style sheets: it
    doesn't ask which rule wins, or for which screen. Doubt counts as hidden."""
    rules: set[_Rule] = set()
    looked_for: set[_Rule] = set()
    for block in re.split(r"<style\b", page, flags=re.I)[1:]:
        sheet = re.split(r"</style", block.partition(">")[2], maxsplit=1, flags=re.I)[0]
        kept = "".join(part.partition("*/")[2] for part in ("*/ " + sheet).split("/*"))
        for rule in kept.split("}"):
            before, _, style = rule.rpartition("{")
            if not _style_hides(style):
                continue
            selectors = before.rpartition("{")[2].rpartition(";")[2]
            selectors = _ATTRIBUTE.sub(_only_equals, re.sub(r"\([^()]*\)", "", selectors))
            each = dict.fromkeys(selectors.split(","))
            if len(each) > MAX_SELECTORS:
                raise _Stop("the page was too large to check")
            for selector in each:
                names = re.split(r"[\s>+~]+", selector.strip())
                last = names[-1]
                if re.search(r"::|:(?:before|after|first-l|empty)", last, re.I):
                    continue  # a decoration, or an element with nothing in it
                around = [_simple(re.sub(r"(?<!\\):[\w-]+", "", name)) for name in names[:-1]]
                hides = _simple(re.sub(r"(?<!\\):[\w-]+", "", last))
                if hides is None:
                    continue
                if not (hides.id or hides.classes) and not re.search(r"[+~]", selector):
                    hides = replace(hides, inside=tuple(rule for rule in around if rule))
                rules.add(hides)
                looked_for.update(hides.inside)
                if len(rules) + len(looked_for) > MAX_RULES:
                    raise _Stop("the page was too large to check")
    return frozenset(rules)


_TYPED = _set("text search email tel number password url date")
_SEARCHES = _set("q s query search keyword keywords")
_GOES_ON = re.compile(r"(?:continue|proceed|next(?: step)?|finish)\W*")
_GOES_HOME = re.compile(
    r"(?:continue|return|back|go|go back) to (?:our |the )?(?:home ?page|home|web ?site|site)\W*|"
    r"(?:submit|make|start) (?:another|a new) (?:\w+ )?request"
)


@dataclass
class _Form:
    method: str
    search: bool  # it says that's what it is
    words: list[str] = field(default_factory=list)
    plain: list[str] = field(default_factory=list)  # as `_Page.plain`
    inputs: list[tuple[str, str]] = field(default_factory=list)  # (type, name) of each in sight
    sends: bool = False

    def only_searches(self) -> bool:
        """The site's search box, with nothing in it about the request."""
        flat = _flat(" ".join(self.words))
        return (
            self.method == "get"
            and len(self.inputs) == 1
            and self.inputs[0][0] in {"search", "text"}
            and (self.search or self.inputs[0][0] == "search" or self.inputs[0][1] in _SEARCHES)
            and not (_ABOUT.search(flat) or _ASKS_TO_CONFIRM.search(flat) or "request" in flat)
        )


class _Page(HTMLParser):
    """One read of a page: the words a person would see, and its buttons and form.

    For a form it accepts a narrow subset of HTML, and rejects ambiguous form ownership and
    overrides."""

    def __init__(self) -> None:
        super().__init__()
        # Each open element, and whether it's out of sight: for certain, and by a style rule.
        self.open: list[tuple[str, bool, bool]] = []
        self.around: list[frozenset[_Rule]] = []  # and which rules for what's inside it hold
        self.looked_for: frozenset[_Rule] = frozenset()
        self.begins: list[tuple[int, int]] = []  # and where its words begin, in two lists below
        self.unfinished = False  # it has an empty place that a script would fill
        self.places = 0
        self.cells: list[int] = []  # for each table row being read, how many cells have words
        self.rules: frozenset[_Rule] = frozenset()
        self.count: dict[str, int] = {}
        self.pieces: list[str] = []  # every word, seen or not, with a mark at each tag
        self.seen: list[str] = []  # the words in sight, a new line at each block
        self.outside: list[str] = []  # of those, the ones outside any form that asks
        # The same, with a mark in place of what a style rule hides. It counts against the page,
        # and never for it: a script, or another rule, may bring it into view.
        self.plain: list[str] = []
        self.everything: list[str] = []  # the words, seen or not, but no scripts or styles
        self.form: _Form | None = None  # the one being read
        self.cookies: int | None = None  # how deep the cookie notice being read is
        self.cookie_words: list[str] = []  # what it says
        self.cookie_asks = False  # and whether it has a button that would count anywhere else
        self.moves_on = False  # it sends the visitor to another page, or shows one inside it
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
        self.rules = _hiding_rules(text)
        self.looked_for = frozenset(outer for rule in self.rules for outer in rule.inside)
        # Fed once and never closed: closing makes the parser start again at every "<" of an
        # unfinished tag, which on a hostile page takes minutes. An unfinished tag is refused.
        self.feed(text + " ")
        if self.rawdata.strip():
            raise _Stop("Stealth couldn't read the page")
        if len(self.words) > MAX_WORDS:
            raise _Stop("the page was too large to check")
        self._end_link()
        self._end_form()
        self._end_cookies()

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

    @property
    def masked(self) -> bool:
        return bool(self.open) and self.open[-1][2]

    def _close(self, tag: str) -> None:
        """Close the nearest open `tag`, and everything left open inside it."""
        while self.count.get(tag):
            name, _hidden, _masked = self.open.pop()
            self.around.pop()
            self.count[name] -= 1
            self._end_part(name, *self.begins.pop())
            if self.cookies is not None and len(self.open) <= self.cookies:
                self._end_link()
                self._end_cookies()
            if name == tag:
                return

    def _end_part(self, tag: str, piece: int, place: int) -> None:
        if piece >= 0:  # where a script puts the page
            self.places += 1
            empty = self.places > 20 or not any(p.strip("\0 \r\n\t") for p in self.pieces[piece:])
            self.unfinished |= empty
        if tag == "table":  # one inside another is only there for the layout
            self.cells = [-1000] * len(self.cells)
        elif tag in {"td", "th"} and self.cells:
            self.cells[-1] += any(w.strip() for w in self.plain[place:])
        elif tag == "tr" and self.cells and self.cells.pop() > 1:
            # "Green: your request is confirmed. Grey: nobody has used the link."
            self.plain[place:] = [_MASKED if w.strip() else w for w in self.plain[place:]]

    def _say(self, words: str, *, hidden: bool = False) -> None:
        """Words, or a break: a space for one inside a sentence, a new line between blocks."""
        if not (self.count.get("script") or self.count.get("style") or self.count.get("title")):
            self.everything.append(words)
        if hidden:
            return
        self.seen.append(words)
        if self.cookies is not None:
            self.cookie_words.append(words)
        plain = _MASKED if self.masked and words.strip() else words
        into = self if self.form is None else self.form
        into.plain.append(plain)
        (self.outside if self.form is None else self.form.words).append(words)

    def _break(self, tag: str) -> None:
        if tag in _BLOCKS or tag == "br":
            self._say(" " if tag == "br" else "\n")

    def _end_form(self) -> None:
        form, self.form = self.form, None
        if form is None:
            return
        if form.sends or form.inputs:
            self.asks = self.asks or not form.only_searches()
        else:  # nothing to fill in or press: some sites put the whole page in one
            self.outside += form.words
            self.plain += form.plain

    def _end_cookies(self) -> None:
        """Its buttons are nothing to do with the request, unless it says otherwise: some sites
        put the whole page inside something named after cookies."""
        words = _flat("".join(self.cookie_words))
        if self.cookie_asks and ("request" in words or _ABOUT.search(words)):
            self.asks = True
        self.cookies, self.cookie_words, self.cookie_asks = None, [], False

    def _end_link(self) -> None:
        if self.link is None:
            return
        label = _flat("".join(self.link))
        asks = _BUTTON_ASKS if self.link_is_button else _ASKS_TO_CONFIRM
        if not _GOES_HOME.fullmatch(label) and (asks.search(label) or _GOES_ON.fullmatch(label)):
            if self.cookies is None:
                self.asks = True
            else:
                self.cookie_asks = True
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
        framed = tag == "iframe" and not (
            self.hidden or _hides("div", a) or {a.get("width"), a.get("height")} & {"0", "1"}
        )
        refresh = tag == "meta" and a.get("http-equiv", "").strip().lower() == "refresh"
        self.moves_on |= framed or (refresh and "url" in a.get("content", "").lower())
        out_of_sight = self.hidden or _hides(tag, a)
        if (
            self.cookies is None
            and tag in {"div", "section", "aside", "dialog"}
            and re.search(r"cookie|onetrust", f"{a.get('id', '')} {a.get('class', '')}".lower())
        ):
            self.cookies = len(self.open)
        if tag not in _VOID:
            around = self.around[-1] if self.around else frozenset()
            masked = (
                self.masked
                or any(rule.covers(tag, a, around) for rule in self.rules)
                or _style_hides(a.get("style", ""))
                or _sometimes(a)
            )
            place = len(self.pieces) if a.get("id", "").lower() in _BUILT_HERE else -1
            self.begins.append((place, len(self.plain)))
            if tag == "tr":
                self.cells.append(0)
            met = {rule for rule in self.looked_for - around if rule.covers(tag, a)}
            self.around.append(around | met if met else around)
            self.open.append((tag, out_of_sight, masked))
            self.count[tag] = self.count.get(tag, 0) + 1
        if not out_of_sight:
            self._look_for_buttons(tag, a)
        self._read_form(tag, a, len(a) != len(attrs), out_of_sight)

    def _look_for_buttons(self, tag: str, a: dict[str, str]) -> None:
        kind = a.get("type", "submit" if tag == "button" else "text").lower()
        looks = (
            a.get("role", "").lower() == "button"
            or re.search(r"\bbtn|\bbutton|\bcta\b", a.get("class", "").lower())
            or ("onclick" in a and tag not in _BLOCKS)
        )
        if tag == "img" and self.link is not None:
            self.link.append(f" {a.get('alt', '')} ")
        self.asks = self.asks or (tag == "input" and kind == "file")
        if tag == "input" and kind in {"checkbox", "radio"} and self.cookies is None:
            said = " ".join(a.get(name, "") for name in ("id", "name", "class", "aria-label"))
            self.asks = self.asks or not _NAV_TICKS.search(said)
        typed = tag == "textarea" or (tag == "input" and kind in _TYPED)
        if tag in {"button", "input"} and kind in {"submit", "image"} and self.form is not None:
            self.form.sends = True
            self.form.words.append(f"\n{a.get('value', '')} {a.get('aria-label', '')}\n")
        elif tag in {"button", "input"} and kind in {"submit", "image"} and "form" in a:
            self.asks = True
        elif (typed or tag == "select") and self.form is not None:
            self.form.inputs.append((kind, a.get("name", "").lower()))
        elif typed:
            self.asks = self.asks or not (kind == "search" or a.get("name", "") in _SEARCHES)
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
            self._end_form()
            if not out_of_sight:
                self.form = _Form(a.get("method", "get").lower(), a.get("role", "") == "search")
                self.form.words.append(f"\n{_decoded(a.get('action', '')) or 'confirm'}\n")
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
        # A line break in the source is only a space on the page.
        words = re.sub(r"\s+", " ", data)
        self._say(words, hidden=self.hidden)
        if self.link is not None and not self.hidden:
            self.link.append(words)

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
            self._end_form()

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
    everything = "".join(page.everything)
    if "{{" in everything or everything.lstrip().startswith(("{", "[")):
        raise _Stop("the page wasn't one for a person to read")  # a script's, or a program's
    done = _done("".join(page.outside), everything, "".join(page.plain), unfinished=page.unfinished)
    if done and page.moves_on:
        raise _Stop("the page opens another one, so Stealth couldn't be sure")
    if done and page.asks:
        raise _Stop("the page has other buttons, so Stealth couldn't be sure")
    if done:
        return None
    if not page.asks:
        raise _Stop("the page didn't say it was confirmed")
    if pressed:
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
            own = on(host, domains)
            # A service may pass the link along inside itself. It can't pass it to another one,
            # and the company's site can't pass it back.
            within = service is not None and _relay(host, [service]) is not None
            if hops and not own and not within:
                raise _Stop(f"the link went to another website ({host}), so Stealth stopped")
            if _wrong_address(url, domains):  # the service's own pages too: "/subscribe/confirm"
                raise _Stop(_WRONG_ADDRESS)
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
            # The email's own link, and every page of the company's: two links can lead to one.
            mark = fingerprint(url) if own or not hops else None
            if mark in opened and not (submitting or pressed):
                raise _Repeat(mark)
            address = _address(host, resolve, deadline)
            if mark is not None and mark not in marks:
                if opening is not None:  # just before it's asked for: a failed lookup isn't a visit
                    opening(mark)
                marks.append(mark)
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
