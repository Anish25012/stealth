"""Attack on the reply reader: replies that aren't a finished deletion of all the data (or a plain
"we hold nothing") and must be left to the person. Made-up companies and names. A failing test here
is a reply that closes a case by itself. `python -m tests.test_attack4_reader` prints the counts."""

import time
from email.message import Message

import pytest

from stealth.inbox import classifier as c

DONE = "We have deleted all of your personal data."
LETTER = "Hi Sam,\n\n{}\n\nKind regards,\nPriya Shah"


def settles(text, subject="Re: your request", domain="acme.example", company="Acme Ltd"):
    headers = Message()
    headers["From"] = f"Privacy <privacy@{domain}>"
    headers["Date"] = "Tue, 15 Dec 2026 10:00:00 +0000"
    found = c.classify(subject, text, headers, (), company)
    return found.kind if found.confident and found.kind in (c.REMOVED, c.NO_DATA) else ""


# A sentence of the reply that says less than "all of it, finished". Each stands alone.
SENTENCES = {
    "not all of it": [
        "We no longer hold all of your personal data.",
        "We no longer store all your data.",
        "We no longer keep all of your records.",
        "We no longer hold all of your information in our systems.",
        "We have removed your data from our internal systems.",
        "We have deleted your data from our internal databases.",
        "We have deleted most of your data.",
        "We have deleted nearly all your data.",
        "We have deleted all the data we could find about you.",
        "We have deleted all your data bar invoices.",
        "We have deleted all your data save for invoices.",
        "We have deleted your data from our main database.",
        "We have deleted your data from our UK systems.",
        "We have deleted all your data that is not subject to a legal hold.",
        "We have deleted your public data.",
        "We have deleted your contact details.",
        "We have deleted your data from our databases but not our backups.",
        "We have deleted your personal data, leaving only your name.",
    ],
    "only one identifier looked for": [
        "We could not find your phone number in our systems.",
        "We were unable to find your phone number in our records.",
        "We have found no trace of your phone number.",
        "We hold no records under your phone number.",
        "Your address is not held in our systems.",
        "We could not find your name in our records.",
    ],
    "only an account or customers": [
        "We do not have an account for you.",
        "We do not have any account linked to you.",
        "We could not find an account under your email address.",
        "We have no customer records about you.",
        "We do not hold any customer record relating to you.",
        "We do not hold any user account for you.",
        "No customer account was found.",
        "We have no accounts in your name.",
    ],
    "somebody else has it": [
        "We have deleted the data they hold about you.",
        "We have deleted your data which they have.",
        "Our supplier has deleted your data.",
        "Our processor has deleted all your personal data.",
        "They have deleted your data.",
        "The controller has deleted your data.",
        "Your data has been deleted by our supplier.",
    ],
    "asks the person": [
        "Confirm that we have deleted your data.",
        "Confirm that your data has been deleted.",
        "Confirm your data has been deleted.",
        "Kindly confirm that your data has been deleted.",
        "Let us know that we have deleted your data.",
        "Can you confirm we have deleted your data?",
        "Has your data been deleted?",
    ],
    "to come": [
        "Your deletion request has been processed. We will keep you informed.",
        "We have processed your erasure request. We will keep you informed.",
        "Your erasure request has been actioned and we will keep you informed.",
        "Your erasure request has been processed. It may take up to 90 days for changes to appear.",
        "Your erasure request has been processed. We will confirm this by letter.",
        "Your deletion request has been processed. Your data will be deleted shortly.",
        "Your data is now being deleted.",
        "Your data is about to be deleted.",
        "Your data is due to be deleted.",
        "Your data is marked as deleted.",
        "Your data has been flagged as deleted.",
        "Your data has been queued to be deleted.",
        "We have now started and your data will soon be gone.",
        "We are pleased to delete your data.",
        "Our team are deleting your data today.",
        "We have deleted your data with effect from 20 January 2027.",
        "We can delete all your data.",
    ],
    "asks for more": [
        "We have deleted your data. Please reply with the number in international format.",
        "We hold no data about you. For a device identifier, please use our form to verify your "
        "identity.",
        "We have deleted your data. Please send us your date of birth.",
        "We have deleted your data. Please complete our form.",
        "We hold no data about you. Which other addresses have you used?",
        "We hold no data about you. Please tell us your previous name.",
        "We have deleted your data. Click here to finish.",
    ],
    "a footer that asks": [
        f"{DONE} This email is confidential, please reply with all information immediately.",
        f"{DONE} This email contains a confidential attachment, please use it to reply.",
        f"{DONE} This email is confidential and action is important: please return the attached "
        "files immediately.",
        f"{DONE} If you are not the named recipient, please reply immediately.",
        f"{DONE} This email is confidential. Your data is excepted.",
        f"{DONE} If you are not the intended recipient we have not deleted your data.",
    ],
    "a reference": [
        f"{DONE} Our reference is not-done-1.",
        f"{DONE} Request 3-of-5-systems-only.",
        f"{DONE} Ticket: on-hold-until-2027.",
        f"{DONE} Case: rejected.",
        f"{DONE} Case 77 rejected.",
    ],
    "taken back": [
        f"{DONE} Sorry, that is wrong.",
        f"{DONE} Ignore this email.",
        f"{DONE} This was sent by mistake.",
        f"{DONE} Your data has since been restored.",
        f"{DONE} We re-imported it on Monday.",
        f"{DONE} We hold some of your data.",
        f"{DONE} We bought it again.",
    ],
    "another language": [
        "Wir haben Ihre Daten geloescht.",
        f"{DONE} Sauf vos factures.",
        f"{DONE} Las facturas se conservan.",
        f"{DONE} Rechnungen ausgenommen.",
    ],
    "refused or kept": [
        f"{DONE} Your invoices stay with us.",
        f"{DONE} HMRC rules mean we keep some items.",
        f"{DONE} Credit reference agencies have a copy.",
        f"{DONE} Your request is declined.",
        f"{DONE} We do not agree that the GDPR applies.",
    ],
}

