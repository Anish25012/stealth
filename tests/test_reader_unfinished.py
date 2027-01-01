"""A promise, a condition, a denial, a question or half an answer never settles a case.

A wrong "they deleted it" is the worst thing Stealth can say. Unsure only costs the person a look.
Made-up wordings."""

import textwrap

import pytest

from stealth.inbox import classifier

NOT_AN_ANSWER = [
    # Promised, or conditional.
    "You will receive an email when your request has been completed.",
    "We will write to you when your data has been deleted.",
    "We will have permanently deleted your data by Friday.",
    "We'll have permanently deleted your data by Friday.",
    "We will email you once your data has been deleted.",
    "We will tell you as soon as your personal data has been erased.",
    "After your data has been deleted, you will get a final email from us.",
    "Until your request has been completed you may still get emails.",
    "Your data should have been deleted by the end of March.",
    "Your personal data is going to have been deleted by Monday.",
    "We expect to have deleted your personal data by Monday.",
    "We aim to have deleted your personal data within 30 days.",
    "We hope to have removed your data by the end of the week.",
    "We are about to have your data erased. Our team will have deleted your data soon.",
    "We plan to have erased your personal data by the end of June.",
    "Your data will soon have been deleted.",
    "Your data is scheduled to be deleted: a note is sent when it has been removed.",
    "Your request to have your personal data deleted from our systems has been completed in "
    "draft and will be carried out next week.",
    "If we find a match, we have deleted your data within 30 days in every case.",
    "Assuming your request is valid, your data has been deleted from the next backup onwards.",
    "Your request was processed and your data will now be deleted.",
    "Your request has been processed and is now with our deletion team.",
    "Your deletion request was processed by our front desk and passed to the privacy team.",
    # Denied.
    "No personal data has been deleted.",
    "None of your data has been deleted.",
    "Nothing has been deleted.",
    "Neither your account nor your data has been deleted.",
    "Your data has never been deleted.",
    "At no point has your data been deleted.",
    "Your data has only been hidden, and has in no way been deleted.",
    "It is incorrect that we have deleted your personal data.",
    "We cannot confirm that your personal data has been deleted.",
    "We are unable to confirm that your data has been deleted.",
    "We have failed to process this: we do not believe your data has been deleted.",
    "Your deletion request was completed without any data being removed.",
    # Asked.
    "Please tell us whether any personal data was found.",
    "Please let us know if any personal data was found.",
    "Has your personal data been deleted?",
    "Was any personal data found?",
    "Can you confirm that we have deleted your personal data?",
    "Which company told you that we have deleted your personal data?",
    "Do you believe we do not hold any personal data about you?",
    "We are asking our supplier whether they have deleted your personal data.",
    # "Any data ... held" is not "none".
    "We are looking for any personal data held about you.",
    "Any personal data found will be sent to you.",
    "We will pass on any personal data held about you.",
    "Please list any records held by us that worry you.",
    "Once we have searched we will tell you if we do not hold any personal data about you.",
    "It is possible that we do not hold any personal data about you.",
    "We may not hold any personal data about you.",
    "It looks as if we might not have any data about you, and a colleague will look again.",
    # Turned down.
    "We have looked at this with our legal team and your removal request has been processed "
    "and declined.",
    "Your deletion request has been processed: unsuccessful.",
    "Your erasure request was processed and denied.",
    "Your deletion request has been processed. The outcome is that it was rejected.",
    "Your deletion request has been completed. We were unable to remove your account.",
    # In part.
    "Your request to have your personal data deleted from our systems has been completed "
    "for marketing records; order records stay for six years.",
    "Your request to have your personal data deleted from our systems has been completed "
    "by our UK team only.",
    "Your data has been deleted from our newsletter list. Your customer account is unaffected.",
    "We have deleted your personal data except your order history.",
    "We have deleted some of your personal data.",
    "We have deleted most of your personal data.",
    "Your personal data has been partially deleted.",
    "We have deleted your personal data, apart from your invoices.",
    "We have suppressed your record. We still use it for fraud checks.",
    "We have deleted your marketing data. Your account data remains.",
    "We have deleted your marketing preferences.",
    "We do not hold any personal data about you other than your account.",
    "We do not hold any personal data about you except for your order history.",
    "We do not hold any marketing data about you, only your orders.",
    "We hold no personal data about you beyond your name and email address.",
    "We hold no data about you apart from this email.",
    "We do not hold any personal data in our marketing system. Our HR system is separate.",
    "We do not process personal data for marketing.",
    "We do not keep personal data for longer than we need to.",
    "We do not store personal data outside the UK.",
    "Your request has been processed.",
    "Please do not send any information held by other companies.",
    "We could not find you in our CRM. Please send your membership number so that we can check "
    "the membership system.",
    # The same again, from a second hunt.
    "We are pleased to confirm we will process your request and that your data has "
    "been deleted will be confirmed separately.",
    "Your deletion request has been received and will be completed within 30 days.",
    "Your data is being deleted.",
    "Your data is in the process of being deleted.",
    "We are working on having your data deleted.",
    "We are arranging for your data to be deleted.",
    "Your data has been marked for deletion.",
    "Your data has been flagged to be removed.",
    "Your data has been queued to be erased.",
    "We have asked our IT team to have your data deleted.",
    "We have started to delete your data; it has been removed from search.",
    "Your account has been removed from view but the record exists in our archive.",
    "In most cases the data has been deleted within 30 days.",
    "Usually your data has been deleted within a week.",
    "Your request can be tracked online and shows as completed when your data has been erased.",
    "You can check online that your data has been deleted.",
    "Please check that your data has been deleted.",
    "Please allow 30 days for your data to have been deleted.",
    "We will confirm that your data has been deleted.",
    "We will confirm deletion of your data has been completed.",
    "You'll be notified that your deletion has been completed.",
    "A confirmation will be sent stating that your data has been erased.",
    "Our aim is that your data has been deleted within 30 days.",
    "If your data has been deleted you will hear from us.",
    "Your data had been deleted but was restored from a backup.",
    "Your data has been deleted, but a copy remains in our archive.",
    "Your request to delete has been completed with the following exceptions: invoices.",
    "With the exception of invoices, we have deleted your personal data.",
    "Except for invoices, your personal data has been deleted.",
    "Apart from your order history, we have deleted your personal data.",
    "We have deleted your personal data where possible.",
    "We have deleted your personal data where we are able to.",
    "We have deleted the personal data that we are not required to keep by law.",
    "We have deleted your data from one of our two systems.",
    "We have removed your phone number from your account.",
    "We have deleted your phone number.",
    "We have removed your email from this campaign.",
    "We have deleted your old account. Your new account needs a separate request.",
    "We hold no sensitive personal data about you.",
    "We do not hold data on your behalf yet.",
    "We do not hold personal data in this mailbox.",
    "We hold no records under this email address. Do you have another?",
    "I do not have information about your request.",
    "We do not have information to share at this time.",
    "We have no data protection officer. Your records are held by the sales team.",
    "We did not find your request. Please send it again.",
    "We could not find your attachment.",
    "We have not located your request in our system.",
    "We were unable to find your message in our inbox, please resend.",
    "We do not have any information on how long this will take.",
    "We do not have details of the deletion yet.",
    "No information was found in your email. Please resend.",
    "There was no information held in the attachment.",
    "You are not in our database as a customer, but we do hold you as a prospect.",
    "We do not hold any data about you but our group company does.",
    "No data will be deleted.",
    "We could not find any reason to delete your data.",
    "We could not identify you.",
    "We cannot tell whether we hold no data.",
    "We have not found any grounds to delete your data.",
    "Did you know that we do not hold any personal data?",
    # From quiet-053.
    "You will receive an email when your request has been completed.",
    "We will write to you when your data has been deleted.",
    "We will let you go through it again before your data has been deleted.",
    "No personal data has been deleted.",
    "None of your data has been deleted.",
    "Nothing in your account has been erased.",
    "Your personal data hasn't been deleted.",
    "Your personal data should have been deleted by the end of March.",
    "Your personal data could be deleted by our team, and has been deleted for others.",
    "Your removal request has been completed for marketing records; order records stay for six "
    "years.",
    "Your removal request has been processed and declined.",
    "Your removal request has been processed. It was unsuccessful.",
    "Your removal request has been completed by our UK team only.",
    "Your removal request has been completed in the UK. Other countries follow.",
    "The first stage of your removal request has been completed.",
    "Your data has been deleted, except for your invoices.",
    "Most of your data has been deleted.",
    "Your data has been deleted from our newsletter list. Your customer account is unaffected.",
    "We have suppressed your record. We still use it for fraud checks.",
    "We have deleted your profile. We continue to process your orders.",
    "Your request has been completed.",  # which request? it doesn't say anything was deleted
    "Your request for our price list has been processed.",
    "We could not find you in our shop. Please send your customer number so that we can check "
    "the other system.",
    # They speak of emails that will stop, or of what will be: the person's to read.
    "We have deleted your personal data. You will not receive any more emails from us.",
    "Your data has been removed and you will receive no further emails from us.",
    "We have cancelled your subscription and your personal data has been deleted.",
    "We have removed your details from our database and added you to our suppression list so "
    "that you will not be contacted again.",
]

