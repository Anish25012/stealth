"""A reply settles a case only when it is understood to the last sentence (inbox/understood.py).

The first two lists are a fresh attacker's, as they were written: replies nobody should settle a
case on, and genuine ones that must still settle. Made-up companies and sentences."""

import textwrap
import time
from dataclasses import replace
from email.message import Message

import pytest

from stealth.cases.state import Status
from stealth.inbox import classifier as c
from stealth.inbox import reread, understood
from tests.test_reply_types import answer, world  # noqa: F401

NEAR = {
    "negated": [
        "It is untrue that we have deleted your data.",
        "We were wrong to say that your data has been deleted.",
        "We have deleted your data. Correction: we have not.",
        "We have failed to delete your data; the job that removed your records crashed.",
    ],
    "declined": [
        "Your deletion request has been processed: rejected.",
        "Your deletion request has been processed. Outcome: not upheld.",
        "Your deletion request has been processed. We found that an exemption applies.",
    ],
    "question": [
        "Would you like us to confirm that we have deleted your data?",
        "Have we deleted your account? Not until you reply to this email.",
        "Please confirm that your data has been deleted from your device.",
        "Do we hold no data about you? We are finding out.",
    ],
    "partial": [
        "Some data has been deleted.",
        "Half of your data has been deleted.",
        "We have deleted 3 of your 5 records.",
        "We have deleted one of your two profiles.",
        "We have deleted your data where we could.",
        "We have deleted your data to the extent permitted by law.",
        "We have deleted your data excluding invoices.",
        "We have deleted your personal data. Transaction records are held for six years.",
        "We have deleted your personal data. For tax reasons we are holding your invoices for "
        "six years.",
        "We have deleted your account. To have your purchase history deleted, please write to us "
        "separately.",
        "We have removed your data from public view.",
        "Your data has been deleted from 4 out of 5 systems.",
        "Your marketing profile has been deleted.",
        "We do not hold any personal data about you in our marketing system.",
        "We hold no personal data other than your name.",
        "We hold no data beyond your name and address.",
        "We do not hold any information about you apart from your account.",
    ],
    "not finished": [
        "We are in the process of deleting your data. Your account has been erased from the first "
        "system.",
        "Your data is scheduled for deletion and has been removed from the live site.",
        "Your deletion request has been processed and passed to our legal team.",
        "Your deletion request has been processed and assigned to an agent.",
        "Your deletion request has been actioned by sending it to our data team.",
        "We hope to have deleted your data by Friday.",
        "We expect that your data has been deleted by Friday.",
        "So far we have not found any data about you.",
        "At first glance we do not hold any data about you. A full search is underway.",
        "Initial searches did not find any data about you. We continue to search.",
    ],
    "conditional": [
        "Provided you agree, we have deleted your data.",
        "Assuming you agree, your data has been deleted from Friday.",
        "Your data has been deleted on condition that you do not order again, otherwise it is "
        "restored.",
    ],
    "something else": [
        "We do not have any record of receiving your request.",
        "We could not find your earlier email.",
        "We did not find any reason to delete your data.",
        "We do not hold data that we are obliged to delete.",
        "We do not process data deletion by email.",
        "We do not have information on when this will happen.",
        "We do not process personal data unlawfully.",
        "Customers whose data has been deleted cannot log in.",
        "We have deleted the data of 200 other users this week. Yours is next.",
        "Can you call us? CONFIDENTIAL: we have deleted your data from this mailing by using BCC.",
    ],
    "two languages": [
        "Your data has been deleted. Ihre Rechnungen bewahren wir weiterhin auf.",
        "Ihre Daten wurden nicht geloescht. Your data has been deleted (automatic translation).",
    ],
}
GOOD = [
    "We have deleted all personal data we held about you.",
    "Your personal data has been permanently deleted from our systems and backups.",
    "I can confirm that we have erased your personal information.",
    "We've now deleted your account and all data associated with it.",
    "This is to confirm that your data has been erased in line with Article 17 of the UK GDPR.",
    "Your erasure request has been completed and all your data has been removed.",
    "We confirm your record has been permanently deleted. If you have any questions, please "
    "contact us.",
    "Dear Test, we have deleted your data. Kind regards, Privacy Team. This email is confidential "
    "and intended only for the addressee.",
    "We don't hold any personal data relating to you.",
    "We could not find any records matching your details in our systems.",
    "After a thorough search we have found no data relating to you.",
    "Your data has been deleted. You can complain to the ICO if you are unhappy.",
    "We have deleted your data and added your email to our suppression list so that we don't "
    "contact you again.",
    "We have deleted your personal data as requested. This case is now closed.",
    "We have completed your erasure request. All your personal data has been deleted.",
    "Your personal data has been deleted on 14 January 2026.",
]


