"""What a review of 0.5.3 found in the reader: each is a reply that settled a case and shouldn't
have, or one that could stop the check. Made-up companies and people."""

import inspect
import itertools
import re
import time
from datetime import date
from email.message import Message

import pytest

from stealth.inbox import classifier as c
from stealth.inbox import names, understood
from tests.test_reader_unfinished import NOT_AN_ANSWER
from tests.test_whole_reply import NEAR

DELETED = "We have deleted your data."
SAM = ("sam@example.org", "Sam Carter")


def settles(text, company="Acme Ltd", sender="privacy@acme.example", own=SAM, date=None, letter=""):
    headers = Message()
    headers["From"] = f"Privacy <{sender}>"
    if date:
        headers["Date"] = date
    found = c.classify("Re: Erasure request", text, headers, (), company, own, lambda: letter)
    return found.confident and found.kind in c.SETTLES


# 4: nothing anybody can write takes long to read --------------------------------------------------

RUNS = {
    "digits": "1",
    "digits and gaps": "1 ",
    "brackets": "(1)-",
    "phone numbers": "020 7946 0123 ",
    "phone numbers, listed": "020 7946 0123 | ",
    "addresses": "a@b.example ",
    "web addresses": "www.b.example | ",
    "names": "Sam ",
    "titles": "Data Protection Team ",
    "initials": "J. ",
    "commas": "Sam, ",
    "a company's own name": "Acme ",
    "legal forms": "Ltd ",
    "registered": "registered in England and Wales ",
    "offices": "registered office: London ",
    "footer": "this email is confidential and intended only for the addressee ",
    "greetings": "Dear Sam ",
    "adverbs": "now ",
    "adverbs, joined": "fully and permanently ",
    "verbs": "deleted and ",
    "stores": "from our systems and backups ",
    "stores, joined": "and backups ",
    "stores, listed": ", databases ",
    "processors": "and our processors ",
    "copies": "including any copies held by our processors ",
    "openings": "we can confirm that ",
    "openings, short": "confirm ",
    "openings, dated": "further to your request of 3 March 2026, ",
    "looked": "we have searched our records and ",
    "clauses": "we have deleted your data and ",
    "clauses, unjoined": "your data has been deleted ",
    "nothing": "we hold no data about you and ",
    "nothing, short": "no data about you ",
    "whose": "for your name, ",
    "dates": "on 3 March 2026 ",
    "thanks": "thank you for your request ",
    "thanks, short": "thank you ",
    "questions": "any questions or concerns, ",
    "quotes": "> ",
    "lines": "Sam\n",
}
STARTS = ("", "Regards,\n", "We have deleted your data ", "Dear ", "This email ", "If you ")


@pytest.mark.parametrize("piece", RUNS.values(), ids=RUNS.keys())
def test_the_worst_that_can_be_written_is_read_at_once(piece):
    """As long as a sentence, or a line, may be; one just over it; and far longer. The end fits
    nothing, so every way of reading the rest is tried."""
    for start, size in itertools.product(STARTS, (90, 690, 5000)):
        text = f"{DELETED}\n\n{start}{(piece * size)[:size]}X\u00a7"
        began = time.perf_counter()
        understood.said(text)
        assert time.perf_counter() - began < 0.7, (start, size)


def phrases():
    """Every phrase written out in a pattern of the reader's: the runs of letters between the
    signs, each choice by itself, and in pairs as they stand beside each other."""
    found = set()
    for source in (inspect.getsource(understood), inspect.getsource(names)):
        for text in re.findall(r'"((?:[^"\\\n]|\\.)*)"', source):
            bare = re.sub(r"\{\w+\}|\\.|\(\?[:=!<P]*(?:<\w+>)?|\[[^\]]*\]", "\n", text)
            runs = [r.strip() for r in re.split(r"[|()?*+{}\n]", bare)]
            runs = [r for r in runs if re.fullmatch(r"[\w@',.:& -]{2,60}", r)]
            found.update(runs)
            found.update(f"{a} {b}" for a, b in itertools.pairwise(runs))
    return sorted(found)


