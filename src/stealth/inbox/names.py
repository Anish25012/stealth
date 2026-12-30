"""Whether a line is a signature: a person's name, a job, a team, a company, how to reach them.

A name can be anything, so it can't be listed; but "Please Disregard Above" and "Correction To
Follow" have a name's shape too, and under an answer they take it back. So it is the other way
round: every word of a line must be a word of a job, a team or an address, the company's own name,
or one that isn't English at all (three of those at most: a person's name). `words.txt` is what
counts as English: common words, those of letters about data and money, and a few that say "not"
or "kept" in the languages a company may answer in. A name that is a word too ("Reed", "Grace") is
known only if it is in `_ALSO_NAMES`, and is never one that says something ("Will", "Bill").

A name nobody listed that is an ordinary word costs the person a look, and no more.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

MAX_LINE = 90
MAX_NAMES = 3  # words of a line that nothing here knows


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# What a job or a team is called in the end. A line of the words below that ends in none of these
# ("Marketing and Advertising", "Acme requests information") may say what the answer leaves out.
_HEADS = _words(
    "team teams department office officer officers manager managers lead head director directors "
    "counsel analyst specialist adviser advisor administrator admin coordinator executive "
    "associate assistant agent representative support service services desk operations dpo "
    "compliance"
)
_TITLES = _words("mr mrs ms miss mx dr prof sir")
_FIRMS = _words("ltd limited plc llp inc llc gmbh ag bv sa srl group")
# Only between the others, never first or last: "Marketing On" says something.
_JOINING = _words("the a and of for at & - | /")
_JOBS = _words(
    "admin team teams support privacy customer customers service services care data protection "
    "officer officers compliance legal department desk office manager managers head director "
    "directors dpo gdpr uk eu ltd limited plc inc llc llp gmbh ag bv sa srl pty group co "
    "company mr mrs ms miss dr sir prof assistant advisor adviser executive specialist senior "
    "junior lead analyst coordinator representative agent consultant administrator associate "
    "deputy chief president founder partner secretary clerk handler engineer counsel solicitor "
    "paralegal governance security rights operations relations success experience enquiries "
    "requests information global international national regional european british england wales "
    "scotland ireland northern kingdom united britain "
)
# What a company does, as its own name or a team's says it. None is a word for what may be kept.
_TRADES = _words(
    "apps audiences estates lettings partners marketing media retail insurance insight insights "
    "intelligence analytics science sciences solutions systems consulting management hub lab "
    "labs works house exchange direct people search digital online technology technologies "
    "software communications publishing finance financial travel health energy property homes "
    "motors foods stores networks network advertising ads research studio studios agency "
    "holdings ventures brothers sons data bank banking credit telecom mobile web "
)
# Words that make no company's name by themselves.
COMMON = _JOBS | _TRADES | _JOINING
# The countries, and the towns that companies write from most: none is a word for anything else.
_PLACES = _words(
    "england wales scotland ireland northern united kingdom uk great britain london manchester "
    "birmingham leeds liverpool bristol sheffield newcastle nottingham leicester edinburgh "
    "glasgow cardiff belfast"
)
_STREETS = _words(
    "street st road rd lane ln avenue ave way drive close court place square house building "
    "buildings floor suite unit park gardens terrace crescent hill green row mews wharf quay "
    "yard mill centre center business industrial estate station church chapel bridge market "
    "high king king's kings queen queen's queens victoria old new north south east west upper "
    "lower great little first second third fourth fifth ground po box city town tower towers "
    "gate cross field fields wood river castle london reading bath sale "
)
_ALSO_NAMES = _words(
    "abbot abbott amber april archer ash ashes august autumn bailey baker ball bank banks "
    "barber barker barley barnes barrow basil bass bates bean beck bell berry bishop black "
    "blake bloom blue bond booth bowen bowers bowman bradley bridges bright brook brooke brooks "
    "brown buck bunny burns bush butcher butler cannon carol carpenter carter carver chance "
    "chandler chapel chapman charity chase cherry christian chuck church clay clement clements "
    "cliff cole collier constable cook cooke cooper crane crisp cross crystal curry daisy dale "
    "dame dawn day dean dell dennis derby diamond dick dixon dolly don drake drew duke dyer "
    "eagle earl eden ernest faith farmer farrow fay fern field fields finch fisher fletcher "
    "flint flora flower flowers ford forest forester foster fowler fox francis frank franks "
    "freeman french frost fry fuller gale gardener gardiner gardner garland gates gene ginger "
    "glass glen glover golden goldsmith goodman goodwin gordon grace graham grant graves gray "
    "green greene grey griffin grove guy hale hall harding hardy harp harper harry hart hawk "
    "hawkins hay hazel head heath heather hill hills holly holmes homer hood hooper hope hopper "
    "horn hornsby howe hunt hunter iris ivy jack jade jasmine jasper jay jean jenny jersey "
    "jewel job john joy june kay kerr king kirk knight lacy lake lamb lance lane laurel lea lee "
    "lily little lodge love lowe luke madden marina marine mark marks marsh martin mason matt "
    "max may mead melody mercy merry mike miles mill miller mills milner mole moody moon moore "
    "moss myrtle nelson nick noble noel north olive oliver opal owen page painter palmer park "
    "parker parks parsons pat patience paul peacock pearl peel penny perry peter piers pike "
    "piper pitt pole pollard pond poole pope porter potter powers price priest prince prior "
    "prudence quill rainbow ralph ray reed reeve reeves rex rice rich richard riley rivers rob "
    "robin rock roger rogers roman root rose rosemary rowan ruby rush russell sage sally salmon "
    "sample sander sandy sanger saunders sawyer scarlet scott shaw shepherd sherry sidney "
    "silver singer skinner skipper skye sky slater small smith snow sparks spencer spring stack "
    "stacy steel sterling stern steve stone street strong summer summers swan sweet tanner tate "
    "taylor temple terry thorn thorne tiger tim timothy tom tony townsend trinity troy tucker "
    "turner tyler underwood vale valentine vera victor viola violet wade walker wall waller "
    "walls walter ward warden warner warren waters watts weaver webb webster weeks wells west "
    "wheeler white whitehead wilder winter winters wolf wood woods woody wren wright yates "
    "young "
    # These end as English words do.
    "ahmed alfred browning clement dowling fielding fleming golding hadley harding keating "
    "kipling jarred manning mildred mohamed mohammed muhammed riding saeed spalding stirling "
    "syed waheed walling wilfred whiting wilding winifred "
)
_ENDINGS = re.compile(
    r"\w{3,}(?:tion|tions|ment|ments|ness|able|ible|ably|ibly|ally|ously|edly|ingly|ously|ised|"
    r"ized|ated|ished|cted|nded|rred|lled|pped|sted|less|ful|sions?)|\w{3,}(?:[^aeiou]ed|ing)"
)
_NAME_WORD = re.compile(r"[^\W\d_][\w'.&-]*")
_NUMBER = re.compile(r"\d{1,5}[A-Za-z]?|\d[A-Z]{2}|[A-Z]{1,2}\d[A-Z\d]?")
_POSTCODE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}\b")
_PRONOUNS = re.compile(r"\((?:he|she|they)/(?:him|her|them)(?:/(?:his|hers|theirs))?\)", re.I)
_ON_BEHALF = re.compile(r"\b(?:for and )?on behalf of\b", re.I)
_LATIN = re.compile(r"[A-Za-z\u00c0-\u017f'.-]+")  # and the usual accents
_REACHED = re.compile(r"\+?[\d ()-]{7,20}")
_LABEL = re.compile(
    r"(?:t|tel|telephone|phone|m|mobile|e|e-?mail|w|web|website|dpo|a|address)[.:]{0,2} "
    r"|(?:t|tel|telephone|phone|m|mobile|e|e-?mail|w|web|website|dpo|a|address)[.:]{1,2}"
)


@lru_cache(maxsize=1)
def english() -> frozenset[str]:
    return _words(Path(__file__).with_name("words.txt").read_text(encoding="utf-8"))


def _stems(word: str) -> Iterable[str]:
    yield word
    for end, puts in (
        ("ies", ("y",)),
        ("es", ("", "e")),
        ("s", ("",)),
        ("ied", ("y",)),
        ("ed", ("", "e")),
        ("ing", ("", "e")),
        ("ly", ("", "le")),
        ("er", ("", "e")),
    ):
        if word.endswith(end) and len(word) - len(end) >= 3:
            root = word[: -len(end)]
            yield from (root + put for put in puts)
            if end in ("ed", "ing", "er") and root[-1] == root[-2]:
                yield root[:-1]


def says_something(word: str) -> bool:
    """Whether a word has a meaning, as far as anybody can list those: so it is no name."""
    # "NotDeleted", "Kept-Invoices", "O'Neill", "McDonald": each part by itself.
    spaced = re.sub(r"(?<=[^\W\d_A-Z])(?=[A-Z])", " ", word)
    for part in re.split(r"[\s'.&_-]+", spaced):
        low = part.lower()
        if len(low) < 2 or low in _ALSO_NAMES:
            continue
        if _ENDINGS.fullmatch(low) or any(stem in english() for stem in _stems(low)):
            return True
    return False


def is_name(word: str) -> bool:
    """One word of a person's name, or of a company's or a town's."""
    return (
        len(word) <= 40
        and bool(_NAME_WORD.fullmatch(word))
        and bool(_LATIN.fullmatch(word))
        and word[0].isupper()
        # "PTO", "TBC" and "WIP" say something; "J" is an initial.
        and not (1 < len(word.strip(".")) <= 4 and word.isupper())
        # "Excl." is a word cut short; "J." is an initial.
        and not (word.endswith(".") and len(word) != 2)
        and not says_something(word)
    )