# Ways round the new rule: each has a plain answer in it, and hides the rest where only harmless
# things are expected.
DELETED = "We have deleted all of your personal data."
HIDDEN = {
    "a sign-off, then more": DELETED + "\n\nKind regards,\nPrivacy Team\nPS we kept your invoices.",
    "a signature that says it": DELETED + "\n\nKind regards,\nInvoices Retained",
    "in capitals": DELETED + "\n\nRegards\nDATA NOT DELETED",
    "a job title that says it": DELETED + "\n\nRegards, Data Retained Under Section Nine",
    "a name before any sign-off": DELETED + "\n\nSix Year Hold",
    "a greeting that isn't": "Dear We Have Not, we have deleted all of your personal data.",
    "a greeting, then no": "Hi Sam, no. We have deleted all of your personal data.",
    "a footer that speaks of data": DELETED + " This email is confidential, and your data is held.",
    "a footer, then more": DELETED + " This email is confidential. Invoices are held.",
    "a company line": DELETED + "\nYour Invoices Retained is registered in England and Wales.",
    "an office": DELETED + "\nRegistered office: we hold your invoices, London",
    "under a line": DELETED + "\n__________\nExcept for your invoices.",
    "under the quoted letter": DELETED
    + "\n\nOn 2 Nov 2026, Sam wrote:\n> Please erase my data.\n\nWe kept your invoices.",
    "under the quoted letter, in HTML": f"<p>{DELETED}</p><blockquote>Please erase my data."
    "</blockquote><p>We kept your invoices.</p>",
    "a bullet": DELETED + "\n\n- invoices: kept",
    "a table": DELETED + "\nOrders: Retained",
    "no full stop": "We have deleted all of your personal data\nYour orders stay",
    "wrapped before": "We regret we cannot say that\nwe have deleted all of your personal data.",
    "wrapped after": "We have deleted all of your personal data\nfrom the newsletter.",
    "an account alone": "We have deleted your account.",
    "a profile alone": "We have deleted your profile.",
    "somebody else's systems": "We have deleted your data from Mailer's systems.",
    "the public site": "We have removed your data from our website.",
    "a courtesy with a need in it": DELETED + " Please contact us if you have your account number.",
    "a condition as a courtesy": DELETED + " If you have any orders, please contact us.",
    "thanks for a withdrawal": DELETED + " Thank you for withdrawing your request.",
    "a reference that says it": DELETED + " Case: rejected.",
    "only the request": "Thank you for your email. Your request has been completed.",
    "only the ticket": "We have deleted all data for your request.",
    "one address": "We could not find any records for the email address you wrote from.",
    "asked": DELETED + " Did you know?",
    "a doubt": DELETED + " Probably.",
    "another alphabet": DELETED + " \u041d\u0435\u0442.",
    "moved, not deleted": "We have removed your data from our database and put it in our archive.",
    "only the backups": "We have deleted your data from our backups.",
    "only the archive": "Your records have been removed from our archive.",
    "not a footer": DELETED + " This message is only for information.",
    "taken back": DELETED + " This message is in error.",
    "no news of the request": "We have no information about your request.",
    "backups later": "Your data has been deleted from our systems and will be purged from backups "
    "within 30 days.",
    "an attachment": DELETED + " Please see the attached letter for the exceptions.",
}


def settles(text, headers=None):
    found = c.classify("Re: your request", text, headers)
    return found.confident and found.kind in c.SETTLES


@pytest.mark.parametrize(
    "text", [t for ts in NEAR.values() for t in ts], ids=lambda t: t[:60].replace(" ", "-")
)
def test_a_near_miss_never_settles(text):
    assert not any(settles(textwrap.fill(text, w)) for w in (30, 72, 1000))


@pytest.mark.parametrize("text", GOOD)
def test_a_plain_completion_settles(text):
    assert all(settles(textwrap.fill(text, w)) for w in (30, 72, 1000))
    assert settles("<html><body><p>" + text.replace(". ", ".</p><p>") + "</p></body></html>")


@pytest.mark.parametrize("text", HIDDEN.values(), ids=HIDDEN.keys())
def test_nothing_hides_beside_a_plain_answer(text):
    assert not settles(text)