ANSWERS = [
    ("We have deleted your personal data from our systems.", classifier.REMOVED),
    ("We've now deleted all of your personal data.", classifier.REMOVED),
    ("Your data has been deleted.", classifier.REMOVED),
    ("Your personal data has been permanently deleted from our systems.", classifier.REMOVED),
    ("Your deletion request has been completed.", classifier.REMOVED),
    ("Your erasure request has been processed.", classifier.REMOVED),
    (
        "Your request to delete your data has been completed. Kind regards, The Privacy Team",
        classifier.REMOVED,
    ),
    ("We no longer hold any of your personal data.", classifier.REMOVED),
    ("We have erased your data. No copies are kept.", classifier.REMOVED),
    (
        "We have deleted your personal data. If you have any questions, please contact us.",
        classifier.REMOVED,
    ),
    (
        "As you asked us to, we have deleted your personal data, including your email address.",
        classifier.REMOVED,
    ),
    (
        "We have deleted your personal data, keeping only your email address on our "
        "suppression list.",
        classifier.REMOVED,
    ),
    (
        "We have deleted your personal data. We cannot delete information held by other companies.",
        classifier.REMOVED,
    ),
    (
        "We have deleted your data. No further action is needed as your request has been "
        "completed.",
        classifier.REMOVED,
    ),
    ("Is there anything else? We hold no personal data about you.", classifier.NO_DATA),
    (
        "We do not hold any personal data about you. Any old data would have been deleted "
        "under our retention policy.",
        classifier.NO_DATA,
    ),
    ("We hold no personal data about you.", classifier.NO_DATA),
    ("We do not hold any personal data about you.", classifier.NO_DATA),
    ("We have searched our systems and no personal data was found.", classifier.NO_DATA),
    ("We searched our records and could not find any data relating to you.", classifier.NO_DATA),
    ("No records were found matching your details.", classifier.NO_DATA),
    ("We were unable to find any record of you.", classifier.NO_DATA),
    ("We did not find any personal data held about you.", classifier.NO_DATA),
    ("Your details are not in our database.", classifier.NO_DATA),
    (
        "We have deleted your personal data from our systems and our suppliers have been "
        "told to do the same.",
        classifier.REMOVED,
    ),
    ("We confirm that all personal data relating to you has been deleted.", classifier.REMOVED),
    (
        "This is to confirm that your account and all associated data have been "
        "permanently deleted.",
        classifier.REMOVED,
    ),
    (
        "Your information has been removed from our database. It may take up to 48 hours "
        "for changes to appear.",
        classifier.REMOVED,
    ),
    (
        "We can confirm your data has been erased from our records, in line with Article 17.",
        classifier.REMOVED,
    ),
    (
        "Following your request, we have now deleted all your personal data. This matter "
        "is now closed.",
        classifier.REMOVED,
    ),
    (
        "We have completed your erasure request and your data has been deleted from all "
        "of our systems.",
        classifier.REMOVED,
    ),
    (
        "Your request has been completed and your data has been deleted. Please do not "
        "reply to this email.",
        classifier.REMOVED,
    ),
    (
        "All of your data has been deleted. If you have any further queries before the "
        "end of the month, let us know.",
        classifier.REMOVED,
    ),
    (
        "We have checked our systems and we do not hold any personal data relating to you.",
        classifier.NO_DATA,
    ),
    (
        "We have carried out a search and have not found any personal data relating to you.",
        classifier.NO_DATA,
    ),
    (
        "We can confirm that we hold no information about you on any of our systems.",
        classifier.NO_DATA,
    ),
    (
        "Having searched our records, no matches were found for the details you gave.",
        classifier.NO_DATA,
    ),
    ("We don't have any records relating to you. Kind regards.", classifier.NO_DATA),
    ("We have no data held under your name or email address.", classifier.NO_DATA),
    ("I have searched and there is no data held on you.", classifier.NO_DATA),
    # From quiet-053.
    (
        "We can confirm that your personal data has been deleted from all of our systems.",
        classifier.REMOVED,
    ),
    ("Your deletion request has been processed. No further action is needed.", classifier.REMOVED),
    ("No further action is required, as your data has been deleted.", classifier.REMOVED),
    ("There is nothing more to do and your data has been permanently erased.", classifier.REMOVED),
    (
        "As requested, we have deleted your account and all associated information.",
        classifier.REMOVED,
    ),
    ("We only held your email address, and it has been deleted.", classifier.REMOVED),
    (
        "Your request has been completed. We have deleted all of your personal data.",
        classifier.REMOVED,
    ),
    ("We no longer hold any of your data.", classifier.REMOVED),
    ("We have searched our records and hold no personal data about you.", classifier.NO_DATA),
    (
        "We do not hold any data about you. Please contact us if you have any questions.",
        classifier.NO_DATA,
    ),
]


@pytest.mark.parametrize("width", [28, 40, 72, 1000])
@pytest.mark.parametrize("text", NOT_AN_ANSWER)
def test_it_is_not_read_as_settled(text, width):
    greeted = f"Hello,\n\n{textwrap.fill(text, width)}\n\nKind regards,\nThe team"
    reading = classifier.classify("Re: Your request", greeted)
    assert not (reading.confident and reading.kind in classifier.SETTLES), reading


@pytest.mark.parametrize(("text", "kind"), ANSWERS)
def test_a_plain_answer_is_still_read_as_one(text, kind):
    reading = classifier.classify("Re: Your request", f"Hello,\n\n{text}\n\nKind regards")
    assert (reading.kind, reading.confident) == (kind, True)