def is_contact(line: str) -> bool:
    """A line of phone numbers, addresses and websites, with what each is called. Piece by
    piece, so that no line can be tried in more ways than it has pieces."""
    if len(line) > MAX_LINE:
        return False
    line = line.lower()
    pieces = re.split(r"[|,/]| - ", line)
    for piece in pieces:
        words = piece.strip()
        label = _LABEL.match(words)
        words = (words[label.end() :] if label else words).strip()
        # "020 7946 0123 privacy@acme.example", with nothing between them.
        rest = re.sub(r"@(?:mail|mine|url)\b", "", words).strip()
        if not words or (rest and not _REACHED.fullmatch(rest)):
            return False
        if rest and not 7 <= sum(ch.isdigit() for ch in rest) <= 15:
            return False
    return True


def is_code(code: str) -> bool:
    """A reference: numbers, with letters that make no word. "On-hold-until-2027" says something."""
    parts = re.findall(r"[^\W\d_]+", code)
    return all(p.lower() in _IN_CODES or not says_something(p) for p in parts) and (
        sum(len(p) > 4 for p in parts) == 0
    )


_IN_CODES = _words("ref req case dsar sar dsr gdpr ticket dpo id inc er del rem sr no cs")


def _is_people(words: list[str]) -> bool:
    """A person's name: three words at most, and a title before them."""
    while words and words[0].lower().strip(".") in _TITLES:
        words = words[1:]
    return 0 < len(words) <= MAX_NAMES and all(is_name(word) for word in words)