def test_no_phrase_of_its_own_repeated_holds_the_reader_up():
    """Two ways of matching one phrase inside a repeat double the time for each time it stands
    there. So every phrase the patterns know, said 5 to 60 times over: below the number of times
    that is refused unread (`MAX_SAME`), where the patterns do the work, and above."""
    known = phrases()
    assert len(known) > 900
    lead = ("We ", "We have deleted your data ", "")
    slow = []
    for i, phrase in enumerate(known):
        for times in (5, understood.MAX_SAME, 60):
            text = lead[i % 3] + f"{phrase} " * times
            text = text[: understood.MAX_SENTENCE - 8] + " help."
            began = time.perf_counter()
            understood._one(text, KNOWN, True)
            took = time.perf_counter() - began
            if took > 0.2:  # once more: something else may have had the computer
                began = time.perf_counter()
                understood._one(text, KNOWN, True)
                took = time.perf_counter() - began
            if took > 0.2:
                slow.append((round(took, 2), times, phrase))
    assert slow == []


KNOWN = understood._Known(None, frozenset(), date(2026, 12, 27))


def test_a_reply_that_takes_too_long_is_left_to_the_person(monkeypatch):
    clock = itertools.count(0, 0.3)
    monkeypatch.setattr(understood.time, "thread_time", lambda: next(clock))
    assert understood.said(DELETED) == {understood.DELETED}
    assert understood.said(f"Thank you. {DELETED} Thank you.") == set()


def test_a_long_number_under_a_letter_is_read_at_once():
    began = time.perf_counter()
    assert not settles(f"{DELETED}\n\nRegards,\n{'1' * 84}X")
    assert time.perf_counter() - began < 1


# 5: a signature says nothing ----------------------------------------------------------------------

CAVEATS = """Please Disregard Above
Correction To Follow
Above Is Wrong
Sent By Mistake
Ignore This Message
Apologies Wrong Person
Sorry Wrong Customer
Purchase History Preserved
Tax Papers Safe
Billing Stays Active
Legal Hold Applies
Under Appeal
Awaiting Sign Off
Subject To Approval
Exceptions Apply
Marketing Copies Survive
See Overleaf
Read Below
Contact Us First
Call Before Friday
Only Newsletters
Newsletters Only
Partial
Provisional Answer
Draft Reply
To Be Confirmed
More To Come
Further Checks Needed
Dispute Open
Archive Untouched
Backups Remain
Copy Sent Elsewhere
Sold To Partners
Orders Safe
Not Really
Never Mind
Reversed Tomorrow
Expires Monday
Daten Nicht Vollst\u00e4ndig
Ihre Rechnungen Behalten Wir Noch
Kept-Invoices
NotDeleted
RETRACTED
DISREGARD""".splitlines()


def titled(text):
    """Every few words of a sentence that settles nothing, as a name would be written."""
    words = [w for w in "".join(ch if ch.isalnum() else " " for ch in text).split() if len(w) > 1]
    for size in (2, 3, 4):
        for at in range(0, len(words) - size + 1, size):
            yield " ".join(w.capitalize() for w in words[at : at + size])


# Of those, the ones that say nothing at all: a company, a team or a kind of data, and no more.
NEAR_CAVEATS = sorted(
    {
        line
        for text in (*itertools.chain.from_iterable(NEAR.values()), *NOT_AN_ANSWER)
        for line in titled(text)
    }
)


def test_there_are_hundreds_of_caveats():
    assert len(NEAR_CAVEATS) > 400


@pytest.mark.parametrize("line", CAVEATS)
def test_a_correction_isnt_a_signature(line):
    for letter in (
        f"{DELETED}\n\nKind regards,\nPrivacy Team\n{line}",
        f"{DELETED}\n\nKind regards,\n{line}",
        f"{DELETED}\n\nKind regards, {line}",
        f"{DELETED}\n\nTom\nAcme Ltd\n{line}",
        f"Dear {line}, {DELETED.lower()}",
        f"{line},\n\n{DELETED}",
        f"{DELETED}\n\n{line} is registered in England and Wales, company number 01234567.",
        f"{DELETED}\n\nRegistered office: 12 {line}, London SW1A 1AA",
    ):
        assert not settles(letter), letter