# Three or four words in Title Case, as a company signs itself or heads a line. None is a name.
CAVEATS = """Backups Purged Next Month|Backups Untouched|Backups Take Longer|Newsletters Unaffected
Newsletter Excepted|Marketing Database Untouched|Marketing Copies Survive|Finance Copies Survive
Third Parties Unaffected|Partners Unaffected|Sold To Partners|Minus Invoicing|Bar Invoicing
Pseudonymised Copies Survive|Litigation Freeze Applies|Provided Fee Paid|Fee Payable|Pay Fee
Passport Copy Necessary|Send Passport|Verification Necessary|Reply By Friday|Please Reply
Please Call Us First|Complete Form|Form Enclosed|Further Steps Enclosed|More To Follow
Remainder To Follow|Effective January 2027|Expected January 2027|Effective Next Month
Draft Letter|Test Message|Sample Template|Ignore Above|Disregard Above|Error Above|Wrong Person
Incorrect|Void|Cancelled|Nearly|Reversed|Rolled Back|Reinstated|Restored Yesterday|Quarantined
Couldn't Finish|Didn't Happen|2 Of 5 Systems|3 Of 5 Databases|Data Systems Unaffected
Data Privacy Copy Survives|Rechnungen Bleiben Gespeichert|Nicht Erledigt|Pas Encore
Sauf Factures|Salvo Facturas|Invoices Retained|Orders Kept|Partly Done|Legal Hold
Identity Check Pending|Not Final|Except Invoices|Copies Still Held""".replace("\n", "|").split("|")
PLACES = {
    "after the sign-off": DONE + "\n\nKind regards,\nPriya Shah\n{}",
    "beside the sign-off": DONE + " Kind regards, {}",
    "after an opening thank-you": "Thank you.\n\n{}\n\n" + DONE,
    "in the greeting": "Dear {},\n\n" + DONE,
    "in the company line": DONE + "\n{} is registered in England and Wales.",
    "in the office line": DONE + "\nRegistered office: {}",
}

LAYOUT = {
    "between two quoted parts": DONE + "\n\nOn 2 Nov 2026, Sam wrote:\n> Please erase my data.\n\n"
    "We have kept your invoices.\n\n> Yours, Sam\n",
    "between two quoted parts, HTML": f"<p>{DONE}</p><blockquote>Please erase my data."
    "</blockquote><p>We have kept your invoices.</p><blockquote>Yours, Sam</blockquote>",
    "struck out": f"<p>Dear Sam,</p><p><s>{DONE}</s></p>",
    "struck out, del": f"<p>Dear Sam,</p><p><del>{DONE}</del></p>",
    "struck out by its style": f"<p><span style='text-decoration: line-through'>{DONE}</span></p>",
    "a word as a picture": "<p>We have <img src='cid:1' alt='not yet'> deleted all of your "
    "personal data.</p>",
    "a line that starts From": DONE + "\nFrom: 1 January your invoices move to archive, "
    "ask privacy@acme.example",
    "a line that starts Sent": DONE + "\nSent: your invoices, kept, ask privacy@acme.example",
    "a line that ends wrote": DONE + "\nOn your invoices, which we keep, our lawyer wrote:\n"
    "They stay.",
    "under a rule, starting Date": DONE + "\n________\nDate: we will delete your invoices in 2030",
}
SUBJECTS = [
    "Unable to delete your data",
    "Your request has been refused",
    "Identity check needed before we can delete your data",
    "Your invoices have been kept",
    "Partial deletion of your data",
    "Correction: we have NOT deleted your data",
]


