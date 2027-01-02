"""Reading replies: real-world shapes of what companies send back, and what each one means."""

import time
from email.message import Message

import pytest

from stealth.inbox import classifier as c

OUR_LETTER = """
On 2 Nov 2026, at 09:00, Sam Sample <sam@example.org> wrote:
> To the Data Protection Officer,
> I am writing to request that you erase all personal data you hold about me under Article 17.
> Please confirm within one month. If you need to verify my identity, ask only for what is needed.
"""

# (name, subject, body, expected kind, confident)
REPLIES = [
    (
        "device_footer",
        "Re",
        "Using your details, we were unable to locate any personal information stored by "
        "Firnest. For a cookie identifier please use our form to verify your identity.",
        c.NO_DATA,
        False,  # it asks for something, so the person looks
    ),
    (
        "listed",
        "Re",
        "We confirm that we did not locate the listed identifiers you provided in Firnest's "
        "system.",
        c.NO_DATA,
        True,
    ),
    (
        "matching",
        "Re",
        "With your identifiers, we do not process or hold any matching personal data or "
        "profiles in our systems.",
        c.NO_DATA,
        True,
    ),
    (
        "completed",
        "Re",
        "Firnest confirms your request to have your personal data under our control deleted "
        "from our systems has been completed.",
        c.REMOVED,
        True,
    ),
    (
        "started",
        "Re",
        "We have already initiated the necessary procedures to remove your personal data from "
        "Firnest's database. This process will be completed within the next few business days. "
        "All relevant data will be permanently deleted from our systems. Some identifiers will "
        "be added to our suppression list.",
        c.SUPPRESSED,
        False,  # begun and promised, not done: the list is no deletion
    ),
    (
        "outlook",
        "Re",
        "We have submitted a Delete My Personal Information request on your behalf. We will "
        "notify you once the request has been completed.\nFrom: Firnest\nSent: Monday\nTo: "
        "Support\nSubject: Help\nPlease submit your request via our portal.",
        c.ACKNOWLEDGED,
        False,  # a sentence in it isn't known to be harmless
    ),
    (
        "choices",
        "Re",
        "To review the opt-out choices Firnest offers everyone, please visit Firnest's User "
        "Choice Portal https://firnest.test/choices",
        c.OPT_OUT_ONLY,
        True,
    ),
    (
        "identifier",
        "Re",
        "We don't have the phone number you provided in our database. Please provide an "
        "additional identifier such as a business email.",
        c.INFO_REQUESTED,
        True,
    ),
    (
        "sender",
        "Re",
        "We have not found any data associated with the email address you sent this message "
        "from. We have not processed your request for the other email addresses you included. "
        "We must verify identity. We can only process requests for the email address the "
        "request was sent from. For digital identifiers please use our form.",
        c.SENDER_ONLY,
        True,
    ),
    # Removed
    (
        "deleted_plain",
        "Re: Erasure request",
        "Hello,\n\nWe have deleted your personal data from our systems.\n\n"
        "Kind regards,\nPrivacy Team",
        c.REMOVED,
        True,
    ),
    (
        "deleted_profile",
        "Your removal request",
        "Thanks for getting in touch. Your listing has been removed and will no longer appear in "
        "search results within 48 hours.",
        c.REMOVED,
        False,
    ),
    (
        "request_completed",
        "Re: Request STL-1A2B3C4D",
        "Dear Sam,\nYour erasure request has been completed. All records associated with your "
        "email address have been permanently erased.",
        c.REMOVED,
        True,
    ),
    (
        "suppression",
        "Re: Data deletion",
        "We've removed your details and added your email address to our suppression list so you "
        "won't be contacted again.",
        c.REMOVED,
        False,
    ),
    (
        "opted_out_quoted",
        "RE: Erasure request",
        "Hi Sam, we have now erased your data.\n" + OUR_LETTER,
        c.REMOVED,
        True,
    ),
    (
        "html_removed",
        "Re: Your request",
        "<html><body><p>Dear customer,</p><p>We can confirm your account and associated data "
        "<b>have been deleted</b>.</p><blockquote>To the Data Protection Officer, I need you to "
        "verify my identity</blockquote></body></html>",
        c.REMOVED,
        True,
    ),
    (
        "curly_quotes",
        "Re: Erasure",
        "We\u2019ve successfully deleted all of your information.",
        c.REMOVED,
        True,
    ),
    # Nothing held
    (
        "no_data",
        "Re: Erasure request",
        "Thank you for your request. We do not hold any personal data about you.",
        c.NO_DATA,
        True,
    ),
    (
        "no_records_found",
        "Data request",
        "Having searched our systems, no records were found matching the details you provided.",
        c.NO_DATA,
        True,
    ),
    (
        "couldnt_find",
        "Re: Removal",
        "We could not find any account linked to sam@example.org.",
        c.NO_DATA,
        False,  # no account isn't no data
    ),
    (
        "not_in_database",
        "Re: DSAR",
        "You do not appear to be in our database, so there is nothing to delete.",
        c.NO_DATA,
        True,
    ),
    (
        "no_data_and_suppressed",
        "Re: Erasure",
        "We hold no personal data about you. To make sure that stays true we have added you to our "
        "do-not-contact list.",
        c.NO_DATA,
        True,
    ),
    # Proof of identity
    (
        "id_passport",
        "Re: Erasure request",
        "Before we can action this we need to verify your identity. Please send a copy of your "
        "passport or driving licence and a recent utility bill.",
        c.ID_REQUESTED,
        True,
    ),
    (
        "id_photo",
        "Identity verification required",
        "Please reply with a valid photo ID so we can process your request.",
        c.ID_REQUESTED,
        True,
    ),
    ("id_quoted_only", "Re: Erasure", "Thanks, received.\n" + OUR_LETTER, c.UNKNOWN, False),
    # More details
    (
        "which_email",
        "Re: Data deletion",
        "To find your records, could you tell us which email address you used when you registered?",
        c.INFO_REQUESTED,
        True,
    ),
    (
        "more_info",
        "Re: Erasure request",
        "Please provide us with additional information, such as your previous addresses, so we can "
        "locate your data.",
        c.INFO_REQUESTED,
        True,
    ),
    # More time
    (
        "extended",
        "Re: Erasure request",
        "Due to the complexity of your request we need to extend the deadline by a further two "
        "months, as permitted under Article 12(3).",
        c.EXTENDED,
        True,
    ),
    (
        "extra_two_months",
        "Update on your request",
        "We are writing to let you know we will need an additional two months to respond.",
        c.EXTENDED,
        True,
    ),
    # Web form
    (
        "use_form",
        "Re: Erasure request",
        "Please use our online form at https://acme.example/privacy/request to submit "
        "your request.",
        c.FORM_REQUIRED,
        True,
    ),
    (
        "no_email_requests",
        "Re: Data removal",
        "Unfortunately we cannot accept requests by email. Please submit your request via our "
        "privacy portal.",
        c.FORM_REQUIRED,
        True,
    ),
    # Refused
    (
        "refused_legal",
        "Re: Erasure request",
        "We are unable to comply with your request as we are required to retain this data under a "
        "legal obligation.",
        c.REFUSED,
        True,
    ),
    (
        "refused_public",
        "Re: Removal",
        "The information we display comes from public records and the electoral roll, and we are "
        "entitled to continue to display it.",
        c.REFUSED,
        False,
    ),
    (
        "declined",
        "Re: Erasure request",
        "We have considered your request and must decline your request for erasure.",
        c.REFUSED,
        True,
    ),
    ("unfounded", "Re: Request", "We consider this request manifestly unfounded.", c.REFUSED, True),
    # Acknowledged
    (
        "ack_ticket",
        "Request received [Ticket #48213]",
        "Thank you for contacting us. We have received your request and will respond within one "
        "month. Your ticket number is 48213.",
        c.ACKNOWLEDGED,
        True,
    ),
    (
        "ack_auto",
        "Automatic reply: Erasure request",
        "This is an automated response. Your email is being processed and a member of the team "
        "will be in touch within 30 days.",
        c.ACKNOWLEDGED,
        True,
    ),
    (
        "ack_thanks_quoted",
        "Re: Erasure request",
        "We have received your email and will get back to you as soon as possible.\n" + OUR_LETTER,
        c.ACKNOWLEDGED,
        True,
    ),
    # Out of office
    (
        "ooo",
        "Out of Office: Erasure request",
        "I am out of the office until Monday with limited access to email.",
        c.AUTO_REPLY,
        True,
    ),
    (
        "on_leave",
        "Re: Erasure",
        "I'm currently on annual leave. For urgent matters contact privacy@acme.example.",
        c.AUTO_REPLY,
        True,
    ),
    # Click to confirm
    (
        "verify_people_search",
        "Please verify your removal request",
        "Hi,\n\nThanks for using our removal tool. To complete your request, please click the "
        "link below to confirm:\n\nhttps://www.acme.example/remove/verify?token=8f2c91\n\n"
        "If you didn't ask for this, you can ignore this email.",
        c.VERIFY_LINK,
        True,
    ),
    (
        "verify_email_address",
        "Action needed: confirm your email address",
        "We received a privacy request from this email address. Please confirm your email address "
        "by clicking the button below.\nhttps://privacy.acme.example/confirm/abc123",
        c.VERIFY_LINK,
        True,
    ),
    (
        "verify_opt_out",
        "Confirm your opt-out",
        "Use this link to confirm your opt-out request: https://acme.example/optout/confirm?id=77",
        c.VERIFY_LINK,
        True,
    ),
    (
        "verify_without_a_link",
        "Confirm your request",
        "Please click the link below to confirm your request.",
        c.VERIFY_LINK,
        False,
    ),
    (
        "verify_and_id",
        "Re: Erasure",
        "Please click the link below to confirm your request. We also need a copy of your "
        "passport to verify your identity. https://acme.example/confirm/1",
        c.ID_REQUESTED,
        False,
    ),
    # More real-world shapes
    (
        "ack_zendesk",
        "[Acme Privacy] Re: Request STL-1A2B3C4D",
        "Your request (48213) has been received and is being reviewed by our support staff. "
        "To add additional comments, reply to this email.",
        c.ACKNOWLEDGED,
        False,  # a sentence in it isn't known to be harmless
    ),
    (
        "ack_onetrust",
        "Data Subject Request Received",
        "We have received your request. Your request ID is DSR-2026-00451. We will respond within "
        "one month as required by law.",
        c.ACKNOWLEDGED,
        True,
    ),
    (
        "removed_suppression_list",
        "Re: Erasure request",
        "Your details have been suppressed and you will no longer be included in any of our "
        "marketing lists.",
        c.SUPPRESSED,
        False,
    ),
    (
        "no_data_search",
        "Your request",
        "We have searched our systems and no personal data matching your details was found.",
        c.NO_DATA,
        True,
    ),
    # Mixed, or unreadable: a person decides
    (
        "partial",
        "Re: Erasure request",
        "We have deleted your marketing data. However, we are unable to delete your order history "
        "as we must keep it under a legal obligation.",
        c.REFUSED,
        False,
    ),
    (
        "deleted_but_id",
        "Re: Erasure",
        "We have deleted your newsletter subscription. To delete your account we need to "
        "verify your identity first.",
        c.ID_REQUESTED,
        False,
    ),
    ("done", "Re: Erasure", "Done.", c.UNKNOWN, False),
    (
        "not_deleted_yet",
        "Re: Erasure",
        "Your data has not been deleted yet. We will write again.",
        c.UNKNOWN,
        False,
    ),
    ("empty", "Re: Erasure", "", c.UNKNOWN, False),
    # Can only find people by a device ID: not a refusal, and nothing tied to a name or email
    (
        "ad_id_needed",
        "Re: Erasure request",
        "Hello,\n\nWe do not hold traditional information such as your name or email address. "
        "To act on your request we need your mobile advertising identifier (IDFA or AAID). In the "
        "absence of such identifiers, we are unable to action your request.",
        c.CANT_IDENTIFY,
        True,
    ),
    (
        "ad_id_systems",
        "Your privacy request",
        "We cannot act on your request without your device ID. We do not keep identifiers such as "
        "your name.",
        c.CANT_IDENTIFY,
        True,
    ),
    (
        "ad_id_and_more",
        "Your privacy request",
        "Our platform only works on cookie identifiers and cannot recognise you. Tell us which "
        "browser you use.",
        c.CANT_IDENTIFY,
        False,  # it asks for something else too
    ),
    (
        "ad_id_via_form",
        "Re: Request",
        "Resubmit your request with your mobile advertising ID. Our web form has a box for it.",
        c.CANT_IDENTIFY,
        False,  # a form to fill in may ask for more: the person reads it
    ),
    # Searched and found nothing, said in more ways
    (
        "did_not_find",
        "Re: Your request",
        "We conducted a database search for the email address you provided and did not find any "
        "records. We have added the address to our global opt-out list.",
        c.NO_DATA,
        False,
    ),
    (
        "not_stored_in_database",
        "Re: Erasure request",
        "We have checked that your addresses are not stored in our database. We have nevertheless "
        "added them to our suppression list.",
        c.NO_DATA,
        True,
    ),
    (
        "unable_to_identify_in_records",
        "Re: Erasure request",
        "We have reviewed these systems and were unable to identify your email address in our "
        "records. Separately, as a service provider / processor we handle data for app developers: "
        "please contact the app developer directly.",
        c.NO_DATA,
        False,
    ),
    (
        "unable_to_identify_without_more",
        "Re: Erasure request",
        "We are unable to identify you without your account number. Please provide more details.",
        c.INFO_REQUESTED,
        True,
    ),
    # Another company controls the data
    (
        "processor_named",
        "Re: Erasure request",
        "We act as a data processor on behalf of our clients. Please contact the controller, "
        "Example Retail Ltd, at privacy@example-retail.test, who decides how your data is used.",
        c.PROCESSOR,
        True,
    ),
    # How do you know us?
    (
        "relationship_question",
        "Re: Privacy request",
        "We would be happy to help. The first step is to understand what relationship you have "
        "with us. Are you: A) a former or current employee B) a business client C) someone who "
        "uses a mobile app with our ads? Please reply and tell us which applies.",
        c.RELATIONSHIP,
        True,
    ),
    # Acknowledged, in two more shapes
    (
        "acknowledge_and_process",
        "Re: Erasure request",
        "Thank you for contacting us. We are contacting you to acknowledge your request and will "
        "process it using the information you provided.",
        c.ACKNOWLEDGED,
        True,
    ),
    (
        "ticket_with_our_letter_pasted",
        "Ticket received",
        "Hello! We have received your request. Your ticket number is: 48213. They will get in "
        "touch with you at the earliest.\nTicket Description - To the Data Protection Officer, I "
        "am writing to exercise my rights under the UK GDPR. Please erase all personal data and I "
        "object to processing for direct marketing.",
        c.ACKNOWLEDGED,
        False,  # a sentence in it isn't known to be harmless
    ),
    # Pointers to a form or opt-out page
    (
        "consumer_portal",
        "Re: Privacy",
        "We kindly ask that you visit our Consumer Privacy Request Portal and select the option "
        "you want.",
        c.FORM_REQUIRED,
        True,
    ),
    (
        "opt_out_page_button",
        "Re: Your data",
        "If you would like to opt out, you can easily do so by visiting this page and clicking the "
        "purple opt-out button.",
        c.FORM_REQUIRED,
        True,
    ),
    (
        "removal_by_online_form",
        "Re: Remove my details",
        "Dear Sir or Madam, you can request the removal and permanent suppression of your details "
        "by completing this online form.",
        c.FORM_REQUIRED,
        True,
    ),
    # Proof the phone number is yours, with a document: the person's call
    (
        "phone_bill",
        "Re: Request",
        "To process your request, we need to verify that you own the phone number you provided. "
        "Please send it with the country code, along with a redacted carrier's bill.",
        c.ID_REQUESTED,
        True,
    ),
]