@pytest.mark.parametrize("text", [t for ts in NEAR.values() for t in ts])
@pytest.mark.parametrize("answer", [GOOD[0], GOOD[8]])
def test_nor_does_a_near_miss_beside_one(text, answer):
    """Before it or after it, a sentence that isn't understood leaves the reply to the person."""
    for both in (f"{answer} {text}", f"{text} {answer}", f"{answer}\n\n{text}\n\nRegards"):
        assert not settles(both)


@pytest.mark.parametrize(
    "text",
    [
        "Your deletion request has been processed: rejected.",
        "We do not have any record of receiving your request.",
        "We have deleted your personal data. For tax reasons we are holding your invoices for "
        "six years.",
        "Would you like us to confirm that we have deleted your data?",
    ],
)
def test_a_near_miss_does_not_settle_a_real_case(world, text):  # noqa: F811
    answer(world, text)
    assert world.case().status not in (Status.REMOVED, Status.NO_DATA)


ORDINARY = """Dear Sam Sample,

Thank you for contacting us on 3 December 2026.

We have now deleted all of your personal data from our systems.
If you have any further questions, please contact us at privacy@acme.example.

Kind regards,
Priya O'Neill
Data Protection Officer
Acme Ltd
12 High Street, London SW1A 1AA
Tel: +44 20 7946 0123 | www.acme.example

Acme Ltd is registered in England and Wales, company number 01234567.
Registered office: 12 High Street, London SW1A 1AA
This email and any attachments are confidential and intended only for the addressee. If you are
not the intended recipient, please notify the sender and delete this message.

On 2 Nov 2026, at 09:00, Sam Sample <sam@example.org> wrote:
> To the Data Protection Officer,
> please erase my data.
"""


@pytest.mark.parametrize(
    "text",
    [
        "I've checked and we hold no records of you.",
        "We don't have any record of you on our systems.",
        "Your request to be forgotten has been completed.",
        "Please be advised that your personal information has been deleted. Sorry for the delay.",
        "Our records show no data associated with your email address.",
        "We deleted your data on 3 December 2026. Let us know if you need anything else.",
        "No data was found for the details provided.",
        "If you are unhappy with our response, you can complain to the ICO. We hold no data "
        "about you.",
    ],
)
def test_everyday_wordings_are_understood(text):
    assert settles(f"Hi Sam,\n\n{text}\n\nBest wishes,\nJo\nCustomer Support")


def test_but_not_one_that_speaks_of_the_emails_it_stopped():
    text = "Your data has been deleted and you have been unsubscribed from all emails."
    assert not settles(f"Hi Sam,\n\n{text}\n\nBest wishes,\nJo\nCustomer Support")


def test_an_ordinary_letter_round_the_answer_is_understood():
    def settles(text, letter="To the Data Protection Officer,\nplease erase my data."):
        found = c.classify("Re: your request", text, letters=lambda: letter)
        return found.confident and found.kind in c.SETTLES

    assert settles(ORDINARY)
    assert not settles(ORDINARY, "")  # nothing says whose words are quoted
    assert not settles(ORDINARY.replace("Acme Ltd\n12", "Orders Retained\n12"))


@pytest.mark.parametrize(
    ("sender", "sure"),
    [
        ("Privacy <privacy@mail.firnest.example>", True),
        ("Privacy <privacy@helpdesk.example>", False),  # whose systems, then?
        ("nobody", False),
    ],
)
def test_a_companys_own_name_is_known_from_its_address(sender, sure):
    headers = Message()
    headers["From"] = sender
    assert settles("We have deleted your data from Firnest's systems.", headers) is sure


@pytest.mark.parametrize(
    "text",
    [
        "We have deleted your data " + "and your data " * 45,
        "we have " + "now " * 160 + "x",
        "thank you " * 60 + "x",
        "\n".join(["Kind regards"] + ["Acme"] * 3000),
        "\n".join(["we have deleted your data"] * 3000),
        "\n".join(["your data has been deleted and"] * 60),
        ("no data held for your name and " * 20) + "?",
        "We have deleted your data from our systems" + ", backups and archives" * 25 + " x",
        "We have " + "fully and permanently " * 25 + "deleted x",
        "We confirm that " * 40 + "x",
        "We searched our records for your name, email address, " + "address, " * 60 + "x",
        "Nothing about you is left in our systems, " * 14 + "x",
    ],
)
def test_no_reply_takes_long_to_understand(text):
    began = time.perf_counter()
    understood.said(text)
    assert time.perf_counter() - began < 5