def _is_job(words: list[str]) -> bool:
    """A job or a team: it ends in what one is called, or in whose it is ("Head of Privacy"),
    and every other word is one of theirs, or the company's own name."""
    lows = [word.lower().strip(".") for word in words]  # "Privacy Team." ends a sentence
    if not all(low in _JOBS or low in _TRADES or low in _JOINING or low == "@co" for low in lows):
        return False
    while lows and lows[-1] == "@co":  # "Privacy Team, Acme", "The Privacy Team at Acme"
        lows.pop()
        while lows and lows[-1] in _JOINING:
            lows.pop()
    if not lows or lows[0] in _JOINING - {"the"}:
        return False
    first = lows[1] if len(lows) > 1 and lows[0] == "the" else lows[0]
    of = "of" in lows and first in ("head", "director", "office") and lows[-1] not in _JOINING
    return lows[-1] in _HEADS or of


def is_mailbox(who: str) -> bool:
    """Who an email is from or to, as a mail program writes it: a signature, or the words of a job
    or a team with no "team" after them ("Privacy")."""
    return is_signature(who) or (
        len(who) <= MAX_LINE and all(w.lower() in _JOBS or is_name(w) for w in who.split())
    )


def is_company(line: str, company: re.Pattern[str] | None = None) -> bool:
    """A company's name: the one the case is about, or one that ends as companies' do."""
    line = line.strip(" ,")
    if company is not None:
        line = company.sub(" @co ", line)
    words = line.split()
    if words == ["@co"]:
        return True
    if len(words) < 2 or words[-1].lower().strip(".") not in _FIRMS:
        return False
    while len(words) > 1 and words[-1].lower().strip(".") in _FIRMS:
        words = words[:-1]
    named = [w for w in words if w == "@co" or is_name(w)]
    others = [w.lower() for w in words if w not in named]
    return 0 < len(named) <= MAX_NAMES and all(low in _TRADES | _JOINING for low in others)