# What they quote back is known by its words, and by nothing else.
OUR_LETTER = """Subject: Erasure request
To the Data Protection Officer,
I am writing to request that you erase all personal data you hold about me under Article 17.
Please confirm within one month. If you need to verify my identity, ask only for what is needed.
To the Data Protection Officer, I need you to verify my identity"""


@pytest.mark.parametrize(
    ("subject", "body", "kind", "confident"),
    [r[1:] for r in REPLIES],
    ids=[r[0] for r in REPLIES],
)
def test_reading_a_reply(subject, body, kind, confident):
    headers = Message()  # their own name in their own reply is known from their address
    headers["From"] = "Privacy <privacy@mail.firnest.example>"
    result = c.classify(
        subject,
        body,
        headers,
        own_details=["Sam Sample", "sam@example.org"],
        letters=lambda: OUR_LETTER,
    )
    assert (result.kind, result.confident) == (kind, confident), result.scores


def test_there_are_plenty_of_examples():
    assert len(REPLIES) >= 30
    assert {r[3] for r in REPLIES} == set(c.LABELS)  # every kind is covered


def test_the_deciding_sentence_is_quoted_as_written():
    result = c.classify("Re", "Hello.\n\nWe have DELETED your personal data. Thanks.")
    assert result.quote == "We have DELETED your personal data."