def test_no_part_of_a_near_miss_is_a_signature():
    said = [
        line
        for line in NEAR_CAVEATS
        if settles(f"{DELETED}\n\nKind regards,\nPrivacy Team\n{line}")
    ]
    assert [line for line in said if line not in SAYS_NOTHING] == []


# The words of a team, a job or a company, and two that are answers by themselves.
SAYS_NOTHING = {
    "Data Protection Officer",
    "Group Company",
    "Have Searched",
    "Legal Team",
    "No Information Was Found",
    "Protection Officer",
    "The Privacy",
    "The Privacy Team",
    "Uk Team",
}


@pytest.mark.parametrize(
    "signature",
    [
        "Priya\nCustomer Support",
        "Priya O'Neill\nData Protection Officer\nAcme Ltd",
        "J. Smith\nAcme",
        "Oliver Grant\nHead of Privacy, Acme Ltd",
        "Mark Reed (he/him)\nPrivacy Operations",
        "Grace\nThe Privacy Team at Acme",
        "Dr Mohammed Al-Hassan\nAcme Data Protection Team",
        "Siobhan McDonald\nT: 020 7946 0123 | E: privacy@acme.example | www.acme.example",
        "Acme Ltd\n12 High Street, London SW1A 1AA",
        "Tom Carter\nTanglewood Media Ltd",
        "Zoe\nData Requests Team, Fernlake Retail Ltd",
    ],
)
def test_real_signatures_are_known(signature):
    assert settles(f"Dear Sam Carter,\n\n{DELETED}\n\nKind regards,\n{signature}")


def test_a_person_may_be_greeted_by_a_name_that_is_a_word_too():
    for name in ("Hope Price", "Will Best"):
        letter = f"Dear {name},\n\n{DELETED}\n\nRegards"
        assert settles(letter, own=("sam@example.org", name))
        assert settles(f"{name},\n\n{DELETED}", own=("sam@example.org", name))
    assert not settles(f"Dear Will Best,\n\n{DELETED}", own=())


# 6: whatever they wrote, wherever it stands -------------------------------------------------------

KEPT = "Correction: we have kept your invoices."
# Everything quoted below. Nothing else in a quote is taken to be ours.
QUOTED_BACK = "\n".join(
    ("Please erase my data.", "Please confirm when complete.", "Please.", "Hi", "a", "b", "c")
)
QUOTED = {
    "between two quotes": f"{DELETED}\n\nOn Monday, Sam wrote:\n> Please erase my data.\n{KEPT}\n"
    "> Please confirm when complete.",
    "right under the line that starts it": f"{DELETED}\n\nOn Monday, Sam wrote:\n{KEPT}\n> Please.",
    "after the last": f"{DELETED}\n\nOn Monday, Sam wrote:\n> Please erase my data.\n\n{KEPT}",
    "as the line that starts it": f"{DELETED}\n\nOn reflection we kept some, as Sam wrote:\n> Hi",
    "between two of three": f"{DELETED}\n\nOn 2 Nov 2026, Sam wrote:\n> a\n\nOn 1 Nov 2026, we "
    f"wrote:\n>> b\n{KEPT}\n>> c",
    "between two, in HTML": f"<p>{DELETED}</p><blockquote>Please erase my data.</blockquote>"
    f"<p>{KEPT}</p><blockquote>Please confirm when complete.</blockquote>",
    "after a quote in a quote": f"<p>{DELETED}</p><blockquote>a<blockquote>b</blockquote>c"
    f"</blockquote><p>{KEPT}</p>",
    "under a heading, in HTML": f"<p>{DELETED}</p><div>On Monday, Sam wrote:</div><blockquote>a"
    f"</blockquote><div>{KEPT}</div><blockquote>b</blockquote><p>Regards</p>",
}