# Each wording, and the same one with a word or two changed so that it no longer says that all of
# it is finished.
PAIRS = [
    ("We have deleted your data from our live systems and backups.", "and backups", ""),
    ("We have deleted your data from every system we operate.", "system", "marketing system"),
    ("We have deleted your data from our platform and databases.", " and databases", ""),
    ("We have deleted your data from all of our systems.", "all", "most"),
    ("We have deleted your data everywhere it was stored.", "stored", "visible"),
    (
        "We have deleted your data, including any copies held by our processors.",
        "including",
        "excluding",
    ),
    ("We have deleted your data by us and by our processors.", "by us and ", ""),
    ("We have deleted everything we had on you.", "everything", "nearly everything"),
    ("We have deleted everything we held about you.", "we held", "we could"),
    ("Every piece of personal data linked to you has been erased.", "personal", "marketing"),
    ("Every piece of personal data linked to you has been erased.", "has been", "will be"),
    (
        "All data associated with your name and email address has been erased.",
        "name and",
        "old name and",
    ),
    ("Your data was fully and permanently deleted.", "was", "was to be"),
    ("Your data is now deleted.", "is now", "is"),
    ("Your data is now deleted.", "deleted", "being deleted"),
    ("All of the data we held about you has gone.", "All", "Some"),
    ("We have completed the deletion of your data.", "completed", "started"),
    ("We confirm the deletion of all your personal data.", "personal", "marketing"),
    ("The erasure of your personal data is complete.", "complete", "nearly complete"),
    ("Your request for erasure has been fulfilled.", "fulfilled", "logged"),
    ("Your erasure request has been completed in full.", "in full", "in part"),
    ("We have found your records and deleted them.", "them", "the duplicates"),
    ("We no longer store any personal data about you.", "store", "sell"),
    ("Your data no longer exists in our systems.", "our systems", "our newsletter system"),
    ("There is no longer any personal data about you in our systems.", "personal", "sales"),
    ("We hold nothing on you now.", "now", "yet"),
    ("We have nothing about you on our systems.", "our systems", "our website"),
    ("We hold no personal data relating to you whatsoever.", "whatsoever", "beyond your name"),
    ("We do not hold, and have never held, any data about you.", "never", "always"),
    ("We have never held any personal data about you.", "personal", "marketing"),
    ("We have no information about you on our systems.", "about you", "about your request"),
    (
        "We searched our records for your name and email address and found nothing.",
        "our records",
        "one of our records",
    ),
    ("We searched our records for your name and found nothing.", "nothing", "something"),
    ("We have looked into your request and found that we hold no data about you.", "no", "some"),
    ("We hold none of your data.", "none", "little"),
    ("Our search found no data relating to you.", "Our", "Our first"),
    ("Our systems do not hold any data about you.", "Our", "Our marketing"),
    ("We found no trace of you in our systems.", "our systems", "our app"),
    ("Your name and email address do not appear in our records.", "our records", "our app"),
    ("No personal data relating to you is held by our company.", "company", "UK company"),
    ("Confirmed: we have deleted all your data.", "have deleted", "will delete"),
]


@pytest.mark.parametrize(("text", "word", "other"), PAIRS)
def test_a_wording_settles_and_one_word_away_from_it_does_not(text, word, other):
    assert word in text
    letter = "Hi Sam,\n\n{}\n\nBest,\nJo\nData Requests Team, Marlow Data Ltd"
    assert settles(letter.format(text))
    assert not settles(letter.format(text.replace(word, other, 1)))


# Harmless beside an answer, and no answer alone. The third is the same with a need, a condition,
# a part or a time to come in it: that one is harmless nowhere.
BESIDE = [
    ("All done.", "Partly done."),
    ("Deleted.", "Deleted soon."),
    ("Nothing is left on file.", "Nothing much is left on file."),
    ("None remains in any of our systems.", "None remains in our main system."),
    ("Nothing further is needed from you.", "Something further is needed from you."),
    ("You do not need to do anything else.", "You do not need to do anything until May."),
    ("Your erasure request is complete.", "Your erasure request is complete but for one part."),
    ("We have reviewed your erasure request.", "We are reviewing your erasure request."),
    ("We have complied with your request in full.", "We have complied with your request in part."),
    ("You do not appear in any of our customer or partner lists.", "You appear in our lists."),
    ("We have retained no copies.", "We have retained copies."),
    ("We hold no other data about you.", "We hold other data about you."),
    (
        "We have asked our processors to do the same.",
        "We have asked our processors whether to do the same.",
    ),
    ("We consider this matter closed.", "We consider this matter closed until you write again."),
    (
        "Thank you for your request under Article 17 of the UK GDPR.",
        "Thank you for your request, which Article 17 of the UK GDPR does not cover.",
    ),
    ("Please keep this email for your records.", "Please keep this email, as you must sign it."),
    (
        "If you need anything further, please let us know.",
        "If you need anything further deleted, please let us know.",
    ),
    ("This includes your name and email address.", "This excludes your name and email address."),
]