def test_links_are_picked_out():
    result = c.classify("Re", "Please use our online form at https://acme.example/erase.")
    assert result.urls == ("https://acme.example/erase.",) or result.urls == (
        "https://acme.example/erase",
    )


def test_auto_reply_headers_count():
    headers = Message()
    headers["Auto-Submitted"] = "auto-replied"
    result = c.classify("Your message", "Thanks for your email.", headers)
    assert result.needs_nothing  # an automatic message, nothing to do


def test_quoted_text_is_ignored():
    assert "verify my identity" not in c.own_words("Fine.\n" + OUR_LETTER)
    assert c.own_words("Ok\n-----Original Message-----\nFrom: x@y\nerase") == "Ok"


def test_a_reply_asking_for_the_phone_number_with_its_country_code_is_flagged():
    result = c.classify(
        "Re: Erasure request",
        "Your addresses are not stored in our database. We could not process the phone number "
        "because it does not include a country code. Please reply with the number in "
        "international format.",
    )
    # It asks for something, so it doesn't settle the case.
    assert (result.kind, result.confident) == (c.NO_DATA, False)
    assert result.phone_format and not result.documents


def test_a_phone_bill_counts_as_a_document():
    result = c.classify("Re", "Please send a redacted carrier's bill confirming the number.")
    assert result.documents


def test_addresses_in_their_own_words_are_kept_but_not_ours_quoted():
    body = "Please contact privacy@example-retail.test.\n\n" + OUR_LETTER
    result = c.classify("Re", body)
    assert result.addresses == ("privacy@example-retail.test",)


@pytest.mark.parametrize(
    "body",
    [
        "We were unable to locate your account, please send ID.",
        "We were unable to locate your details. Please use our form. It supports browser "
        "identifiers.",
        "We did not locate the listed identifiers in this manual.",
        "We did not locate the listed identifiers you provided in the attachment.",
        "We do not hold any data about our employees' families.",
        "We do not process or hold any matching marketing profiles.",
        "We have completed our review and need more information.",
        "Your request to have your personal data deleted from our systems has not been completed.",
        "We have already initiated the necessary procedures to remove your personal data from "
        "Firnest's database.",
        "Your data will be deleted if you confirm via the link.",
        "We will look into deleting your data.",
        "We have not submitted a deletion request for your email address.",
        "We submitted a ticket on your behalf.",
        "You should receive an email shortly.",
        "Please click on the links in that email.",
        "To review the opt-out choices, contact support.",
        "Please visit Firnest's help desk.",
        "Please do not provide an additional identifier.",
        "We may need another identifier.",
        "We processed your request for the other email addresses.",
        "We can process requests from several email addresses.",
    ],
)
def test_insufficient_evidence(body):
    assert not c.classify("Re", body).confident


def test_header_requires_both_fields():
    body = "Check From: in the message.\nFrom: Firnest\nDate: Monday\nStill here"
    assert c.own_words(body) == body
    assert c.own_words("OK\nFrom: Firnest\nDate: Monday\nCc: Help\nSubject: Letter") == "OK"


# A confident "deleted" or "held nothing" closes the case by itself, so a reply that doesn't
# clearly say so must never be read that way. Each of these was read as a confident answer.
NOT_AN_ANSWER = {
    "their words are our request, echoed": (
        "You asked us to delete your personal data and confirm that we have erased it. "
        "We are reviewing your request and will respond within one month."
    ),
    "a ticket was deleted, not the data": (
        "Your ticket has been deleted because it was a duplicate. Please see our earlier reply."
    ),
    "marketing list only, account data kept": (
        "We have removed you from our marketing list. Your account data is retained while "
        "your account remains open."
    ),
    "part deleted, the rest kept": (
        "We have deleted your marketing profile. However, we will keep your transaction "
        "records for six years as the law requires."
    ),
    "searched one address only": (
        "We could not find any record for the email address this request was sent from. "
        "If you used another address, please let us know."
    ),
    "a refusal, and a denial of holding nothing": (
        "We decline your request. We never said that we hold no data about you."
    ),
    "they say they still store it": (
        "We need your device ID to locate your profile. We still store your browsing history."
    ),
    "mailing list only, profile still active": (
        "We have removed you from our mailing list. Your customer profile remains active."
    ),
    "someone else's account": (
        "We have deleted the account belonging to the previous tenant. Your account remains open."
    ),
    "will have, and only if approved": (
        "We will have deleted your data by Friday. This depends on your approval."
    ),
    "they don't know yet": (
        "We have not yet established whether our contractors have deleted your data. "
        "We are awaiting their report."
    ),
    "our request restated, still under review": (
        "You asked us to confirm that we have deleted your data. Your request is awaiting review."
    ),
    "off the list, and they say not deleted": (
        "We have removed you from our mailing list but have not deleted your data."
    ),
    "only the address, only the list": (
        "We have removed your email address from our mailing list."
    ),
    "our request restated, contracted": (
        "You've asked us to confirm that we have deleted your data."
    ),
    "part deleted, the rest retained": (
        "We have deleted your profile. We retain your purchase history."
    ),
    "a message deleted": "We have deleted your message.",
    "off the list, subscription deleted": (
        "We have removed you from our mailing list and deleted your subscription."
    ),
    "campaigns only": "We have removed you from our promotional campaigns only.",
    "nothing in one system, maybe elsewhere": (
        "We do not hold any data about you in our marketing system, but our parent company "
        "may. Please contact them."
    ),
    # Finished as far as anybody can tell, and still the person's to read: each speaks of the
    # emails they stopped, of what will be, or has an "or" in it.
    "erased, and off the mailing list too": (
        "We have deleted all the personal data we held about you and removed you from our "
        "mailing list."
    ),
    "erased, nothing retained": "Your data has been erased and will not be retained.",
    "erased whether or not": (
        "We have deleted your data whether or not you had an account with us."
    ),
    "erased, will keep you informed": (
        "We have deleted your personal data and will keep you informed."
    ),
    "data and mailing list": (
        "We have removed all your data and removed you from our mailing list."
    ),
}