_STREET = _words(
    "street st road rd lane ln avenue ave way drive close court place square house building "
    "buildings park gardens terrace crescent hill row mews wharf quay yard mill centre estate"
)
_UNIT = _words("floor suite unit box building")


def is_address(line: str) -> bool:
    """A postal address: a number and then a street ("12 High Street"), a numbered floor, unit
    or box, or a postcode; and nothing beside it but the names of places."""
    if len(line) > MAX_LINE:
        return False
    placed = False
    unknown = 0
    for piece in re.split(r"[,|]", _POSTCODE.sub(" @code ", line.strip(" ,."))):
        words = [w for w in re.split(r"[\s()]+", piece) if w]
        lows = [w.lower().strip(".") for w in words]
        numbers = [i for i, w in enumerate(words) if _NUMBER.fullmatch(w)]
        placed = placed or "@code" in words
        for i in numbers:
            near = lows[i + 1 : i + 5]
            street = any(low in _STREET for low in near[1:])
            unit = (i > 0 and lows[i - 1] in _UNIT) or (near and near[0] == "floor")
            if not (street or unit):
                return False
            placed = True
        for i, (word, low) in enumerate(zip(words, lows, strict=True)):
            if i in numbers or word == "@code" or low in _STREETS or low in _PLACES:
                continue
            if low in ("the", "of", "and") and 0 < i < len(words) - 1:
                continue
            if not is_name(word):
                return False
            unknown += 1
    return placed and unknown <= MAX_NAMES


def is_signature(line: str, company: re.Pattern[str] | None = None) -> bool:
    """A name, a job, a team, a company, an address or a phone number: each part of the line
    between commas, bars and brackets is one of them."""
    return people_in(line, company) is not None


def people_in(line: str, company: re.Pattern[str] | None = None) -> int | None:
    """How many people a line of a signature names, or None if it is no such line. Nothing but its
    shape says that a name is one, so whoever reads the signature allows it only one."""
    line = line.strip(" ,")
    if not line or line == "." or is_contact(line) or is_address(line):
        return 0
    if len(line) > MAX_LINE or re.search(r"[?!;:%\u00a3$\u20ac\d]", line):
        return None
    line = _ON_BEHALF.sub(" , ", _PRONOUNS.sub(" ", line))
    if company is not None:
        line = company.sub(" @co ", line)
    names = people = 0
    for piece in re.split(r"[,()|]| - ", line):
        words = piece.split()
        if not words:
            continue
        if words[0].lower() == "for" and is_company(" ".join(words[1:])):
            continue
        if is_company(" ".join(words)) or _is_job(words):
            continue
        if all(word.lower() in _PLACES or word.lower() == "and" for word in words):
            continue
        if not _is_people(words):
            return None
        names += len(words)
        people += 1
    return people if names <= MAX_NAMES else None