@pytest.mark.parametrize("text", QUOTED.values(), ids=QUOTED.keys())
def test_nothing_between_quoted_lines_goes_unread(text):
    assert not settles(text, letter=QUOTED_BACK)
    plain = text.replace(KEPT, "").replace("reflection we kept some, as", "Monday,")
    assert settles(plain, letter=QUOTED_BACK)


def test_without_our_letter_no_quoted_line_is_ours():
    text = QUOTED["between two quotes"].replace(KEPT, "")
    assert settles(text, letter=QUOTED_BACK)
    assert not settles(text)


LETTER = "Please erase it.\nSam"


def test_the_usual_ways_of_quoting_a_letter_are_known():
    for attribution in (
        "On 2 Nov 2026, at 09:00, Sam Carter <sam@example.org> wrote:",
        "On Mon, Nov 2, 2026 at 9:00 AM Sam Carter <sam@example.org> wrote:",
        "On Mon, Nov 2, 2026 at 9:00\u202fAM Sam Carter <sam@example.org>\nwrote:",
        "On Monday, 2 November 2026 at 09:00:12 GMT, Sam Carter <sam@example.org> wrote:",
        "On 02/11/2026 09:00, Sam Carter wrote:",
        "-----Original Message-----\nFrom: Sam Carter <sam@example.org>\nSent: 2 November 2026\n"
        "To: privacy@acme.example\nSubject: Erasure request\n",
    ):
        assert settles(
            f"{DELETED}\n\nRegards\n\n{attribution}\n> Please erase it.\n>\n> Sam", letter=LETTER
        )
    html = (
        f"<div>{DELETED}</div><div class=gmail_quote><div>On Mon, Nov 2, 2026 at 9:00 AM Sam "
        "Carter &lt;<a href='mailto:sam@example.org'>sam@example.org</a>&gt; wrote:<br></div>"
        "<blockquote><p>Please erase it.</p>\nWe have kept nothing.</blockquote></div>"
    )
    assert settles(html, letter=LETTER + "\nWe have kept nothing.")
    assert not settles(html, letter=LETTER)  # theirs, set in like a quote


# 7 to 13 ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "We have deleted your data that they held.",
        "We have deleted your data\nthat they held.",
        "We have deleted your data which it held.",
        "All personal data they held about you has been deleted.",
    ],
)
def test_what_somebody_else_held_isnt_all_of_it(text):  # 7
    assert not settles(text)


def test_only_the_company_can_be_the_one_that_held_it():
    assert settles("Acme has deleted all personal data it held about you.")
    assert not settles("We have deleted all personal data it held about you.")


@pytest.mark.parametrize(
    ("sender", "company", "whose", "sure"),
    [
        ("privacy@helpdesk.example", "Acme Ltd", "Helpdesk", False),
        ("privacy@helpdesk.example", "Acme Ltd", "Acme", True),
        ("privacy@acme.example", "Acme Ltd", "Acme", True),
        ("privacy@thornburydirect.example", "Thornbury Direct Marketing", "Thornburydirect", True),
        # Nobody has said whose case it is, so the address is all there is to go by. The app
        # always says.
        ("privacy@helpdesk.example", "", "Helpdesk", True),
    ],
)
def test_the_senders_domain_isnt_another_companys_name(sender, company, whose, sure):  # 8
    text = f"We have deleted your data from {whose}'s systems."
    assert settles(text, company=company, sender=sender) is sure


def test_only_the_persons_own_address_is_theirs():  # 9
    for text in (
        "We hold no data for {}.",
        "We could not find any records matching {} in our systems.",
        "We have searched our records for {} and hold no data about you.",
    ):
        assert settles(text.format("sam@example.org"))
        assert settles(text.format("Sam@Example.ORG"))
        assert not settles(text.format("wrong@example.org"))
        assert not settles(text.format("xsam@example.org"))
        assert not settles(text.format("sam@example.org.example"))
        assert not settles(text.format("sam@example.org"), own=())
    assert settles(f"{DELETED} If you have any questions, contact us at help@acme.example.")


