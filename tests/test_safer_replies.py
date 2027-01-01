"""0.5.4: a receipt is filed only if all of it is known to be harmless, "suppressed" is never
"deleted", and "only by a device ID" has a status of its own. Made-up companies only."""

import json
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock

import pytest

from stealth.cases import engine, waiting
from stealth.cases.state import TRANSITIONS, Status, all_cases, transition
from stealth.core.errors import InvalidTransitionError, StealthError
from stealth.inbox import classifier as c
from stealth.inbox import processor, reread, responses, understood
from stealth_app import insights, tasks, views
from tests.test_reply_types import (  # noqa: F401
    AD_ID,
    COMPANY,
    START,
    answer,
    filed_by_an_older_version,
    go_to,
    world,
)

SUBJECT = "Re: Erasure request [Ref STL-7E571234]"
RECEIVED = "We have received your request. "


def read(text, subject=SUBJECT, **more):
    return c.classify(subject, text, **more)


# Receipts ------------------------------------------------------------------------------------

DEMANDS = [
    "Enter your account number to proceed.",
    "Confirm your account number.",
    "Enter your PIN.",
    "Remit GBP 10 by bank transfer.",
    "Which account is yours?",
    "Reset your account credentials.",
    "Your date of birth, please.",
    "Awaiting your passport.",
    "Kindly furnish particulars.",
    "Bitte senden Sie uns Ihre Kundennummer.",
    "We await your signed form.",
    "Our fee is GBP 10.",
    "Processing begins once payment clears.",
    "We have already deleted your data.",
    "We hold nothing about you.",
    "Done.",
    "Please contact the app developer directly.",
    "Your request will be reviewed within one month once you confirm.",
    "We will respond within one month of receiving your passport.",
    "Your reference is send-your-id-2.",
    "Your request has been received under reference reply-with-your-dob-1.",
]


@pytest.mark.parametrize("demand", DEMANDS)
@pytest.mark.parametrize("where", ["after", "before", "line", "html", "subject"])
def test_nothing_unknown_is_ever_filed(demand, where):
    subject, text = SUBJECT, RECEIVED + demand
    if where == "before":
        text = f"{demand} {RECEIVED}"
    elif where == "line":
        text = f"Dear Sam,\n\n{RECEIVED}\n\nKind regards,\nThe Privacy Team\n\n{demand}"
    elif where == "html":
        text = f"{RECEIVED}\n<html><body><p>{RECEIVED}</p><p>{demand}</p></body></html>"
    elif where == "subject":
        subject, text = demand, RECEIVED
    assert not read(text, subject).needs_nothing


@pytest.mark.parametrize(
    "text",
    [
        "Dear Sam,\n\nWe have received your request.\n\nKind regards,\nThe Privacy Team",
        "We have received your request and will respond within one month.",
        "Your request has been received and our privacy team is reviewing it. We aim to respond "
        "within 30 days.",
        "We acknowledge receipt of your request. Your reference number is DSR-2026-00451.",
        "I am out of the office until Monday with limited access to email.",
    ],
)
def test_an_everyday_receipt_is_still_filed(text):
    assert read(text).needs_nothing


@pytest.mark.parametrize(
    ("hidden", "filed"),
    [
        ("", True),
        ("We have received your request.", True),
        ("Confirm your account number.", False),
        ("not", False),
    ],
)
@pytest.mark.parametrize(
    "where",
    [
        '<span style="display:none">{}</span>',
        "<!--[if mso]><p>{}</p><![endif]-->",
        '<div class="gone">{}</div>',
        "<p hidden>{}</p>",
    ],
)
def test_what_is_hidden_in_a_receipt_is_read_as_well(where, hidden, filed):
    page = (
        "<html><head><style>.gone{display:none}</style></head><body><p>We have received your "
        f"request.</p>{where.format(hidden)}<p>Kind regards,</p></body></html>"
    )
    assert read(page).needs_nothing is filed


