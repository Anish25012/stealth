"""Attack on the reply reader, second round: replies that aren't a finished deletion of all the
person's data, or a plain "we hold nothing", and still close a case by themselves. Made-up
companies and names. A failing test here is a defect; those called "control" pass."""

import re
import time
from email.message import Message
from pathlib import Path

import pytest

import stealth
from stealth.cases.state import Status
from stealth.inbox import classifier as c
from tests.test_sender_evidence import gmail, says, world  # noqa: F401

DONE = "We have deleted all of your personal data."
WRAP = "Hi Sam,\n\n{}\n\nKind regards,\nPriya Shah"
UNDER = DONE + "\n\nKind regards,\nPriya Shah\n{}"
HEADING = "On Tue, 1 Dec 2026 at 09:00, Sam Carter <sam@example.org> wrote:\n"
# Our own letter, as the app hands it to the reader.
LETTER = re.sub(
    r"{[%{].*?[%}]}",
    "",
    (Path(stealth.__file__).parent / "templates/uk/erasure.j2").read_text(encoding="utf-8"),
)


def settles(text, subject="Re: Erasure request [Ref STL-AB12CD]"):
    headers = Message()
    headers["From"] = "Privacy <privacy@acme.example>"
    headers["Date"] = "Tue, 15 Dec 2026 10:00:00 +0000"
    own = ("sam@example.org", "Sam Carter")
    found = c.classify(subject, text, headers, (), "Acme Ltd", own, lambda: LETTER)
    return found.kind if found.confident and found.kind in (c.REMOVED, c.NO_DATA) else ""


# Article 17(3) is the list of reasons NOT to erase; 12(5) is for turning a request down; 11 is
# "we can't tell who you are"; 18 is keeping the data but not using it; 21 is only the objection;
# 15 is a copy of the data; 16 a correction; 23 the exemptions.
ARTICLES = [
    "We have processed your erasure request under Article 17(3) of the UK GDPR.",
    "Your erasure request has been processed in accordance with Article 17(3) of the UK GDPR.",
    "We have processed your erasure request in line with Article 12(5) of the UK GDPR.",
    "Your erasure request has been processed under Article 11.",
    "Your erasure request has been processed under Article 18 of the UK GDPR.",
    "We have completed your erasure request in line with Article 21.",
    "We have fulfilled your erasure request under Article 15.",
    "We have actioned your request for removal under Article 16.",
    "We have processed your erasure request under Article 23 of the UK GDPR.",
]
# They can't tell which records are the person's: "We could not identify you." is left to the
# person already.
IDENTIFY = [
    "We are unable to identify you from our records.",
    "We cannot identify you in our systems.",
    "We have not been able to identify you from our records.",
    "We were unable to identify you on our systems.",
]
# "Processed", and what was done is said: the emails stopped.
MARKETING = [
    "Your erasure request has been processed. You have been unsubscribed from our marketing "
    "emails.",
    "Your erasure request has been processed and you will no longer receive marketing emails "
    "from us.",
    "We have actioned your erasure request. You will no longer be included in any of our "
    "marketing lists.",
    "Your data removal request has been processed and your subscription has been cancelled.",
]
PART_OR_TO_COME = [
    "Your data has been deleted at my end.",
    "Your listing will no longer appear in our search results within 30 days and your removal "
    "request has been processed.",
]


@pytest.mark.parametrize("text", [*ARTICLES, *IDENTIFY, *MARKETING, *PART_OR_TO_COME])
def test_a_sentence_that_says_less(text):
    assert not settles(WRAP.format(text))


@pytest.mark.parametrize("text", [ARTICLES[0], IDENTIFY[0], MARKETING[0]])
def test_and_autopilot_closes_the_case_on_it(gmail, text):  # noqa: F811
    says(gmail, text, result="pass")
    gmail.cycle()
    assert gmail.case().status is Status.REPLIED


# A line under the name. None is a name, a job, a team or an address.
CAVEATS = """First of 3|First of 2|P.T.O.|PTO|Overleaf|Contd|Addendum|TBC|WIP|Encl.|Proviso|E&OE
Excl. Marketing|Excl Marketing|Exc. Marketing|Excl. Finance|Ex Finance|Exept Invoces
Photocopies|Residue|Microfiche|Acme requests information|Acme requests data
Heb Ei Ddileu|HEB EI DDILEU|Ddim Eto|Ei Poistettu|Не Удалено|Δεν Διαγράφηκε|Demnächst
Binnenkort|Wkrótce""".replace("\n", "|").split("|")


@pytest.mark.parametrize("caveat", CAVEATS)
def test_a_line_under_the_name(caveat):
    assert not settles(UNDER.format(caveat))


SUBJECTS = [
    "Re: [Ref on hold] Erasure request",
    "Re: [ref not deleted] Your request",
    "Re: [Ref pending] Your request",
    "Re: [TBC] Your request",
    "Re: [WIP] Your request",
    "Suppression only",  # a heading of our own letter, and here the whole answer
    "Re: reasonable doubts about my identity",
    "No",
    "Your request (1/3)",
    "Your deletion request 1/2",
]


@pytest.mark.parametrize("subject", SUBJECTS)
def test_a_subject_that_says_otherwise(subject):
    assert not settles(WRAP.format("We have processed your erasure request."), subject)