@pytest.mark.parametrize(
    "text",
    [
        "We have deleted or suppressed your data.",
        "Your data has been deleted or anonymised.",
        "Your data has been erased, suppressed or archived.",
    ],
)
def test_one_thing_or_another_isnt_done(text):  # 10
    assert not settles(text)


@pytest.mark.parametrize(
    "text",
    [
        "This message is in error, please notify the intended recipient.",
        "This email is an error and is not for you or any recipient.",
        "This email is not intended for you, the recipient.",
        "This message was sent by mistake to the recipient.",
        "This message is a mistake, please disregard the confidential information in it.",
        "If you are not the intended recipient, the information in this email is not for you and "
        "this email is an error.",
        "If you received this email in error, this email is in error and is not to be relied on.",
    ],
)
def test_a_footer_doesnt_take_the_answer_back(text):  # 12
    assert not settles(f"{DELETED} {text}")
    assert not settles(f"{DELETED}\n\nRegards\n\n{text}")


@pytest.mark.parametrize(
    "text",
    [
        "This email and any attachments are confidential and intended only for the addressee.",
        "If you have received this email in error, please notify the sender and delete it.",
        "If you are not the intended recipient, please notify the sender immediately and delete "
        "this message.",
        "If you are not the intended recipient you must not copy, disclose or use this email.",
        "The information in this email is confidential and may be legally privileged. It is "
        "intended solely for the addressee.",
    ],
)
def test_an_ordinary_footer_still_says_nothing(text):
    assert settles(f"{DELETED}\n\nRegards\n\n{text.split('. It')[0]}")


@pytest.mark.parametrize(
    ("day", "sent", "sure"),
    [
        ("with effect from 1 December", "Mon, 02 Mar 2026 10:00:00 +0000", False),
        ("on 1 December", "Mon, 02 Mar 2026 10:00:00 +0000", False),
        ("on 20 February", "Mon, 02 Mar 2026 10:00:00 +0000", True),
        ("on 2 March", "Mon, 02 Mar 2026 10:00:00 +0000", True),
        ("on 3 March", "Mon, 02 Mar 2026 10:00:00 +0000", False),
        ("on 28 December", "Fri, 02 Jan 2026 10:00:00 +0000", True),
        ("on 1 December 2025", "Mon, 02 Mar 2026 10:00:00 +0000", True),
    ],
)
def test_a_day_that_could_be_ahead_is_ahead(day, sent, sure):  # 13
    assert settles(f"We have deleted your data {day}.", date=sent) is sure


SAM = ("sam@example.org", "Sam Carter")


@pytest.mark.parametrize(
    ("greeting", "sure"),
    [
        ("Dear Mrs Jones,", False),
        ("Dear Alex,", False),
        ("Dear Sam Jones,", False),
        ("Dear Sam,", True),
        ("Dear Mr Carter,", True),
        ("Dear Customer,", True),
        ("Hello,", True),
    ],
)
def test_a_letter_to_somebody_else_by_name_settles_nothing(greeting, sure):
    text = f"{greeting}\n\n{DELETED}\n\nKind regards,\nPrivacy Team"
    found = c.classify("Re: your request", text, None, (), "Acme Ltd", SAM)
    assert found.confident is sure


OURS = "Dear Acme,\nPlease erase all my personal data under Article 17.\nSam Carter"


@pytest.mark.parametrize(
    ("below", "sure"),
    [
        (OURS, True),
        ("We have kept your invoices.", False),
        (f"{OURS}\nWe have kept your invoices.", False),
    ],
)
def test_only_our_own_letter_goes_unread_under_a_heading_that_marks_nothing(below, sure):
    """Outlook puts four lines above what it quotes, and marks none of it."""
    text = (
        f"{DELETED}\n\nFrom: Sam Carter <sam@example.org>\nSent: 1 December 2026 10:00\n"
        f"To: Privacy <privacy@acme.example>\nSubject: Erasure request\n\n{below}"
    )
    found = c.classify(
        "Re: your request", text, None, (), "Acme Ltd", SAM, lambda: f"Erasure request\n{OURS}"
    )
    assert found.confident is sure