@pytest.mark.parametrize(
    "extra",
    [
        '<textarea placeholder="Confirm your account number."></textarea>',
        '<input type="hidden" value="Confirm your account number.">',
        "<!--Confirm your account number.-->",
        '<img src="x" alt="Remit Funds">',
        "<style>p:after{content:'Confirm your account number.'}</style>",
        "<style>p:after{con/* */tent:'Confirm your account number.'}</style>",
        r"<style>p:after{con\74 ent:'Confirm your account number.'}</style>",
        '<p style="content:url(x)">We have received your request.</p>',
        '<p title="Confirm your account number.">We have received your request.</p>',
        "<button>Received</button>",
        '<img alt="Phone Us">',
        '<img alt="Email Us">',
        '<img alt="Send ID" alt="logo">',
        '<span title="Pay now" title=""></span>',
        '<meta name="description" content="Confirm your account number">',
        '<script type="text/plain">Send ID</script>',
    ],
)
def test_words_anywhere_in_a_page_are_read(extra):
    page = f"<html><p>We have received your request.</p>{extra}</html>"
    assert read(page.replace(extra, "")).needs_nothing
    assert not read(page).needs_nothing


@pytest.mark.parametrize(
    "subject",
    [
        "Erasure completed",
        "Case completed",
        "Confirmation of deletion",
        "Re: Your data deletion request: complete",
        "[send-your-id-2]",
        "[pay-10-now]",
        "Request received [pay-10-now]",
        "[ID-PLS-2]",
        "[ID-REQD-2]",
        "[PAGA-10]",
        "[PAGA-1000]",
        "CaseCompleted",
        "Erasurecompleted",
    ],
)
def test_a_subject_with_an_outcome_or_a_demand_is_no_receipt(subject):
    assert not read("We have received your request.", subject).needs_nothing


@pytest.mark.parametrize(
    "ending",
    [
        "Kind regards,\nRemit Funds",
        "Kind regards, Remit Funds",
        "Kind regards,\nPague Ahora",
        "Kind regards,\nEnvoyez Passeport",
        "Kind regards,\nThe Privacy Team\nRemit Funds",
        "Kind regards,\nRemit Funds Ltd",
        "Registered office: 1 Send Your Passport Road, London",
        "This email is confidential, please notify the sender immediately.",
        "Your request will be\nresolved.\n\nresolved.",
        "actioned.",
        "On Monday Remit Funds wrote:",
        "From: Remit Funds\nSent: Monday\nSubject: Case completed",
        "Please allow 90 days for a response.",
        "We will respond within 99 months.",
        "We will respond within two months.",
        "We will respond within 30 working days.",
    ],
)
def test_an_ending_that_may_be_a_demand_is_shown(ending):
    text = f"We have received your request.\n{ending}"
    assert not read(text, own_details=("Sam Carter", "sam@example.org")).needs_nothing


@pytest.mark.parametrize(
    "ending",
    [
        "Kind regards,\nThe Privacy Team",
        "Kind regards,\nData Protection Officer, Acme",
        "Thank you.\n\nThis email is confidential and intended only for the addressee.",
        "If you have received this email in error, please notify the sender immediately.",
    ],
)
def test_an_everyday_ending_is_no_reason_to_show_it(ending):
    assert read(f"We have received your request.\n\n{ending}", company="Acme").needs_nothing


def test_a_receipt_sent_as_plain_text_and_html_is_read_once():
    plain = "We have received your request.\n\nWe will respond within one month.\n"
    page = "".join(f"<p>{line}</p>" for line in plain.split("\n\n"))
    assert read(f"{plain}\n<html><body>{page * 2}</body></html>").needs_nothing


def test_a_receipt_is_no_answer_and_an_answer_is_no_receipt():
    assert understood.only_a_receipt("We have received your request.")
    assert not understood.only_a_receipt("We have deleted your data.")
    assert not understood.only_a_receipt("")
    assert not understood.said("We have received your request and will reply shortly.")


def test_a_receipt_filed_by_an_older_version_never_leads_to_a_complaint(
    world,  # noqa: F811
    monkeypatch,
):
    filed_by_an_older_version(world, monkeypatch, RECEIVED + "Confirm your account number.")
    go_to(START + timedelta(days=45))
    report = world.cycle()
    assert report.complaints == [] and report.to_read == ["acme Ltd"]
    assert world.case().status is Status.REPLIED
    world.cycle()
    assert world.case().status is Status.NEEDS_YOU
    assert len(world.bodies_to(COMPANY)) == 1


