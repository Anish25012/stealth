"""What a company's page says after a form is sent, read one sentence at a time.

Only a plain statement that the request arrived counts as a receipt. "Once your request is
received" is not one, nor is "we've emailed you a link": that is one more thing to do.
"""

from __future__ import annotations

import re

RECEIVED, ERROR, MORE, UNCLEAR = "received", "error", "more", ""

_REQUEST = r"(?:(?!not\b|no\b)[\w-]+ ){0,3}?request"
_DONE = r"(?:now |successfully )?(?:received|submitted)"
_RECEIVED = re.compile(
    rf"\byour {_REQUEST} (?:has been |was |is )?{_DONE}\b|"
    rf"\bwe(?:'ve| have)? (?:now |successfully )?received your {_REQUEST}\b|"
    rf"^\W*(?:(?!no\b|not\b)[\w-]+ ){{0,2}}request (?:has been )?{_DONE}(?: successfully)?\W*$"
)
_CONDITION = re.compile(
    r"\b(?:if|once|when|whenever|after|until|unless|before|as soon as|cannot|can't|not yet|"
    r"(?:will|should|must|to|being) (?:be )?(?:received|submitted))\b"
)
# About something other than a removal request.
_OTHER = re.compile(
    r"\b(?:cancel\w*|withdraw\w*|keep|newsletters?|subscri\w+|sign[- ]?up|marketing|offers?|"
    r"demo|quote|account)\b"
)
_ERROR = re.compile(
    r"\b(?:errors?|fail(?:ed|ure)?|invalid|unsuccessful|try again|unable|could not|couldn't|"
    r"not (?:been )?(?:received|submitted|sent)|went wrong|is required|please (?:correct|fix))\b"
)
_ASKS = re.compile(
    r"\b(?:upload|attach|provide|send us|supply|need|require[sd]?)\b[^.]{0,60}"
    r"\b(?:id|identification|passport|licence|license|photo|proof|documents?)\b|"
    r"\b(?:enter|type|use)\b[^.]{0,30}\bcode\b|"
    r"\b(?:sent|send|emailed|texted) you (?:a|an|the)\b[^.]{0,40}\b(?:link|code|email to)\b|"
    r"\b(?:click|follow|press|open|use)\b[^.]{0,40}\blink\b|"
    r"\b(?:verify|confirm|validate) (?:your|the) (?:e-?mail|identity|address|request)\b|"
    r"\bcheck your (?:e-?mail|inbox)\b"
)


def sentences(text: str) -> list[str]:
    text = text.replace("\u2019", "'").replace("\u2018", "'").lower()
    parts = re.split(r"(?<=[.!?])\s+|[\r\n\t]+", text)
    return [s for s in (" ".join(p.split()) for p in parts) if s]


def verdict(text: str, before: str = "") -> str:
    """RECEIVED, ERROR, MORE (they want something else first) or UNCLEAR.

    `before` is what the page said before the form was sent: a sentence that was already
    there says nothing about this request.
    """
    old = set(sentences(before))
    received = error = False
    for sentence in sentences(text):
        if sentence in old or re.match(r"\W*if\b", sentence):
            continue
        if _ASKS.search(sentence):
            return MORE
        if _CONDITION.search(sentence) or sentence.endswith("?"):
            continue
        if _ERROR.search(sentence):
            error = True
        elif _RECEIVED.search(sentence) and not _OTHER.search(sentence):
            received = True
    if error:
        return ERROR
    return RECEIVED if received else UNCLEAR