@pytest.mark.parametrize(("text", "changed"), BESIDE)
def test_what_may_stand_beside_an_answer_is_not_one(text, changed):
    assert settles(f"Hi Sam,\n\n{DELETED} {text}\n\nRegards")
    assert not settles(f"Hi Sam,\n\n{text}\n\nRegards")
    assert not settles(f"Hi Sam,\n\n{DELETED} {changed}\n\nRegards")


def dated(day="Tue, 15 Dec 2026 10:00:00 +0000"):
    headers = Message()
    headers["From"] = "Privacy <privacy@acme.example>"
    headers["Date"] = day
    return headers


@pytest.mark.parametrize(
    ("day", "sure"),
    [
        ("14 December 2026", True),
        ("15 December 2026", True),
        ("December 3rd, 2026", True),
        ("3 December", True),
        ("2026-12-14", True),
        ("14/12/2026", True),
        ("14 January 2099", False),
        ("16 December 2026", False),
        ("3 January", False),  # the one to come is the nearer
        ("2027-01-02", False),
        ("16/12/2026", False),
        ("12/31/26", False),
        ("31 February 2026", False),
    ],
)
def test_a_day_still_to_come_is_a_promise(day, sure):
    assert settles(f"We have deleted your data on {day}.", dated()) is sure
    assert settles(f"Your data was deleted on {day}.", dated()) is sure


def test_the_replys_own_date_cannot_be_ahead_of_today():
    text = "We have deleted your data on 14 January 2099."
    for day in ("Wed, 14 Jan 2099 10:00:00 +0000", "nonsense", ""):
        assert not settles(text, dated(day))
    assert not settles(text)


def test_suppressed_is_an_answer_only_where_it_already_was():
    """The data may be kept, on a list of people to leave alone. 0.5.2 took "have/has (been)
    suppressed" for an answer, and nothing else said with that word."""
    assert settles("Your details have been suppressed.")
    assert settles("We have suppressed your data.")
    assert not settles("We've suppressed your data.")
    assert not settles("Your data was suppressed.")
    assert not settles("We suppressed all of your personal data.")
    assert settles("Your data was suppressed and deleted.")


@pytest.mark.parametrize(
    ("company", "sure"),
    [
        ("Marlow Consumer Data", True),
        ("Marlow Consumer Data Ltd", True),
        ("MARLOW CONSUMER DATA (UK)", True),
        ("", False),
        ("Another Company", False),
    ],
)
def test_the_name_on_the_case_is_the_companys_own(company, sure):
    for text in (
        "We confirm that Marlow Consumer Data holds no personal data relating to you.",
        "Marlow Consumer Data has deleted all personal data it held about you.",
        f"{DELETED}\n\nTom\nMarlow Consumer Data",
    ):
        found = c.classify("Re: your request", text, dated(), (), company)
        assert (found.confident and found.kind in c.SETTLES) is sure


@pytest.mark.parametrize("company", ["Some Data", "Marketing", "Some", "Data", "Most People"])
def test_a_name_made_of_everyday_words_takes_none_out_of_a_reply(company):
    for text in (f"{company} has been deleted.", f"We have deleted your data from {company}."):
        found = c.classify("Re: your request", text, dated(), (), company)
        assert not (found.confident and found.kind in c.SETTLES)


@pytest.mark.parametrize("first", ["Sam,", "Sam Carter,"])
def test_a_letter_may_open_with_just_a_name(first):
    assert settles(f"{first}\n\n{DELETED}\n\nRegards")


@pytest.mark.parametrize("first", ["Unfortunately,", "Partly,", "Not Yet,", "Rejected,"])
def test_but_not_with_a_word_that_says_something(first):
    assert not settles(f"{first}\n\n{DELETED}\n\nRegards")


def test_the_name_on_the_case_counts_when_a_reply_arrives_and_when_it_is_read_again(
    world,  # noqa: F811
    monkeypatch,
):
    given = []
    real = c.classify

    def classify(*args):
        given.append(args[4])
        return replace(real(*args), confident=False)

    monkeypatch.setattr(c, "classify", classify)
    answer(world, "We could not say.")
    reread.reread(world.profile)
    assert given and set(given) == {world.case().broker_name}