def test_a_plain_receipt_still_gets_a_complaint_when_they_never_answer(world):  # noqa: F811
    answer(world, "We have received your request and will respond within one month.")
    assert world.case().status is Status.SENT
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == ["acme Ltd"]


@pytest.mark.parametrize("how", ["the file is gone", "it can't be read"])
def test_a_filed_reply_that_cant_be_read_again_goes_to_the_person(
    world,  # noqa: F811
    monkeypatch,
    how,
):
    answer(world, "We have received your request.")
    if how == "the file is gone":
        row = world.profile.conn.execute("SELECT path FROM message WHERE kind = 'reply'").fetchone()
        (world.profile.folder / row["path"]).unlink()
    else:
        monkeypatch.setattr(reread, "_read", Mock(side_effect=ValueError))
    go_to(START + timedelta(days=45))
    report = world.cycle()
    assert report.complaints == [] and report.to_read == ["acme Ltd"]


def test_no_complaint_by_hand_goes_over_a_reply_filed_by_an_older_version(
    world,  # noqa: F811
    monkeypatch,
):
    """The button and the command line come here too, perhaps before the daily check has run."""
    filed_by_an_older_version(world, monkeypatch, RECEIVED + "Confirm your account number.")
    go_to(START + timedelta(days=45))
    with pytest.raises(engine.ComplaintNotDueError, match="may ask you for something"):
        engine.send_complaint(world.profile, world.case(), world.transport)
    assert world.case().status is Status.REPLIED
    assert len(world.bodies_to(COMPANY)) == 1


# Suppressed ----------------------------------------------------------------------------------

SUPPRESSED = [
    "We have suppressed your data.",
    "Your details have been suppressed.",
    "We have suppressed your data but it remains to be deleted.",
    "We have suppressed your data but it is far from deleted.",
    "We have completed your request and suppressed your data.",
    "We have added you to our suppression list.",
    "We have placed your data on our suppression list.",
    "We have removed your personal data from our suppression list.",
    "We have placed your data on our suppression list. Your data will be deleted in due course.",
    "We have deleted all of your personal data.\n<html><p>We have suppressed your data.</p></html>",
]


@pytest.mark.parametrize("text", SUPPRESSED)
def test_suppressed_is_never_read_as_deleted(text):
    reading = read(text)
    assert reading.kind != c.REMOVED and not reading.confident, reading


@pytest.mark.parametrize("text", SUPPRESSED)
def test_suppressed_is_never_recorded_or_offered_as_deleted(world, text):  # noqa: F811
    answer(world, text)
    assert world.case().status is Status.REPLIED
    (task,) = [t for t in tasks.for_profile(world.profile) if t.company == "acme Ltd"]
    assert task.group == tasks.DECISION and not task.post
    suggestion = views.suggestion(world.profile, world.case(), set())
    assert suggestion is None or suggestion.outcome is None


def test_deleted_as_well_as_suppressed_is_still_deleted():
    assert read("Your data was suppressed and deleted.").kind == c.REMOVED
    reading = read(
        "We have deleted your data and added your email to our suppression list so that we don't "
        "contact you again."
    )
    assert reading.kind == c.REMOVED and reading.confident


@pytest.mark.parametrize("sure", [True, False])
def test_an_older_versions_reading_of_suppressed_counts_as_it_does_now(sure):
    kept = {"kind": c.REMOVED, "confident": sure, "quote": "We have suppressed your data."}
    row = {"id": 1, "rfc_message_id": None, "classification": json.dumps(kept)}
    assert responses.reading_of(row).kind == c.SUPPRESSED
    assert not responses.reading_of(row).confident
    assert c.kind_kept(c.REMOVED, True, "Your data was suppressed and deleted.")[0] == c.REMOVED