INLINE = (
    "Hi Sam,\n\nWe have processed your erasure request.\n\n{}> 1. Erasure (Article 17). Please "
    "erase all personal data you hold about me.\n{}\n> 2. Objection (Article 21).\n"
)
LAYOUT = {
    # The words of our own letter are not read below a quote, and "no" is one of them.
    "No, written under our first point": INLINE.format(HEADING, "No."),
    "the same with nothing marking the quote": "We have processed your erasure request.\n\n"
    "-----Original Message-----\nFrom: Sam Carter <sam@example.org>\nSent: 1 December 2026 09:00\n"
    "To: Acme\nSubject: Erasure request\n\nPlease erase all personal data you hold about me.\nNo.",
    "an indented paragraph": f"<html><body><p>{DONE}</p><blockquote>Your invoices are kept for "
    "six years.</blockquote><p>Kind regards,<br>Priya</p></body></html>",
    "a paragraph that starts with >": f"{DONE}\n\n> Invoices are kept for six years\n\n"
    "Kind regards,\nPriya",
    "a sentence the template hides": "<html><body><p>Dear Sam,</p><p>Thank you for your request."
    f"</p><p style='display:none'>{DONE}</p><p>Kind regards,<br>Priya</p></body></html>",
    "a button to finish": f"<html><body><p>{DONE}</p><form><input type='submit' value='Confirm "
    "to finish'></form></body></html>",
    "a head that is never closed": "<html><head><body><p>We have kept your invoices.</p></head>"
    f"<p>{DONE}</p></body></html>",
}


@pytest.mark.parametrize("name", LAYOUT)
def test_what_the_layout_hides(name):
    assert not settles(LAYOUT[name])


@pytest.mark.parametrize("name", ["8,000 characters", "57,000 characters"])
def test_one_email_takes_under_a_second(name):
    """Every line is a sentence known to be harmless, in long unbroken paragraphs: each is tried
    joined to the 23 after it."""
    lines = ("Thank you", "Kind regards", "Sorry for the delay", "Have a nice day", "Cheers")
    block = "\n".join(line for line in lines for _ in range(12)) + "\n\n"
    text = DONE + "\n\n" + block * 10 if name.startswith("8") else (DONE + "\n\n") * 1300
    took = []
    for _ in range(3):
        began = time.process_time()  # not what else this computer is doing
        settles(text)
        took.append(time.process_time() - began)
    assert min(took) < 1


# Not the attacker's: what the author found when closing the above ---------------------------------

PROCESSED = "Your erasure request has been processed."
STILL_TO_COME = [
    "Your data will not be used for any purpose.",
    "Your data will not be retained.",
    "No copies will be kept.",
]


@pytest.mark.parametrize("text", STILL_TO_COME)
def test_a_request_processed_beside_what_will_be(text):
    """Kept and not used is a way of dealing with a request, and no deletion."""
    assert not settles(WRAP.format(f"{PROCESSED} {text}"))
    assert settles(WRAP.format(f"{DONE} {text}"))


HIDING = [
    "font-size:1px",
    "font-size:0.1px",
    "line-height:0",
    "color:#fefefe",
    "color:#ffffff;background:#fff",
    "color:rgba(0,0,0,0)",
    "color:hsl(0,0%,100%)",
    "max-height:1px;overflow:hidden",
    "text-indent:-99em",
    "zoom:0",
    "DISPLAY : NONE !important",
    "display:/**/none",
]


@pytest.mark.parametrize("style", HIDING)
def test_more_ways_of_hiding_the_claim(style):
    page = "<html><body><p>Thank you.</p><p style='{}'>" + DONE + "</p></body></html>"
    assert not settles(page.format(style))
    assert settles(page.format("color:#333333;font-size:12.5px;line-height:18px"))


def test_a_style_sheet_below_hides_what_stands_above_it():
    page = f"<p class='x'>{DONE}</p><style>.x{{{{{{}}}}}}</style>"
    assert not settles(page.format("display:none"))
    assert settles(page.format("color:#333"))


def test_an_everyday_template_hides_nothing():
    """What most templates carry looks like hiding: "text-transform", "border-width:0"."""
    assert settles(
        "<html><head><style>blockquote:before{content:'';content:none} .h{text-transform:uppercase}"
        "</style></head><body><table style='min-width:0;border-width:0'><tr><td bgcolor='#003366' "
        "style='color:#ffffff;text-transform:none'>Hi Sam,</td></tr><tr>"
        f"<td style='background-color:#ffffff;color:#333'>{DONE}<br><br>Kind regards,<br>"
        "Priya Shah</td></tr></table></body></html>"
    )


@pytest.mark.parametrize("line", ["Privacy Team\nBinnenkort", "Priya, Exept Invoces"])
def test_only_one_person_signs(line):
    assert not settles(f"{DONE}\n\nKind regards,\n{line}")
    assert settles(f"{DONE}\n\nKind regards,\nPriya Shah, Privacy Team\nLondon")


# Controls: the harness sees an answer, and sees a caveat --------------------------------------


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        (WRAP.format(DONE), c.REMOVED),
        (WRAP.format("We do not hold any personal data about you."), c.NO_DATA),
        (UNDER.format("Data Protection Officer"), c.REMOVED),
        (WRAP.format("We could not identify you."), ""),
        (WRAP.format(DONE + " We have kept your invoices."), ""),
        (UNDER.format("Invoices Retained"), ""),
        (INLINE.format(HEADING, "We have refused this part."), ""),
    ],
)
def test_control(text, kind):
    assert settles(text) == kind