@pytest.mark.parametrize("text", NOT_AN_ANSWER.values(), ids=NOT_AN_ANSWER.keys())
def test_a_reply_that_does_not_clearly_settle_it_is_never_a_confident_answer(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    closes = (c.REMOVED, c.NO_DATA, c.CANT_IDENTIFY)  # each is recorded by itself when proven
    assert not (reading.kind in closes and reading.confident), reading


STILL_AN_ANSWER = {
    "erased": "We confirm that we have erased all personal data we held about you.",
    "nothing held": "We have searched our systems and hold no personal data about you.",
    "erased, with a polite close": (
        "Your personal data has been deleted from our systems. If you have any further "
        "questions, please contact us."
    ),
    "nothing found": "We were not able to find any records matching your details.",
    "erased as asked": "As you requested, we have erased your personal data from our systems.",
    "erased, no copies kept": ("We have deleted your data. No copies are retained in backups."),
    "erased, confirmed by post": "We have deleted your data. We will confirm this by post.",
    "asked, and done": (
        "You asked us to delete your data. Your data has been erased from all our systems."
    ),
    "nothing held, ticket closed": (
        "We do not hold any personal data about you. Your ticket has been closed."
    ),
    "as you asked": "As you asked us to do, we have deleted your personal data.",
}


@pytest.mark.parametrize("text", STILL_AN_ANSWER.values(), ids=STILL_AN_ANSWER.keys())
def test_a_clear_answer_is_still_read_confidently(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert reading.kind in (c.REMOVED, c.NO_DATA) and reading.confident, reading


# A confident "refused" makes Autopilot send a formal complaint, and a confident "wants ID"
# makes it push back. A reply that doesn't say so must never be read that way with confidence.
NOT_A_REFUSAL_OR_ID_REQUEST = {
    "says it has not refused": (
        c.REFUSED,
        "We have not refused your request. We are still working on it.",
    ),
    "nothing to delete, not a refusal": (
        c.REFUSED,
        "We are unable to delete data for people who are not customers, because we hold none.",
    ),
    "what they would do if they refused": (
        c.REFUSED,
        "We never decline a request without giving reasons. Yours is with our privacy team.",
    ),
    "says it has not rejected": (c.REFUSED, "We have not rejected your request."),
    "says it is not excessive": (c.REFUSED, "Your request is not manifestly excessive."),
    "if they were unable": (c.REFUSED, "If we are unable to comply, we will explain why."),
    "ID check finished": (c.ID_REQUESTED, "Identity verification is complete."),
    "ID check passed": (c.ID_REQUESTED, "Your identity check was successful."),
    "ID only if needed later": (
        c.ID_REQUESTED,
        "If we need proof of identity we will contact you.",
    ),
    "no ID wanted": (
        c.ID_REQUESTED,
        "There is no need to verify your identity for this request. We are dealing with it.",
    ),
    "ID only if needed later, with 'should'": (
        c.ID_REQUESTED,
        "We acknowledge receipt of your request. Should we need any further information to "
        "verify your identity, we will contact you.",
    ),
    "may need ID": (
        c.ID_REQUESTED,
        "We acknowledge receipt of your request. We may need to verify your identity and will "
        "contact you if so.",
    ),
    "might ask for ID": (
        c.ID_REQUESTED,
        "We have received your request. We might ask you for proof of identity at a later stage.",
    ),
}


@pytest.mark.parametrize(
    ("kind", "text"), NOT_A_REFUSAL_OR_ID_REQUEST.values(), ids=NOT_A_REFUSAL_OR_ID_REQUEST.keys()
)
def test_a_reply_that_is_not_a_refusal_or_an_id_request_never_reads_as_a_sure_one(kind, text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert not (reading.kind == kind and reading.confident), reading


STILL_A_REFUSAL_OR_ID_REQUEST = {
    "refused": (c.REFUSED, "We are unable to comply with your request to erase your data."),
    "declined": (c.REFUSED, "We decline your request as we rely on legitimate interests."),
    "refused, not a customer excuse": (
        c.REFUSED,
        "We refuse your request. We do not delete data unless you are a customer.",
    ),
    "passport": (c.ID_REQUESTED, "We need a copy of your passport."),
    "verify": (
        c.ID_REQUESTED,
        "Before we can proceed we need to verify your identity. Please send photo ID.",
    ),
    "cannot until verified": (
        c.ID_REQUESTED,
        "We cannot delete your data until you verify your identity with a driving licence.",
    ),
}


@pytest.mark.parametrize(
    ("kind", "text"),
    STILL_A_REFUSAL_OR_ID_REQUEST.values(),
    ids=STILL_A_REFUSAL_OR_ID_REQUEST.keys(),
)
def test_a_real_refusal_or_id_request_is_still_read_confidently(kind, text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert reading.kind == kind and reading.confident, reading


def test_saying_it_is_not_a_processor_is_not_a_sure_processor_reply():
    """A sure "another company controls your data" has Autopilot write to the company named
    and close this case as holding nothing."""
    reading = c.classify(
        "Re",
        "We are not acting as a data processor here. We refuse your request. Our client list "
        "is confidential; complaints to complaints@retail.example.",
    )
    assert not (reading.kind == c.PROCESSOR and reading.confident), reading


def test_only_an_address_given_for_the_controller_is_kept_as_one():
    reading = c.classify(
        "Re",
        "We act as a data processor on behalf of our clients. Please contact the controller, "
        "Retail Ltd, at privacy@retail.example.\n\nSent through HelpDesk: questions to "
        "privacy@helpdesk.example.",
    )
    assert reading.kind == c.PROCESSOR and reading.confident
    assert reading.controllers == ("privacy@retail.example",)
    assert set(reading.addresses) == {"privacy@retail.example", "privacy@helpdesk.example"}


# A sure "they are taking their extension" moves the deadline two months by itself.
NOT_AN_EXTENSION = {
    "what the law allows, in an acknowledgement": (
        "The law allows us to extend the time limit by a further two months where requests "
        "are complex. We will respond within one month."
    ),
    "only that they may": (
        "We may need to extend the deadline by two months if your request proves complex."
    ),
    "could, in some cases": (
        "We aim to reply within one month. In some cases we can extend this period by a "
        "further two months."
    ),
}


@pytest.mark.parametrize("text", NOT_AN_EXTENSION.values(), ids=NOT_AN_EXTENSION.keys())
def test_saying_an_extension_is_possible_is_not_taking_one(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert not (reading.kind == c.EXTENDED and reading.confident), reading


@pytest.mark.parametrize(
    "text",
    [
        "Due to the complexity of your request we need a further two months.",
        "We are extending the response period by two months under Article 12(3).",
        "Because of the number of requests we have received, we will need an additional two "
        "months to respond to yours.",
        # Taking it, and saying why they may: the second sentence doesn't undo the first.
        "We are extending the time limit by a further two months. The law allows us to extend "
        "it where requests are complex.",
        "Due to the complexity of your request we need a further two months. If we can reply "
        "sooner, we will.",
    ],
)
def test_taking_an_extension_is_still_read_confidently(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert reading.kind == c.EXTENDED and reading.confident, reading


# "Just confirming they got it" and "an automatic reply" are filed away without a word to the
# person, and the company's time limit runs on. So such a reply must hold nothing they need.
MORE_THAN_AN_ACKNOWLEDGEMENT = {
    "asks for the account number": (
        "Thank you for your email. We have received your request. To proceed, please reply "
        "with your account number and the email address you registered with."
    ),
    "only takes requests through a portal": (
        "We acknowledge receipt of your request. Please note that we only accept such requests "
        "through our online portal; requests sent by email will not be actioned."
    ),
    "wants a form back by post": (
        "We have received your request and will respond within 30 days. Before we can start, "
        "you must complete the attached form and return it by post."
    ),
    "points to another address": (
        "Thank you for contacting us. Your request has been logged. Unfortunately this address "
        "is not monitored for privacy matters. Please write to our Data Protection Officer at "
        "dpo@acme.example."
    ),
    "wants a phone call": (
        "Thank you for your message. We have received your request. Please call us on 0800 000 "
        "000 to complete your request."
    ),
    "will do nothing": (
        "We have received your request. As you are not a customer, we will take no further action."
    ),
    "wants a fee": "We acknowledge your request. A fee of 10 pounds is payable before we proceed.",
    "will close it unless answered": (
        "We have received your request. We will close this request if we do not hear from you "
        "within 7 days."
    ),
    "has closed it": "We have received your request. Your request has been closed.",
    "nobody will read it": (
        "Thank you for getting in touch. We have received your message. This inbox is not "
        "monitored and you will not receive a reply."
    ),
    "considers it closed": (
        "Your request has been received. We consider this matter closed and will not be "
        "corresponding further."
    ),
    "does not answer such requests": (
        "We have received your request. We do not respond to requests of this kind."
    ),
    "wants it sent again": (
        "Thank you for your email, which has been received. Please resend your request from the "
        "email address registered on your account."
    ),
    "has put it on hold": "We have received your request. It has been placed on hold.",
    "needs something first": (
        "We acknowledge receipt of your request. You will need to tell us which of our brands "
        "you have used before we can begin."
    ),
}
AUTOMATIC = "Automatic reply: Erasure request"
AUTOMATIC_BUT_NOT_NOTHING = {
    "the mailbox is no longer read": (
        "This mailbox is no longer monitored. Please send data protection requests to "
        "privacy@acme.example."
    ),
    "no requests by email": (
        "Thank you for your email. Please note we do not process privacy requests by email. "
        "Visit https://acme.example/privacy-request to submit your request."
    ),
    "they have left": (
        "I have left the company. Please contact legal@acme.example for all privacy matters."
    ),
    "away, and write elsewhere": (
        "I am out of the office until 5 January. For data protection requests please email "
        "dpo@acme.example instead; this mailbox is not monitored in my absence."
    ),
    "rejected": "Your request has been rejected because it was not sent from a verified address.",
    "not delivered": (
        "This is an automated response. Your message was not delivered: this address does not "
        "accept incoming email."
    ),
}
STILL_NOTHING_TO_DO = [
    "We acknowledge receipt of your request. We will respond within one month.",
    "Thank you for your request, which we received today. Our team will reply as soon as possible.",
    "Thank you for contacting us. Your request has been logged under reference 48213 and will "
    "be reviewed by our privacy team. If you have any questions in the meantime, please contact "
    "us at privacy@acme.example.",
    "This is an automated response to confirm we have received your email. Please do not reply "
    "to this message, as this mailbox is not monitored. We aim to respond within 30 days.",
    "We have received your request and it is being processed. You do not need to do anything "
    "further.",
    "We acknowledge receipt of your email. Please quote reference 48213 in any future "
    "correspondence.",
    "Your request has been received. Please allow up to one month for a full response. Should "
    "you need any further help, do not hesitate to get in touch.",
    "Thank you for your email. We have received your request and no further action is required "
    "from you at this time.",
    "We acknowledge receipt of your request dated 1 December. We will respond within one "
    "calendar month of receipt. Kind regards, The Privacy Team",
    "Thank you for contacting Acme. This is an automated acknowledgement. A member of our team "
    "will be in touch shortly. Please do not reply to this email.",
    "Your request has been registered with reference number DSR-12345. We will get back to you "
    "within one month. You can read our privacy notice at https://acme.example/privacy.",
    "We have received your email and will reply within 5 working days. If your enquiry is "
    "urgent, please call us on 0800 000 000.",
    "Thank you for your email. We have received your request and passed it to our Data "
    "Protection Officer, who will respond within one month.",
    "We have received your request. There is nothing further you need to do; we will write to "
    "you within one month.",
    "We acknowledge receipt of your request. Our offices will be closed from 24 December to 2 "
    "January, and we will respond as soon as possible after that.",
    "Thank you for your email. We have received your request. If you did not make this request, "
    "please reply to this email to let us know.",
    "We have received your email. If you need to update your request, please reply to this "
    "email quoting your reference number.",
    "We acknowledge receipt of your request. This email and any attachments are confidential. "
    "If you have received this email in error, please contact the sender and delete it.",
    "We acknowledge receipt of your request. We do not accept any liability for the contents "
    "of this email.",
    "Your request has been logged. We do not need anything further from you at this stage.",
    "We have received your request. Please note this mailbox is only monitored during office "
    "hours.",
    "We have received your request. We will only process your personal data for the purpose of "
    "responding to it.",
    "We acknowledge receipt of your request. Your details will not be processed for any other "
    "purpose.",
    "We have received your request. You need take no further action.",
    "We have received your request. Here is what you need to know: we reply within one month.",
    "We acknowledge receipt of your request. There is no fee payable for a request like yours.",
    "We have received your email. We are dealing with a high number of requests, so please bear "
    "with us until we can respond.",
    "We acknowledge receipt of your request. Acme Ltd does not accept liability for the "
    "contents of this email.",
]
STILL_ONLY_AUTOMATIC = [
    "I am out of the office until 5 January and will reply on my return.",
    "I am out of the office until 5 January. For urgent matters please contact my colleague at "
    "jane@acme.example.",
    "Thank you for your email. We have received your request and will reply within one month.",
    "I am on annual leave with limited access to email. I will respond when I am back.",
]


# Since 0.5.4 a receipt is filed only if every sentence in it is known to ask for nothing. These
# ask for nothing either, but no pattern knows them, so the person sees them: showing one costs a
# look, and filing an ask loses the case. Of those filed up to 0.5.3, the ones that changed.
SHOWN_NOW = [
    "Your request has been received. Please allow up to one month for a full response. Should"
    " you need any further help, do not hesitate to get in touch.",
    "Thank you for contacting Acme. This is an automated acknowledgement. A member of our "
    "team will be in touch shortly. Please do not reply to this email.",
    "We have received your email and will reply within 5 working days. If your enquiry is "
    "urgent, please call us on 0800 000 000.",
    "We acknowledge receipt of your request. Our offices will be closed from 24 December to 2"
    " January, and we will respond as soon as possible after that.",
    "Thank you for your email. We have received your request. If you did not make this "
    "request, please reply to this email to let us know.",
    "We have received your email. If you need to update your request, please reply to this "
    "email quoting your reference number.",
    "We acknowledge receipt of your request. We do not accept any liability for the contents "
    "of this email.",
    "We have received your request. Please note this mailbox is only monitored during office "
    "hours.",
    "We have received your request. We will only process your personal data for the purpose "
    "of responding to it.",
    "We acknowledge receipt of your request. Your details will not be processed for any other"
    " purpose.",
    "We have received your request. Here is what you need to know: we reply within one month.",
    "We acknowledge receipt of your request. There is no fee payable for a request like yours.",
    "We have received your email. We are dealing with a high number of requests, so please "
    "bear with us until we can respond.",
    "We acknowledge receipt of your request. Acme Ltd does not accept liability for the "
    "contents of this email.",
    "Please visit our website for more information about how we use personal data.",
    "If you are not the intended recipient, you must not take any action based on it.",
    "We will keep your email in case we need more information.",
    "This service is free of charge and no payment is due.",
    "We will keep your email in case further information is required.",
    "Please visit https://acme.example/help to see our opening hours.",
]


@pytest.mark.parametrize("text", SHOWN_NOW)
def test_a_receipt_with_a_sentence_nobody_knows_is_shown(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", RECEIVED + text)
    assert reading.kind == c.ACKNOWLEDGED and not reading.needs_nothing, reading


@pytest.mark.parametrize(
    "text", MORE_THAN_AN_ACKNOWLEDGEMENT.values(), ids=MORE_THAN_AN_ACKNOWLEDGEMENT.keys()
)
def test_an_acknowledgement_that_asks_refuses_or_redirects_is_not_filed_away(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert not reading.needs_nothing, reading


@pytest.mark.parametrize(
    "text", AUTOMATIC_BUT_NOT_NOTHING.values(), ids=AUTOMATIC_BUT_NOT_NOTHING.keys()
)
def test_an_automatic_reply_with_something_in_it_is_not_filed_away(text):
    reading = c.classify(AUTOMATIC, text)
    assert not reading.needs_nothing, reading


@pytest.mark.parametrize("text", [t for t in STILL_NOTHING_TO_DO if t not in SHOWN_NOW])
def test_a_plain_acknowledgement_still_needs_nothing(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert reading.kind == c.ACKNOWLEDGED and reading.needs_nothing, reading


@pytest.mark.parametrize("text", STILL_ONLY_AUTOMATIC)
def test_a_plain_automatic_reply_still_needs_nothing(text):
    reading = c.classify(AUTOMATIC, text)
    assert reading.needs_nothing, reading


# Found by an independent review of the rules above -----------------------------------------

RECEIVED = "We have received your request. "
STILL_HIDES_SOMETHING = [
    "We won't respond to requests sent by email.",
    "We can't process requests by email.",
    "Requests sent by email won't be actioned.",
    "Requests sent by email cannot be processed.",
    "We are not able to deal with your request.",
    "We have closed your request.",
    "Your request is closed.",
    "Your ticket is now closed.",
    "We will not be taking any further action.",
    "Please visit https://privacy.acme.example/form to submit your request.",
    "Please direct your request to dpo@acme.example.",
    "Privacy requests should be sent to dpo@acme.example.",
    "Requests must be made through our portal.",
    "Please let us know your account number.",
    "Could you confirm the email address on your account?",
    # A courtesy in the same sentence doesn't excuse a real request before it.
    "Please complete the attached form and do not hesitate to call us with questions.",
    "Please send us your account number, as we may need it to find you.",
    "For urgent matters or data protection requests please email dpo@acme.example.",
    "If you wish to contact us about a data protection matter, please email dpo@acme.example.",
]
ONLY_A_FOOTER = [
    "If you have questions, please contact us.",
    "Please contact us if you have any questions.",
    "If you have received this message by mistake, please contact the sender.",
    "You must not copy or disclose this message.",
    "Please note that our offices are closed on bank holidays.",
    "Please keep this email for your records.",
    "Please allow up to one month for a full response.",
    "Please be assured that we take your privacy seriously.",
    "Please quote reference 48213 in any further correspondence.",
    "Please see our privacy policy at https://acme.example/privacy for more details.",
    "Please visit our website for more information about how we use personal data.",
    "You do not need to do anything further.",
    "There is no need to reply to this email.",
    "Please do not reply to this email, as this mailbox is not monitored.",
    "If you have any questions about our privacy policy, please contact us.",
]


@pytest.mark.parametrize("text", STILL_HIDES_SOMETHING)
def test_an_acknowledgement_with_one_of_these_in_it_is_not_filed_away(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", RECEIVED + text)
    assert not reading.needs_nothing, reading


@pytest.mark.parametrize("text", [t for t in ONLY_A_FOOTER if t not in SHOWN_NOW])
def test_an_everyday_footer_does_not_stop_an_acknowledgement_being_filed(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", RECEIVED + text)
    assert reading.kind == c.ACKNOWLEDGED and reading.needs_nothing, reading


@pytest.mark.parametrize(
    "text",
    [
        "We may need a further two months to respond.",
        "It may take up to a further two months.",
        "The law allows an extension of up to two further months for complex requests.",
        "We reserve the right to extend this period by a further two months.",
        "Please note the period may in complex cases be extended by two months.",
    ],
)
def test_more_ways_of_saying_an_extension_is_only_possible(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert not (reading.kind == c.EXTENDED and reading.confident), reading


@pytest.mark.parametrize(
    ("kinds", "text"),
    [
        ((c.ID_REQUESTED, c.INFO_REQUESTED), "We don't need you to verify your identity."),
        ((c.ID_REQUESTED, c.INFO_REQUESTED), "We may contact you to verify your identity."),
        (
            (c.ID_REQUESTED, c.INFO_REQUESTED),
            "If necessary, we will ask you to verify your identity.",
        ),
        ((c.ID_REQUESTED, c.INFO_REQUESTED), "You may be asked to verify your identity."),
        ((c.ID_REQUESTED, c.INFO_REQUESTED), "You may be required to provide proof of identity."),
        ((c.PROCESSOR,), "We aren't acting as a data processor here."),
        ((c.PROCESSOR,), "We don't act as a data processor."),
        ((c.REFUSED,), "We haven't refused your request."),
        ((c.REFUSED,), "We aren't refusing your request; we are still working on it."),
    ],
)
def test_the_opposite_or_the_merely_possible_is_never_a_sure_reading(kinds, text):
    """Each of these sure readings makes Autopilot write something by itself: a push-back on
    an ID request, a letter to another company, a formal complaint."""
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert not (reading.kind in kinds and reading.confident), reading


# Found by the review of the rules above ------------------------------------------------------

CLOSED_OR_REJECTED = [
    "Your request 48213 has been closed.",
    "Your request (ref 48213) has been closed.",
    "Ticket #48213 has been closed.",
    "Your erasure request has now been closed.",
    "Your enquiry has since been closed.",
    "Both of your requests have been closed.",
    "Your requests have been rejected.",
    "Your application has been rejected.",
    "Your request has been automatically closed.",
    "Your request has been marked as closed.",
    "We've closed your request.",
    "We\u2019ve closed your request.",
    "We have closed ticket 48213.",
    "We have closed it.",
    "Your request 48213 is closed.",
    # Only the offices are let off, not a request sent to one.
    "Your request to our offices has been closed.",
    "Our offices have been closed for the holiday and your request has been closed.",
]
A_COURTESY_EXCUSES_NO_REAL_REQUEST = [
    "To track your request, please provide your account number.",
    "To view your data, please send us your customer number.",
    "To check your records, please complete the attached form.",
    "For further information to be located, please provide your date of birth.",
    "If you do not receive a reply, please send your request to dpo@acme.example.",
    "If you need any data deleted, please submit the attached form.",
    "If you want any data erased, please log in and submit a ticket.",
    "If you have any other accounts, you must complete a form for each.",
    "Please contact our privacy team at dpo@acme.example to make this request, or this address "
    "for any queries.",
    "Please call us to check your records.",
    # A footer line with no full stop doesn't excuse the line after it.
    "For more information visit https://acme.example\nPlease complete the attached form and "
    "return it to us.",
    "If you have questions call 0800 000 000\nPlease send your account number to dpo@acme.example",
    "If you have questions call 0800 000 000\nPlease contact dpo@acme.example",
    "Your customer number is required before we process your request.",
    "A signed form is required before we begin.",
    "Your account number must be given before we start.",
]
SAID_ANOTHER_WAY = [
    "We'll need your account number.",
    "We\u2019ll need you to complete a form.",
    "You'll need to complete a form.",
    "You\u2019ll have to log in.",
    "We're not able to process requests by email.",
    "We\u2019re unable to respond to requests sent by email.",
    "We've not been able to process your request.",
    "We won't be able to deal with your request.",
    "We are unable to assist with your request.",
    "We cannot help with this request.",
    "We can't action this.",
    "This mailbox isn't monitored.",
    "This inbox is not monitored; privacy requests go to dpo@acme.example.",
    "Your request hasn't been accepted.",
    "Your request will be deleted unless you confirm within 7 days.",
    "You should send your request to dpo@acme.example.",
    "You can only make this request by post.",
    "Please visit https://acme.example/privacy to exercise your rights.",
    "Please use the link below to delete your account.",
    "Please reply with your date of birth and do not hesitate to call us.",
    "Please reply with your account number, as we may need it to find you.",
]


@pytest.mark.parametrize(
    "text", CLOSED_OR_REJECTED + A_COURTESY_EXCUSES_NO_REAL_REQUEST + SAID_ANOTHER_WAY
)
def test_a_reply_that_closes_asks_or_redirects_is_shown_however_it_is_worded(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", RECEIVED + text)
    assert not reading.needs_nothing, reading


@pytest.mark.parametrize(
    "text",
    [
        "If you have any questions about your request,\nplease contact us.",
        "Should you have any questions, please send us an email.",
    ],
)
def test_a_courtesy_still_excuses_getting_in_touch_and_logging_in(text):
    """Also when the email wraps its lines."""
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", RECEIVED + text)
    assert reading.needs_nothing, reading


PROCESSOR_REPLY = "We act as a data processor for our business partners. "


@pytest.mark.parametrize(
    "text",
    [
        "Please contact the controller, Retail Ltd, at privacy@retail.example.",
        "Please contact our client Retail Ltd at privacy@retail.example.",
        "Please contact the relevant controller at privacy@retail.example.",
        "The controller is Retail Ltd (privacy@retail.example).",
        "The data controller for your information is Retail & Sons Ltd: privacy@retail.example",
        "Our customer is Retail Ltd, email privacy@retail.example.",
    ],
)
def test_a_controller_named_with_its_address_is_kept(text):
    reading = c.classify("Re", PROCESSOR_REPLY + text)
    assert reading.kind == c.PROCESSOR and reading.confident
    assert reading.controllers == ("privacy@retail.example",)


@pytest.mark.parametrize(
    "text",
    [
        "Dear customer, tickets are handled for us by HelpDesk (privacy@helpdesk.example).",
        "Customers can reach our ticketing provider at help@helpdesk.example.",
        "Customer happiness desk: help@helpdesk.example",
        "Customer-service: help@helpdesk.example",
        "Customer & client services: help@helpdesk.example",
        "Please contact our Customer Contact Centre at help@helpdesk.example.",
        "Please contact our customer Support Desk at help@helpdesk.example.",
        "Please contact the relevant controller\nThis message was sent through HelpDesk, "
        "privacy@helpdesk.example",
        "We are not the controller; our sub-processor HelpDesk (privacy@helpdesk.example) stores "
        "the ticket.",
        "The controller is served by HelpDesk (privacy@helpdesk.example).",
        "The controller is Retail Ltd and tickets are kept by Stacks, privacy@helpdesk.example.",
        "This email was sent to customers of Acme by no-reply@mailer.example.",
        "The controller is Retail Ltd (no-reply@retail.example).",
        "The controller is Retail Ltd, notifications@mailer.example",
        "You can complain about the controller to the regulator at casework@watchdog.example.",
        "Please contact our client Retail Ltd at retail.ltd@gmail.com.",
        "Please contact our client Retail Ltd at retail.ltd@yahoo.co.uk.",
        "Please contact our client Retail Ltd at retail.ltd@proton.me.",
        "The controller is Retail Ltd (privacy@retail.example) and Shop plc.",
    ],
)
def test_an_address_not_plainly_the_controllers_is_not_kept_as_one(text):
    assert c.classify("Re", PROCESSOR_REPLY + text).controllers == ()


@pytest.mark.parametrize(
    "text",
    [
        "We're extending the deadline by two months if we're unable to finish. We'll reply "
        "within one month.",
        "We've extended nothing: it's possible we'll need a further two months. We\u2019ll "
        "respond within a month.",
    ],
)
def test_a_contraction_does_not_hide_that_they_still_mean_to_answer_in_the_month(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert not (reading.kind == c.EXTENDED and reading.confident), reading


# Found by the second review ------------------------------------------------------------------

IN_THIS_CASE_IS_AN_ASK = [
    "In this case we need your account number.",
    "In your case we need a signed form.",
    "In such a case we require your date of birth.",
    "In this case we will need some more information.",
    "This is where we need your account number.",
    # "Will" and "still" say they do need it, whatever comes before.
    "Please check where we still need your date of birth.",
    "We are at the stage where we will need some more information.",
    "Please check where we will need some more information.",
    "It is unclear if we will need some more information.",
    "Just in case we will need some more information.",
]
WONT_DO_IT = [
    "We cannot delete your data.",
    "We will not delete your data.",
    "We won't be deleting your data.",
    "We cannot comply with your request.",
    "We cannot fulfil your request.",
    "We can't act on your request.",
    "We cannot proceed with your request.",
    "We cannot proceed without your account number.",
    "Your request could not be processed.",
    "Your request couldn't be completed.",
    "Your request 48213 could not be actioned.",
    "We no longer accept requests by email.",
]
CLOSED_IN_OTHER_WORDS = [
    "We are closing your request.",
    "We're now closing this ticket.",
    "This ticket is being closed.",
    "We closed your request.",
    "We will therefore close your request.",
    "Your request will be automatically closed in 7 days.",
    "We have decided to close your request.",
    "Your request has been denied.",
    "Your request has been dismissed.",
    "Your request has been refused.",
    "Your request has been withdrawn.",
    "Your request has been archived.",
    "Your request was refused.",
    "Your ticket has been resolved.",
    "Your ticket has been marked as solved.",
    "We have marked your request as closed.",
    "We have marked your ticket as resolved.",
    "Your request to our offices has been closed for inactivity.",
]
ASKED_IN_OTHER_WORDS = [
    "Please click the link below to continue.",
    "Please follow the link below.",
    "Please verify your email address by replying to this email.",
    "Please use our privacy form.",
    "Please visit https://acme.example/erase.",
    "Please go to https://acme.example/erase.",
    "To exercise your rights, please visit our website.",
    "We would need your account number.",
    "We'd need your account number.",
    "We will also need your date of birth.",
    "Could you reply with your account number?",
    "Please give us your account number.",
    "Please share your account number.",
    "Please upload your documents to our portal.",
    "Please sign the attached form.",
    "Please include your account number in your reply.",
    "Please quote your account number in your reply.",
    "Please ensure you send your account number.",
    "Please, send us your account number.",
    "Further information is required.",
    "Your request is incomplete.",
    "Privacy requests are handled at https://acme.example/privacy.",
    "Privacy requests can be made at https://acme.example/privacy.",
    "If you have any questions, please send us an email with your account number.",
    # A courtesy has to come first to excuse these.
    "Please log in to your account if you have any questions.",
    "Please let us know your account number if you have any questions.",
    # Only the two lines together say it.
    "Requests to\nOur mailbox are not read.",
]


# What they will do themselves ("before we process your request we will check our records") and
# "there is nothing you need to do" ask for nothing. But the same words can have an ask between
# them or after them.
AN_ASK_INSIDE_WORDS_THAT_ASK_FOR_NOTHING = [
    "Before we process your request we need your account number and we will check our records.",
    "Before we process your request please send your account number and we will check our systems.",
    "Before we proceed please fill in the attached form and we will review our records.",
    "Before we process this could you confirm your date of birth so we will search our records.",
    "Before we process anything a fee of 10 pounds is payable and we will check our files.",
    "There is nothing you have to do other than reply with your account number.",
    "There is nothing you have to do except confirm your address.",
    "There is nothing you have to do once you have returned the attached form.",
    "There is nothing further that you have to do apart from sending your ID.",
    "There is nothing you need to do except send your account number.",
    "There is nothing you need to do but you must send your account number.",
]
# "Nothing you have to do" says nothing about what came before it or comes after it, and
# "we will" can go on to anything. (Only "nothing you need to do" is taken out of the way.)
NOTHING_TO_DO_BESIDE_AN_ASK_OR_A_REFUSAL = [
    "Provided you have replied with your date of birth, there is nothing more you have to do.",
    "After you verify your email there is nothing else you have to do.",
    "As soon as you confirm your address there is nothing further you have to do.",
    "Until your identity is confirmed there is nothing you have to do.",
    "Unless you still want us to go ahead, there is nothing you have to do.",
    "Your request was unsuccessful and there is nothing you have to do.",
    "We are keeping your data and there is nothing you have to do.",
    "There is nothing you have to do and we shall retain your records.",
    "There is nothing you have to do, we shall treat your request as withdrawn.",
    "There is nothing you have to do; we will wait for your completed form.",
    "There is nothing you have to do; we will charge a fee of ten pounds.",
    "There is nothing you have to do.\nJust reply YES to go ahead.",
]
# A reason to get in touch excuses a bare "please contact us at...", and nothing after it.
MORE_THAN_GETTING_IN_TOUCH = [
    "To check your request please email your date of birth to dpo@acme.example.",
    "If you do not hear from us please contact dpo@acme.example to restart your request.",
    "To view your request please log in and approve it.",
    "To view your request please log in within 14 days or it will lapse.",
    "If you do not receive a link, please log in and make the request there.",
    "To manage your preferences, please log in and choose delete my account.",
    "To check this request came from you, please reply to this email.",
    "For more information please log in; you must contact dpo@acme.example within 7 days.",
    "Before we process your request we will check our records once you have sent us your "
    "account number.",
    "Before we process it we will check our records against the ID you send us.",
    "Our offices have been closed since March 2026.",
    "Our offices have been closed from today.",
    "Our offices have been closed for the last year.",
    # The reason has to run straight into the "please": more words can turn it into an ask.
    "If you do not receive our form please contact dpo@acme.example.",
    "To manage your preferences and delete your data, please log in.",
    "To check the request is yours please call us.",
    "To check your request is genuine please contact us.",
    "To see this request through please call us on 0100 000000.",
    "For further information needed to find you, please reply.",
    "For more details of what we need from you please log in.",
    "For further information we need from you, please log in.",
    "For any enquiries about deletion please log in.",
]
# A reason to get in touch makes "please contact us" a footer. It doesn't make "you must" one,
# and "to see your data" is the request itself, not a reason.
A_REASON_FIRST_EXCUSES_NO_MUST = [
    "If you do not hear from us you must contact dpo@acme.example.",
    "For more information you must reply with your account number.",
    "To view your data you must log in and accept the terms.",
    "To see your data please contact dpo@acme.example.",
]
# Their door being shut for a holiday is no news. Shut for good, or shut and not dealing with
# requests, is.
SHUT_FOR_MORE_THAN_A_HOLIDAY = [
    "Our offices have been closed over Christmas and will not process requests.",
    "Our offices have been closed for good.",
    "Our office has been closed since January as the company has ceased trading.",
    "Our offices have been closed from May and all requests rejected.",
    "Our offices have been closed for the foreseeable future, so requests are not being handled.",
    "Our offices have been closed over Christmas we cannot respond to emails.",
    "Our offices have been closed until further notice.",
    "The telephone lines have been closed until it is resubmitted.",
]


@pytest.mark.parametrize(
    "text",
    IN_THIS_CASE_IS_AN_ASK
    + WONT_DO_IT
    + CLOSED_IN_OTHER_WORDS
    + ASKED_IN_OTHER_WORDS
    + AN_ASK_INSIDE_WORDS_THAT_ASK_FOR_NOTHING
    + A_REASON_FIRST_EXCUSES_NO_MUST
    + NOTHING_TO_DO_BESIDE_AN_ASK_OR_A_REFUSAL
    + MORE_THAN_GETTING_IN_TOUCH
    + SHUT_FOR_MORE_THAN_A_HOLIDAY,
)
def test_an_acknowledgement_that_refuses_closes_or_asks_in_other_words_is_shown(text):
    """Shown, and no more than that: a surer "refused" would have Autopilot complain."""
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", RECEIVED + text)
    assert not reading.needs_nothing, reading
    assert not (reading.kind == c.REFUSED and reading.confident), reading


@pytest.mark.parametrize(
    "text",
    [
        "If we need more information, we will be in touch.",
        "Should we need more information, we will be in touch.",
        "Where we need more information, we will be in touch.",
        "No further information is required.",
        "Your request will be resolved within one month.",
        "If further information is required, we will be in touch.",
        "We will contact you if any further information is needed.",
        "Where further information is required, we will be in touch.",
        "There is nothing further you need to do.",
        "Please follow the link below to view our privacy notice.",
        "Please quote your reference number in any correspondence.",
        "Please click here to read our privacy notice.",
    ],
)
def test_words_that_only_look_like_an_ask_are_still_filed(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", RECEIVED + text)
    assert reading.needs_nothing, reading


# These footers were filed without a word while narrower excuses stood: a reason to get in touch
# first ("for more information, please..."), what the company will do itself ("before we process
# your request we will check our records") and offices shut for a holiday. Five reviews each found
# an ask, a refusal or a closure that one of those excuses let through, so the excuses are gone
# and these harmless replies are shown. Showing one costs a look; filing an ask loses the case.
NO_LONGER_EXCUSED = [
    "For more information, please contact us at help@acme.example.",
    "For any queries, please email help@acme.example.",
    "If you do not hear from us within one month, please contact us.",
    "Before we process your request we will check our records.",
    "Our offices have been closed for the holiday.",
    "To view your ticket, please log in at https://help.acme.example.",
    "To follow your request, please sign in at https://help.acme.example.",
    "Before we begin, we will check our records.",
    "Before we process your request, we will review our systems.",
    "Before we proceed with it we will search our records.",
    "Our offices have been closed over Christmas.",
    "Our offices have been closed until 2 January.",
    "Our offices have been closed from 24 December to 2 January.",
    "Our office has been closed over Christmas and New Year.",
    "The phone lines have been closed for the weekend.",
    "Please note that our offices have been closed for the bank holiday.",
    "To track your request, please log in at https://help.acme.example.",
    "To check the status of your request, please call us on 0800 000 0000.",
    "For more information, please email us at help@acme.example or visit our website.",
    "If you do not hear from us within one month, please contact us again.",
    "If you do not hear from us within one month, please email us.",
    "For more information, please visit https://acme.example.",
    "If you do not receive a response within one month, please let us know.",
]
# What the last review of those excuses found: all of these were filed.
HID_BEHIND_AN_EXCUSE = [
    "To track your request, please email your date of birth to us and please log in.",
    "For more information please email your date of birth, or please log in.",
    "For any queries please call us once you have your ID ready, or please log in.",
    "If you do not hear from us please contact dpo@acme.example again to restart, or please "
    "log in.",
    "To view your request please log in by 14-01-2027.",
    "To view your request, please log in or sign.",
    "For more information please email us your account.",
    "For more information please email us your email and phone.",
    "To view your request, please log in/verify.",
    "Your request was unsuccessful; for more information please contact us.",
    "We have kept your data; for further information please contact us.",
    "Your identity is unconfirmed; for more information please contact us.",
    "Before we process your completed form we will check our records.",
    "Before we process your ID we will check our records.",
    "Before we proceed with your fee we will check our records.",
    "Before we begin we will check our requirements.",
    "If you do not hear from us please contact dpo@acme.example.",
    "To view your request, please reply.",
    "To manage your request, please log in at https://acme.example/privacy/verify.",
    "To view this request please contact dpo@acme.example.",
    "Our offices have been closed for 300 days.",
    "Our offices have been closed until 2030.",
    "Our offices have been closed for 52 weeks.",
    "Our offices have been closed for the new year and season.",
]


# "By mistake" and "you must not" are footers only about the message itself ("if you have
# received this by mistake...", "you must not copy or disclose this message"). Anywhere else
# they say the request went to the wrong place, or forbid something.
NOT_ABOUT_THE_MESSAGE = [
    "You contacted us by mistake, please write to dpo@retail.example.",
    "Your email came to us by mistake, please contact Retail Ltd at dpo@retail.example.",
    "You have written to us by mistake; please contact Retail Ltd.",
    "This was sent to the wrong team by mistake, please email dpo@acme.example.",
    "Your request was sent to us in error, please contact dpo@acme.example.",
    "You must not use this address for requests.",
    "You must not send requests to this address.",
    "You must not contact us by email about this.",
    "You must not ignore this message.",
    "You must not use this email address for requests.",
    "You must not use this email for data requests.",
    "You must not forward requests to this mailbox.",
    "You must not share this address or send requests to it.",
    "You must not use or write to this address about deletion.",
    "You must not rely on this email as confirmation that your data will be deleted.",
    "If you have reached us by mistake, please contact Retail Ltd.",
    "If this request reached us in error, please write to dpo@retail.example.",
    "If this was sent to us in error please contact dpo@retail.example.",
]
STILL_ABOUT_THE_MESSAGE = [
    "If you have received this email in error, please contact the sender and delete it.",
    "If you have received this message by mistake, please contact the sender.",
    "If this email has reached you by mistake, please contact the sender.",
    "You must not copy or disclose this message.",
    "You must not copy, disclose or use this message.",
    "You must not use the information in this email.",
    "You must not forward this email.",
    "If you are not the intended recipient, you must not read or use this email.",
    "If you are not the intended recipient, you must not take any action based on it.",
    "You must not use, copy or disclose the information in this email.",
    "You must not store or copy this email.",
]


@pytest.mark.parametrize("text", NOT_ABOUT_THE_MESSAGE)
def test_by_mistake_and_must_not_are_footers_only_about_the_message(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", RECEIVED + text)
    assert not reading.needs_nothing, reading


@pytest.mark.parametrize("text", [t for t in STILL_ABOUT_THE_MESSAGE if t not in SHOWN_NOW])
def test_a_confidentiality_footer_is_still_filed(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", RECEIVED + text)
    assert reading.kind == c.ACKNOWLEDGED and reading.needs_nothing, reading


@pytest.mark.parametrize("text", NO_LONGER_EXCUSED + HID_BEHIND_AN_EXCUSE)
def test_a_footer_is_excused_only_by_a_plain_courtesy(text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", RECEIVED + text)
    assert not reading.needs_nothing, reading


@pytest.mark.parametrize(
    "again", ["by email ", "https://acme.example/a, ", "www.acme.example, ", "please log in, "]
)
def test_a_sentence_that_repeats_itself_is_read_at_once(again):
    """One of the excuses took twice as long for each repeat: 10 seconds at 22 of them."""
    text = RECEIVED + "For more information please contact us " + again * 60 + "today."
    began = time.perf_counter()
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert time.perf_counter() - began < 2
    assert not reading.needs_nothing, reading


@pytest.mark.parametrize(
    "text",
    [
        # A capital letter must not let the company's name swallow the start of the mailbox.
        "Please contact our client Retail Ltd Support@helpdesk.example.",
        "Please contact our client Retail Ltd NoReply@retail.example.",
        "Please contact our client Retail Ltd Help@retail.example.",
        # A shared help-desk service: the part that names the company is only a subdomain.
        "Please contact our client Retail Ltd at privacy@retail.helpdesk.example.",
        "Please contact our client Retail Ltd at retail@zendesk.com.",
        "Please do not contact our client Retail Ltd at privacy@retail.example.",
        "Please don't contact our client Retail Ltd at privacy@retail.example.",
        "You can't contact our client Retail Ltd at privacy@retail.example.",
        "You cannot contact our client Retail Ltd at privacy@retail.example.",
        "You should not contact our client Retail Ltd at privacy@retail.example.",
        "There is no need to contact our client Retail Ltd at privacy@retail.example.",
        "Please contact the controller via support@helpdesk.example.",
        "Please contact the controller at casework@watchdog.example.",
        "Please contact the client at hello@helpdesk.example.",
        "Please contact the client at customer.care@helpdesk.example.",
        "The controller is Retail Ltd (privacy@retail.example); Shop plc is a joint controller.",
        "The controller is Retail Ltd (privacy@retail.example). Shop plc is also a controller.",
        "The controller is Retail Ltd (privacy@retail.example). Shop plc is another controller.",
        "The controller is Retail Ltd (privacy@retail.example). There are other controllers.",
        "Please contact our client Account Manager at jo@vendor.example.",
        "Please contact our customer Hotline at jo@vendor.example.",
        "Please contact our customer Operations at jo@vendor.example.",
        "Please contact our customer Representative at jo@vendor.example.",
        "Please contact the controller, Data Protection Officer, at acme@vendor.example.",
        "Please contact the controller, EU Representative, at gdpr@vendor.example.",
        "Please contact the controller, ICO, at jo@watchdog.example.",
        "Please contact the controller, Smith & Jones Solicitors, at jo@smithjones.example.",
        # A line of its own, with no full stop before it, is somebody's footer.
        "Please contact the relevant controller\nStacks Ltd privacy@stacks.example",
        *(
            f"The controller is Retail Ltd: retail@{domain}"
            for domain in [
                "mail.com",
                "zoho.com",
                "fastmail.com",
                "tutanota.com",
                "tuta.io",
                "web.de",
                "qq.com",
                "mail.ru",
                "yandex.ru",
                "yandex.com",
                "btinternet.com",
                "sky.com",
                "virginmedia.com",
                "talktalk.net",
                "aol.co.uk",
                "msn.co.uk",
                "hey.com",
                "duck.com",
            ]
        ),
        *(
            f"The controller is Retail Ltd: {local}@retail.example"
            for local in (
                ["mail-no-reply", "automated", "auto", "postmaster", "mailer-daemon", "system"]
            )
        ),
    ],
)
def test_an_address_that_may_be_somebody_elses_is_not_the_controllers(text):
    assert c.classify("Re", PROCESSOR_REPLY + text).controllers == ()


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        (c.REFUSED, "We will decline your request if we're unable to find you."),
        (c.ID_REQUESTED, "We asked for proof of identity. We've now verified your identity."),
    ],
)
def test_a_contraction_does_not_make_a_doubtful_reading_sure(kind, text):
    reading = c.classify("Re: Erasure request [Ref STL-7E571234]", text)
    assert reading.kind == kind and not reading.confident, reading