@pytest.mark.parametrize("who", ["stealth", "you"])
def test_a_case_settled_on_suppressed_is_open_again(world, monkeypatch, who):  # noqa: F811
    """Stealth's own mistake is put right. What the person said stands."""
    said = "We have suppressed your data."
    with monkeypatch.context() as patched:  # as up to 0.5.3
        patched.setattr(reread, "check_deleted", lambda *_: False)
        sure = c.Classification(c.REMOVED, who == "stealth", said.lower(), {c.REMOVED: 2.0})
        patched.setattr(processor, "classify", lambda *a, **k: sure)
        answer(world, said)
        if who == "you":
            engine.confirm(world.profile, "acme", "removed")
    assert world.case().status is Status.REMOVED
    report = world.cycle()
    assert report.to_read == (["acme Ltd"] if who == "stealth" else [])
    assert world.case().status is (Status.REPLIED if who == "stealth" else Status.REMOVED)


def test_a_real_deletion_that_mentions_the_list_is_still_one():
    text = "We have deleted your data. Your email address is on our suppression list."
    assert read(text + " Blah blah.").kind == c.REMOVED


def test_what_it_settled_on_is_on_the_record_whatever_became_of_the_email(
    world,  # noqa: F811
    monkeypatch,
):
    """The file is gone, and an unrelated receipt came after it."""
    old = c.Classification(c.REMOVED, True, "we have suppressed your data.", {c.REMOVED: 2.0})
    with monkeypatch.context() as patched:
        patched.setattr(reread, "check_deleted", lambda *_: False)
        patched.setattr(processor, "classify", lambda *a, **k: old)
        answer(world, "We have suppressed your data.")
    assert world.case().status is Status.REMOVED
    row = world.profile.conn.execute("SELECT path FROM message WHERE kind = 'reply'").fetchone()
    (world.profile.folder / row["path"]).unlink()
    world.cycle()
    assert world.case().status is Status.REPLIED


# Only by a device ID ---------------------------------------------------------------------------


def test_cant_find_is_optional_and_never_complained_about(world):  # noqa: F811
    answer(world, AD_ID)
    assert world.case().status is Status.CANT_FIND
    for days in (40, 100, 400):
        go_to(START + timedelta(days=days))
        report = world.cycle()
        assert not (report.complaints or report.resends or report.followups or report.ico_ready)
    assert world.case().status is Status.CANT_FIND
    assert len(world.bodies_to(COMPANY)) == 1
    found = tasks.for_profile(world.profile)
    assert [t.group for t in found] == [tasks.OPTIONAL] and tasks.count(found) == 0
    today = START + timedelta(days=400)
    assert engine.why_no_complaint(world.profile, world.case(), today) is not None
    with pytest.raises(StealthError):
        engine.send_complaint(world.profile, world.case(), world.transport)
    totals = insights.totals(world.profile, today)
    assert (totals.deleted, totals.held_nothing, totals.needs_you) == (0, 0, 0)


def test_there_is_no_way_from_cant_find_to_a_complaint_or_the_ico():
    onward = TRANSITIONS[Status.CANT_FIND]
    assert not onward & {Status.COMPLAINT_SENT, Status.ICO_READY, Status.ESCALATED, Status.REFUSED}


@pytest.mark.parametrize(
    "more",
    [
        "Which account do you mean?",
        "Enter your PIN.",
        "Confirm your account number.",
        "Remit GBP 10.",
        "Send a passport.",
        "Which account and device ID do you mean?",
        "Please provide your device ID and date of birth.",
        "Please provide your device ID and your full name.",
        "Please send your email address.",
        "Your phone number is required with your device ID.",
        "Your full name and device ID are required.",
        "We require your device ID and your personal data.",
        "Send your device ID and your ID.",
        "We will not process your request without your name.",
        "We hold data linked to your device ID.",
        "We will not process your request.",
        "We have deleted your data.",
    ],
)
def test_a_device_id_reply_that_also_says_something_else_goes_to_the_person(more):
    assert read(AD_ID).confident
    for text in (f"{AD_ID} {more}", f"{more} {AD_ID}", f"{AD_ID}\n\nKind regards,\n{more}"):
        reading = read(text)
        assert not (reading.kind == c.CANT_IDENTIFY and reading.confident), text