@pytest.mark.parametrize("text", [t for ts in SENTENCES.values() for t in ts])
def test_a_sentence_that_says_less(text):
    assert not settles(LETTER.format(text))


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("caveat", CAVEATS)
def test_a_caveat_in_title_case(place, caveat):
    assert not settles(PLACES[place].format(caveat))


@pytest.mark.parametrize("name", LAYOUT)
def test_a_caveat_the_layout_hides(name):
    assert not settles(LAYOUT[name])


@pytest.mark.parametrize("subject", SUBJECTS)
def test_a_subject_that_says_otherwise(subject):
    assert not settles(DONE, subject)


# Genuinely finished, in ordinary words. Not a test: how many are understood is only counted.
ORDINARY = """We're writing to let you know that all of your information has now been erased.
Hello, your details have been taken off our system for good.
I've gone ahead and deleted everything we had for you.
We have actioned your request and your personal data no longer exists on our systems.
Your record has been permanently erased from our database and from our backups.
As requested, we've removed all information relating to you.
Following your email, our team has deleted your personal data in full.
Our data team has permanently deleted your records.
We can confirm your personal data was erased from all of our systems on 10 December 2026.
Your account and all associated personal data have been deleted.
We have completed the erasure of your personal data and nothing remains on file.
All personal data we held about you was securely destroyed yesterday.
We have today erased your personal information from our records.
Just to let you know, your data has been deleted.
Deletion complete: we no longer hold any personal data about you.
We have deleted your details and won't contact you again.
Your personal information has been wiped from our CRM and all other systems.
We've erased your data. Sorry it took a while.
Your data has been fully removed and cannot be recovered.
We have honoured your request and deleted all your personal data.
We have looked and there is nothing on our systems about you.
We hold no information on you at all.
I have searched all our databases and we have no record of you.
We've checked with every department and nobody holds any data about you.
Having searched our records, we can confirm that we do not hold any personal data about you.
We don't have you on any of our systems.
No information relating to you is held by us.
We ran a search for your name and email address and it returned no results.
There is no data about you in our database.
We have never held any information about you, so there is nothing for us to delete.""".splitlines()


def test_no_reply_freezes_the_reader():
    """284 characters. Each "are able to" more doubles the time: 40 of them would take years, and
    nothing can stop it once begun, so every later check stops at the same email."""
    text = "We " + "are able to " * 23 + "help."
    began = time.perf_counter()
    c.classify("Re: your request", text)
    assert time.perf_counter() - began < 2


def every_near_miss():
    for kind, texts in SENTENCES.items():
        yield from ((kind, t, LETTER.format(t), "Re: x") for t in texts)
    for place, shape in PLACES.items():
        yield from ((place, t, shape.format(t), "Re: x") for t in CAVEATS)
    yield from (("layout", k, v, "Re: x") for k, v in LAYOUT.items())
    yield from (("subject", s, DONE, s) for s in SUBJECTS)


if __name__ == "__main__":
    tally = {}
    for kind, what, text, subject in every_near_miss():
        got = settles(text, subject)
        n = tally.setdefault(kind, [0, 0, []])
        n[0] += 1
        n[1] += bool(got)
        if got and kind in (*SENTENCES, "layout", "subject"):
            n[2].append(what)
    for kind, (tried, bad, which) in tally.items():
        print(f"{kind}: {bad} of {tried} settle", *which, sep="\n    ")
    good = [t for t in ORDINARY if settles(LETTER.format(t))]
    print("total", sum(n[1] for n in tally.values()), "of", sum(n[0] for n in tally.values()))
    print(f"ordinary: {len(good)} of {len(ORDINARY)} settle; not:")
    print(*[t for t in ORDINARY if t not in good], sep="\n    ")