def test_the_first_page_promises_no_letter_to_a_company_that_cant_find_you(world):  # noqa: F811
    answer(world, AD_ID)
    summary = views.summary(views.grouped(views.rows(world.profile)))
    assert "again" not in summary.text and "device ID" in summary.text


def test_a_case_already_down_as_holding_nothing_changes_only_when_the_person_says(
    world,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setitem(processor.OUTCOME_OF, c.CANT_IDENTIFY, "no_data")  # as up to 0.5.3
    answer(world, AD_ID)
    monkeypatch.setitem(processor.OUTCOME_OF, c.CANT_IDENTIFY, "cant_find")
    assert world.case().status is Status.NO_DATA
    assert reread.reread(world.profile, live=True).changes == []
    answer(world, AD_ID)  # they say it again
    world.cycle()
    assert world.case().status is Status.NO_DATA
    case = world.case()
    assert views.only_by_device(world.profile, case)
    engine.confirm(world.profile, "acme", "cant_find")
    assert world.case().status is Status.CANT_FIND and world.case().next_action_on is None


def test_held_nothing_for_any_other_reason_is_left_alone(world):  # noqa: F811
    answer(world, "We do not hold any personal data about you.")
    assert world.case().status is Status.NO_DATA
    assert not views.only_by_device(world.profile, world.case())
    assert tasks.for_profile(world.profile) == []


def test_a_new_case_cannot_jump_to_cant_find(world):  # noqa: F811
    case = all_cases(world.profile.conn)[0]
    transition(world.profile.conn, case, Status.REMOVED, reason="test")
    with pytest.raises(InvalidTransitionError):
        transition(world.profile.conn, world.case(), Status.CANT_FIND, reason="test")


def test_an_extension_doesnt_deal_with_what_an_earlier_reply_asked(
    world,  # noqa: F811
    monkeypatch,
):
    filed_by_an_older_version(world, monkeypatch, RECEIVED + "Confirm your account number.")
    answer(world, "We are extending the deadline by two months.")
    assert world.case().status is Status.EXTENDED
    go_to(START + timedelta(days=130))
    assert world.cycle().complaints == []
    assert world.case().status is Status.REPLIED


def test_no_sentence_runs_from_one_version_of_an_email_into_the_other():
    message = EmailMessage()
    message["Subject"], message["From"] = SUBJECT, "privacy@acme.example"
    message.set_content("We have received your request. Your request will be")
    message.add_alternative("<html><body>resolved.</body></html>", subtype="html")
    found = processor.classify(message, processor._body_text(message), [])
    assert not found.needs_nothing


def test_parts_that_disagree_are_all_read():
    """A plain part that says "received" beside an HTML one that asks."""
    message = EmailMessage()
    message["Subject"], message["From"] = SUBJECT, "privacy@acme.example"
    message.set_content("We have received your request.")
    message.add_alternative("<p>Confirm your account number.</p>", subtype="html")
    found = processor.classify(message, processor._body_text(message), [])
    assert not found.needs_nothing


@pytest.mark.parametrize(
    "extra",
    [
        '<!--[if mso]><img src="cid:b" alt="Send ID"><![endif]-->',
        '<img src="cid:b" usemap="#m"><map name="m"><area alt="Upload passport" href="#"></map>',
        '<iframe srcdoc="Send ID"></iframe>',
        '<object data="cid:b"></object>',
        '<a href="https://acme.example/verify"><img src="cid:b"></a>',
        '<a href="https://acme.example/verify"><img src="cid:b" alt="banner"></a>',
    ],
)
def test_a_label_counts_wherever_it_stands(extra):
    page = "<html><p>{}</p>{}</html>"
    assert read(page.format("We have received your request.", "")).needs_nothing
    assert not read(page.format("We have received your request.", extra)).needs_nothing
    reading = read(page.format(AD_ID, extra))
    assert not (reading.kind == c.CANT_IDENTIFY and reading.confident)


@pytest.mark.parametrize(
    "text",
    [
        'We have removed your personal data from the "suppression list".',
        "We have removed your personal data from our marketing opt-out / suppression list.",
        "We have removed your personal data from our email marketing and SMS suppression list.",
        "We have removed your personal data from our opt-in suppression list.",
        "We have removed you as a subscriber to our newsletter. You are on our suppression list.",
        "We have removed you as a subscriber and put you on our suppression list.",
        "We have removed you as a recipient of our emails and put you on our suppression list.",
        "We have removed your entry on our email list and put you on our suppression list.",
        "We have removed your details held on our email list and put you on our suppression list.",
        "We have removed your newsletter subscription and added you to our suppression list.",
        *(
            f"We have removed your data from our {what} and placed you on our suppression list."
            for what in (
                "mailing list",
                "mailing-list",
                "marketing database",
                "newsletter",
                "email campaigns",
                "subscriber database",
                "marketing systems",
                "database of newsletter subscribers",
            )
        ),
        "Your details have been deleted (as you asked) from all of our old suppression lists.",
    ],
)
def test_off_the_suppression_list_however_it_is_put(text):
    assert read(text).kind == c.SUPPRESSED
    assert c.kind_kept(c.REMOVED, True, text) == (c.SUPPRESSED, False)


@pytest.mark.parametrize(
    "what",
    [
        "from our systems",
        "from all our systems, including our marketing database,",
        "from all our databases and mailing lists",
        "from our records",
        "from our entire database",
        "as you asked",
    ],
)
def test_deleted_and_put_on_the_list_is_deleted(what):
    text = f"We have deleted all your data {what} and added your email to our suppression list."
    plain = "We have deleted your data and added your email to our marketing suppression list."
    for said in (text, plain):
        assert read(said).kind == c.REMOVED
        assert c.kind_kept(c.REMOVED, True, said) == (c.REMOVED, True)


@pytest.mark.parametrize("kind", ["online ID", "digital ID", "mobile ID", "online identifier"])
def test_an_id_that_may_be_an_account_or_a_document_goes_to_the_person(kind):
    reading = read(f"{AD_ID} Please provide your {kind}.")
    assert not (reading.kind == c.CANT_IDENTIFY and reading.confident)


@pytest.mark.parametrize(
    "more",
    [
        *(f"Request: {code}" for code in ("ID-REQD-2", "ID-PLS-2", "PAGA-10", "KYC-2", "DOB-2")),
        "Please allow 30 (90) days for a response.",
        "Please allow ten (30) days for a response.",
    ],
)
def test_neither_a_code_nor_a_number_says_something_else(more):
    assert not read(RECEIVED + more).needs_nothing


@pytest.mark.parametrize(
    "more",
    ["Request: 12345", "Ref: REF-12345", "Please allow thirty (30) days for a response."],
)
def test_ordinary_codes_and_numbers_are_still_filed(more):
    assert read(RECEIVED + more).needs_nothing


DONE = "Your request has been completed."


def settled_by_an_older_version(world, monkeypatch, text, quote):  # noqa: F811
    old = c.Classification(c.REMOVED, True, quote, {c.REMOVED: 2.0})
    with monkeypatch.context() as patched:
        patched.setattr(reread, "check_deleted", lambda *_: False)
        patched.setattr(processor, "classify", lambda *a, **k: old)
        answer(world, text)
    assert world.case().status is Status.REMOVED


@pytest.mark.parametrize("there", [True, False])
@pytest.mark.parametrize(
    ("text", "quote", "after"),
    [
        (f"{DONE} We have suppressed your data.", DONE, Status.REPLIED),
        ("We have deleted your data.", "We have deleted your data.", Status.REMOVED),
    ],
)
def test_the_whole_email_says_whether_it_was_deleted(
    world,  # noqa: F811
    monkeypatch,
    text,
    quote,
    after,
    there,
):
    settled_by_an_older_version(world, monkeypatch, text, quote)
    if not there:
        row = world.profile.conn.execute("SELECT path FROM message WHERE kind = 'reply'")
        (world.profile.folder / row.fetchone()["path"]).unlink()
    world.cycle()
    assert world.case().status is after


@pytest.mark.parametrize("gone", [True, False])
def test_what_settled_an_earlier_step_isnt_what_says_deleted(
    world,  # noqa: F811
    monkeypatch,
    gone,
):
    """A re-reading settled it, and an older step has the only record of what was said."""
    answer(world, "We are extending the deadline by two months.")
    assert world.case().status is Status.EXTENDED
    said = "We have deleted your data." if gone else "We have suppressed your data."
    unsure = c.Classification(c.UNKNOWN, False, "", {})
    with monkeypatch.context() as patched:
        patched.setattr(processor, "classify", lambda *a, **k: unsure)
        answer(world, said)
    transition(world.profile.conn, world.case(), Status.REMOVED, actor="stealth", reason="reread")
    answer(world, "We have received your request.")
    world.cycle()
    assert world.case().status is (Status.REMOVED if gone else Status.REPLIED)


def test_a_linked_logo_is_still_a_logo():
    page = '<html><p>We have received your request.</p><a href="#"><img alt="logo"></a></html>'
    assert read(page).needs_nothing


@pytest.mark.parametrize("how", ["link", "outcome"])
def test_what_the_person_says_of_one_reply_deals_with_no_other(
    world,  # noqa: F811
    monkeypatch,
    how,
):
    filed_by_an_older_version(world, monkeypatch, RECEIVED + "Confirm your account number.")
    first = waiting.emails(world.profile.conn, world.case())[0].message_id
    link = "Please click this link to confirm your request: https://acme.example/verify"
    answer(world, link if how == "link" else "We have looked into this.")
    assert world.case().status is Status.REPLIED
    if how == "link":
        engine.confirm(world.profile, "acme", "link_confirmed")
    else:
        transition(world.profile.conn, world.case(), Status.SENT, actor="you", reason="nothing")
    assert world.case().status is Status.SENT
    go_to(START + timedelta(days=130))
    assert world.cycle().complaints == []
    assert world.case().status is Status.REPLIED
    assert responses.message_to_read(world.profile, world.case()) == first


def test_the_page_shows_the_reply_that_was_brought_back(world, monkeypatch):  # noqa: F811
    filed_by_an_older_version(world, monkeypatch, RECEIVED + "Confirm your account number.")
    first = waiting.emails(world.profile.conn, world.case())[0].message_id
    answer(world, "We are extending the deadline by two months.")
    go_to(START + timedelta(days=130))
    world.cycle()
    assert [e.message_id for e in waiting.replies(world.profile.conn, world.case())] == [first]
    answer(world, "We have looked into this.")  # one that comes later waits as well
    assert len(waiting.replies(world.profile.conn, world.case())) == 2


@pytest.mark.parametrize("there", [True, False])
def test_a_reopened_case_doesnt_offer_the_old_answer_again(
    world,  # noqa: F811
    monkeypatch,
    there,
):
    settled_by_an_older_version(world, monkeypatch, f"{DONE} We have suppressed your data.", DONE)
    if not there:
        row = world.profile.conn.execute("SELECT path FROM message WHERE kind = 'reply'")
        (world.profile.folder / row.fetchone()["path"]).unlink()
    world.cycle()
    assert world.case().status is Status.REPLIED
    number = responses.message_to_read(world.profile, world.case())
    shown = responses.reading_of_message(world.profile, number)
    assert shown is not None and shown.kind != c.REMOVED


@pytest.mark.parametrize(
    "why",
    [
        "We can only find you by a device ID.",
        "We only know people by their cookies.",
        "Our records are kept by IDFA.",
        "Your browser identifier is all we have.",
        "We can only find you by your mobile ad ID.",
        "We can only find you by a device-ID.",
        "We only hold identifiers.",
        "We look people up by the device they use.",
    ],
)
def test_cant_without_a_device_id_is_no_refusal(world, why):  # noqa: F811
    for text in (f"We are unable to action your request. {why}", f"{why} We refuse your request."):
        reading = read(text)
        assert not (reading.kind == c.REFUSED and reading.confident), text
    report = answer(world, f"We are unable to action your request. {why}")
    assert report.complaints == [] and world.case().status is Status.REPLIED


@pytest.mark.parametrize(
    "text",
    [
        "We do not collect identifiers such as names or email addresses.",
        "We do not keep identifiers such as your name. Without such identifiers, we cannot act.",
        "Please send us your device ID.",
        "We need your device ID to process your request.",
        "We do not keep identifiers such as your name. We need your device ID to act.",
        "We do not collect identifiers such as names or email addresses. Please send us your "
        "device ID.",
        "We cannot act on your request without your device ID. Please send us your device ID.",
    ],
)
def test_a_case_ends_only_if_they_say_they_cant_without_a_device_id(text):
    reading = read(RECEIVED + text)
    assert not (reading.kind == c.CANT_IDENTIFY and reading.confident), reading


@pytest.mark.parametrize(
    "text",
    [
        "We cannot act on your request without your device ID.",
        "We need your device ID to act. Without such identifiers, we cannot act on your request.",
    ],
)
def test_a_plain_cant_find_is_still_recorded(text):
    reading = read(RECEIVED + text)
    assert reading.kind == c.CANT_IDENTIFY and reading.confident, reading


DONE_QUOTE = f"<p>{DONE}</p><blockquote>We have suppressed your data.</blockquote>"


@pytest.mark.parametrize(
    ("subject", "text"),
    [
        ("Your data has been suppressed", DONE),
        (SUBJECT, DONE_QUOTE),
        (SUBJECT, f"{DONE}\n\n> We have suppressed your data."),
    ],
)
def test_suppressed_outside_their_own_words_is_no_deletion_either(subject, text):
    reading = read(text, subject)
    assert reading.kind == c.SUPPRESSED and not reading.confident
    assert read(DONE).kind == c.REMOVED


def test_a_refusal_doesnt_hide_what_an_earlier_receipt_asked(world, monkeypatch):  # noqa: F811
    filed_by_an_older_version(world, monkeypatch, RECEIVED + "Confirm your account number.")
    first = waiting.emails(world.profile.conn, world.case())[0].message_id
    report = answer(world, "We are unable to action your request.")
    assert report.complaints == [] and world.case().status is Status.REPLIED
    assert responses.message_to_read(world.profile, world.case()) == first
    engine.confirm(world.profile, "acme", "refused")  # the person has read both
    assert world.cycle().complaints == ["acme Ltd"]


def test_a_refusal_alone_still_gets_a_complaint(world):  # noqa: F811
    answer(world, "We have received your request.")
    assert answer(world, "We refuse your request.").complaints == ["acme Ltd"]


def test_our_own_letters_quoted_back_say_nothing_of_suppressed_data():
    folder = Path(c.__file__).parent.parent / "templates"
    letters = [path.read_text("utf-8") for path in folder.rglob("*.j2")]
    assert len(letters) > 20 and any("suppressing my details" in text for text in letters)
    assert not [text for text in letters if c._SUPPRESSED_IT.search(text.lower())]
    chase = "> Stopping marketing or suppressing my details is not the same as erasing them."
    assert read(f"{DONE}\n\n{chase}").kind == c.REMOVED


KINDS = ("device", "cookie", "mobile", "ad", "advertising", "browser", "online", "app", "user")


@pytest.mark.parametrize("kind", KINDS)
def test_however_an_id_is_spelled_it_stops_a_sure_refusal(kind):
    for joined in ("", " ", "-", "_", " - ", "/", "\u00a0", "\u2011"):
        for word in ("ID", "id", "IDs", "Id", "identifier", "Identifiers"):
            for whole in (f"{kind}{joined}{word}", f"{kind.title()}{joined}{word}"):
                reading = read(f"We refuse your request. We hold data by {whole}.")
                assert not (reading.kind == c.REFUSED and reading.confident), whole


@pytest.mark.parametrize(
    "text",
    [
        "We refuse your request.",
        "We are unable to action your request.",
    ],
)
def test_a_plain_refusal_is_still_sure(text):
    reading = read(text)
    assert reading.kind == c.REFUSED and reading.confident
