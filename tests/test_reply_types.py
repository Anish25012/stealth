"""Autopilot and the reply types it learned in v0.3.4: device IDs, web forms, "how do you know us?",
phone numbers with a country code, bounced addresses and companies that only process data."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from stealth import addresses, autopilot, cycle
from stealth.cases import engine
from stealth.cases.state import Status, all_cases, find_case, transition
from stealth.custom import store as custom
from stealth.custom.blocklist import FixedBlocklist
from stealth.custom.policy_fetch import Page
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp, bounce_of
from stealth.inbox import classifier, reread
from tests.helpers import email_broker, registry
from tests.test_lifecycle import NO_SLEEP, START, World, at, go_to

COMPANY = "privacy@acme.example"
LATER = START + timedelta(days=5)

AD_ID = (
    "We do not hold traditional information such as your name or email address. We need your "
    "mobile advertising identifier to act. In the absence of such identifiers, we are unable to "
    "action your request."
)
FORM = "We kindly ask that you visit our Consumer Privacy Request Portal and select an option."
RELATIONSHIP = (
    "We would be happy to help. The first step is to understand what relationship you have with "
    "us. Are you: A) a former or current employee B) a business client? Please tell us."
)
PHONE = (
    "We have checked that your addresses are not stored in our database. We could not process "
    "the phone number because it does not include a country code. Please reply with the number "
    "in international format."
)
PHONE_BILL = (
    "To process your request, we need to verify that you own the phone number you provided. "
    "Please send it with the country code, along with a redacted carrier's bill."
)
REFUSAL = "We decline your request: we rely on legitimate interests to continue processing it."


class Site:
    """A made-up company website: pages by URL, anything else a 404."""

    def __init__(self, pages):
        self.pages = pages
        self.asked = []

    def __call__(self, url):
        self.asked.append(url)
        return Page(url, 200 if url in self.pages else 404, self.pages.get(url, ""))


def privacy_page(address, domain="acme.example", says="Contact our data protection officer at"):
    return {
        f"https://{domain}/": f'<title>{domain}</title><a href="/privacy">Privacy policy</a>',
        f"https://{domain}/privacy": f"<p>{says} {address}.</p>",
    }


class AutoWorld(World):
    """The test world, with Autopilot's website lookups wired in, as in the app."""

    def __init__(self, *args, site=None, lists=None):
        super().__init__(*args)
        self.site = site or Site({})
        self.lists = lists or FixedBlocklist()

    def cycle(self):
        return cycle.run_cycle(
            self.profile,
            self.brokers,
            self.transport,
            self.mailbox,
            sleep=NO_SLEEP,
            lookups=addresses.Lookups(fetch=self.site, blocklist=self.lists),
        )


def make_world(profile, smtp, imap, broker=None, site=None):
    w = AutoWorld(profile, smtp, imap, registry(broker or email_broker("acme")), site=site)
    profile.save_settings(autopilot=True, auto_complaints=False)
    w.cycle()  # the first letter goes
    return w


@pytest.fixture
def world(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        yield make_world(profile, smtp, imap)


def flat(text):
    return " ".join(text.split())


def answer(world, text):
    go_to(LATER)
    world.reply("acme", text, day=LATER)
    return world.cycle()


# An acknowledgement with more in it: shown, never filed away ---------------------------------

PORTAL_ONLY = (
    "We acknowledge receipt of your request. Please note that we only accept such requests "
    "through our online portal; requests sent by email will not be actioned."
)


def test_an_acknowledgement_that_wont_act_on_email_is_shown_not_complained_about(world):
    """Filed as "just confirming they got it", it was never shown, and a month later Autopilot
    complained that the company hadn't answered. It had, with what the person needed to know."""
    report = answer(world, PORTAL_ONLY)
    assert world.case().status is Status.REPLIED  # a reply to read
    assert report.followups == []

    go_to(START + timedelta(days=45))
    report = world.cycle()
    assert report.complaints == []
    assert world.case().status is Status.NEEDS_YOU
    assert len(world.bodies_to(COMPANY)) == 1  # the first letter, and nothing since


def test_a_plain_acknowledgement_still_leaves_the_clock_running(world):
    answer(world, "We acknowledge receipt of your request. We will respond within one month.")
    assert world.case().status is Status.SENT
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == ["acme Ltd"]


def test_an_unsure_acknowledgement_is_not_called_nothing_to_do(world):
    from stealth_app import views

    answer(world, PORTAL_ONLY)
    suggestion = views.suggestion(world.profile, world.case(), {"acme.example"})
    assert suggestion.kind == classifier.ACKNOWLEDGED and not suggestion.confident
    assert "Nothing to do" not in suggestion.advice
    assert "Read it" in suggestion.advice


# Device IDs: held nothing, never a complaint -------------------------------------------------


def test_only_a_device_id_will_do_is_recorded_as_held_nothing(world):
    report = answer(world, AD_ID)
    case = world.case()
    assert case.status is Status.NO_DATA
    assert report.complaints == [] and report.followups == []
    assert len(world.bodies_to(COMPANY)) == 1  # nothing more went to them


def test_a_real_refusal_still_gets_a_complaint_on_autopilot(world):
    report = answer(world, REFUSAL)
    assert report.complaints == ["acme Ltd"]
    assert world.case().status is Status.COMPLAINT_SENT


# Web forms -------------------------------------------------------------------------------------


def test_a_pointer_to_their_form_gets_an_email_is_valid_reply(world):
    deadline = world.case().deadline_on
    report = answer(world, FORM)
    assert report.followups == ["acme Ltd"]
    letter = flat(world.bodies_to(COMPANY)[-1])
    assert "Article 12(2)" in letter and "act on my email request as it stands" in letter
    case = world.case()
    assert case.status is Status.SENT and case.deadline_on == deadline  # the clock didn't move
    assert world.cycle().followups == []  # once a round


def test_a_people_search_form_is_left_to_you(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        world = make_world(profile, smtp, imap, email_broker("acme", category="people-search"))
        report = answer(world, FORM)
        assert report.followups == []
        assert world.case().status is Status.REPLIED


# How do you know us? -----------------------------------------------------------------------------


def test_how_do_you_know_us_gets_an_answer_with_the_first_letters_details(world):
    deadline = world.case().deadline_on
    report = answer(world, RELATIONSHIP)
    assert report.followups == ["acme Ltd"]
    letter = flat(world.bodies_to(COMPANY)[-1])
    assert "I am not aware of any" in letter and "data you received from others" in letter
    assert "Email: test.person@example.org" in letter
    case = world.case()
    assert case.status is Status.SENT and case.deadline_on == deadline


# Phone numbers -----------------------------------------------------------------------------------


def test_a_request_for_the_country_code_gets_the_number_in_international_form(world):
    report = answer(world, PHONE)
    assert world.case().status is Status.NO_DATA  # their answer, recorded as usual
    assert report.followups == ["acme Ltd"]
    letter = flat(world.bodies_to(COMPANY)[-1])
    assert "Phone: +44 7700 900123" in letter
    assert "07700" not in letter
    assert world.case().status is Status.NO_DATA  # giving the number doesn't change that
    assert world.cycle().followups == []  # once
    done = [d for d in autopilot.sent_automatically(world.profile) if d.what == "response"]
    assert "country code" in done[0].detail


def test_a_phone_bill_request_comes_to_you(world):
    report = answer(world, PHONE_BILL)
    assert report.followups == []
    assert world.case().status is Status.ID_REQUESTED
    assert len(world.bodies_to(COMPANY)) == 1


def test_no_phone_number_goes_where_the_first_letter_had_none(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        ad_tech = replace(email_broker("acme"), region="US")  # name and email only
        world = make_world(profile, smtp, imap, ad_tech)
        report = answer(world, PHONE)
        assert report.followups == []
        assert all("Phone:" not in body for body in world.bodies_to(COMPANY))


# A bounced address ---------------------------------------------------------------------------


def bounce(world):
    world.imap.add(bounce_of(world.sent_to(COMPANY).data, COMPANY, day=at(START)))


def test_a_bounce_gets_a_new_address_from_their_own_privacy_page(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page("dpo@acme.example"))
        world = make_world(profile, smtp, imap, site=site)
        bounce(world)
        report = world.cycle()
        assert report.addresses.readdressed == ["acme Ltd"]
        case = world.case()
        assert case.contact == "dpo@acme.example" and case.status is Status.SENT
        assert world.bodies_to("dpo@acme.example")  # the letter went again, to the new address
        assert all(url.startswith("https://acme.example/") for url in site.asked)
        done = [d for d in autopilot.sent_automatically(profile) if d.what == "readdress"]
        assert "privacy@acme.example bounced" in done[0].detail


def test_if_the_new_address_bounces_too_it_comes_to_you(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        world = make_world(profile, smtp, imap, site=Site(privacy_page("dpo@acme.example")))
        bounce(world)
        world.cycle()
        new = "dpo@acme.example"
        world.imap.add(bounce_of(world.sent_to(new).data, new, day=at(START)))
        world.site = Site(privacy_page("privacy@acme.example"))  # only the first, bounced one
        report = world.cycle()
        assert report.addresses.readdressed == [] and report.addresses.held == ["acme Ltd"]
        assert world.case().status is Status.BOUNCED
        assert world.cycle().addresses.held == []  # tried once for that address, not daily


def test_a_bounce_with_no_safe_address_waits_with_the_reason(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page("sales@acme.example", says="Buy from us at"))
        world = make_world(profile, smtp, imap, site=site)
        bounce(world)
        report = world.cycle()
        assert report.addresses.held == ["acme Ltd"]
        assert world.case().status is Status.BOUNCED
        logged = [
            e["payload"]
            for e in events.for_case(profile.conn, world.case().id)
            if e["type"] == addresses.SEARCH_EVENT
        ]
        assert logged and logged[0]["sent"] is False and logged[0]["reason"]


def test_without_autopilot_no_website_is_read(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page("dpo@acme.example"))
        world = make_world(profile, smtp, imap, site=site)
        profile.save_settings(autopilot=False)
        bounce(world)
        world.cycle()
        assert site.asked == [] and world.case().status is Status.BOUNCED


# A processor that names the controller ---------------------------------------------------------


NAMED = (
    "We act as a data processor on behalf of our clients. Please contact the controller, Retail "
    "Ltd, at privacy@retail.example, who decides how your data is used."
)


def test_a_named_controller_is_written_to_with_name_and_email_only(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page("privacy@retail.example", domain="retail.example"))
        world = make_world(profile, smtp, imap, site=site)
        report = answer(world, NAMED)
        assert report.addresses.redirected
        letter = flat(world.bodies_to("privacy@retail.example")[-1])
        assert "Name: Test Person" in letter and "Phone:" not in letter and "Address:" not in letter
        assert world.case().status is Status.NO_DATA  # they only process it for Retail
        assert any(c.broker_id.startswith(custom.PREFIX) for c in all_cases(profile.conn))


def test_a_controller_that_fails_a_check_waits_for_you(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(
            privacy_page("sales@retail.example", domain="retail.example", says="Buy from us at")
        )
        world = make_world(profile, smtp, imap, site=site)
        report = answer(world, NAMED)
        assert report.addresses.redirected == [] and report.addresses.held == ["acme Ltd"]
        assert world.case().status is Status.REPLIED
        assert custom.held_for_you(profile)
        assert answer(world, "Thanks").addresses.held == []  # not retried every day


FOOTER = (
    "We act as a data processor. Please contact the relevant controller.\n\n"
    "This message was sent through HelpDesk. Questions about this service? Write to "
    "privacy@helpdesk.example."
)


def test_an_address_in_the_small_print_is_not_the_controller(profile):
    """A processor's reply that names no controller, sent through a help-desk service whose
    address is in the footer. That service isn't who controls the data: nothing goes to it,
    and the case isn't settled on the strength of it."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page("privacy@helpdesk.example", domain="helpdesk.example"))
        world = make_world(profile, smtp, imap, site=site)
        report = answer(world, FOOTER)
        assert report.addresses.redirected == []
        assert world.bodies_to("privacy@helpdesk.example") == []
        assert world.case().status is Status.REPLIED  # yours to read
        assert site.asked == []  # and Stealth didn't go looking


def test_a_controller_named_among_other_companies_addresses_is_left_to_you(profile):
    """Two other companies' addresses in one reply: which of them controls the data is a
    judgement, and a wrong guess sends the person's name to a stranger. So nothing goes."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page("privacy@retail.example", domain="retail.example"))
        world = make_world(profile, smtp, imap, site=site)
        report = answer(
            world,
            NAMED + "\n\nThis message was sent through HelpDesk. Questions about this "
            "service? Write to privacy@helpdesk.example.",
        )
        assert report.addresses.redirected == [] and site.asked == []
        assert world.bodies_to("privacy@helpdesk.example") == []
        assert world.bodies_to("privacy@retail.example") == []
        assert world.case().status is Status.REPLIED  # yours to read


NOT_THE_CONTROLLERS_ADDRESS = {
    "a support line beside the real controller": (
        "We act as a data processor. The data belongs to Retail Ltd. Write to them at "
        "privacy@retail.example. For customer support with this ticket email "
        "help@helpdesk.example."
    ),
    "only a customer service line": (
        "We are only a data processor. Please contact the relevant controller.\n\n"
        "Customer service: help@helpdesk.example"
    ),
    "only a client services line": (
        "We act as a data processor for other companies. Client services team: "
        "help@helpdesk.example"
    ),
}


@pytest.mark.parametrize(
    "text", NOT_THE_CONTROLLERS_ADDRESS.values(), ids=list(NOT_THE_CONTROLLERS_ADDRESS)
)
def test_a_support_address_is_never_written_to_as_the_controller(profile, text):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page("help@helpdesk.example", domain="helpdesk.example"))
        world = make_world(profile, smtp, imap, site=site)
        report = answer(world, text)
        assert report.addresses.redirected == [] and site.asked == []
        assert world.bodies_to("help@helpdesk.example") == []
        assert world.case().status is Status.REPLIED


NOT_PLAINLY_THE_CONTROLLER = {
    "a help desk that handles their tickets": (
        "Please contact the relevant controller.\n\nDear customer, tickets are handled for us by "
        "HelpDesk (privacy@helpdesk.example)."
    ),
    "a contact line, and a controller given by its website": (
        "The controller is Retail Ltd (https://retail.example/privacy).\n\nCustomer contact: "
        "help@helpdesk.example"
    ),
    "one of two companies, the other given by its website": (
        "Please contact the controller, Stacks Ltd, at privacy@helpdesk.example. Shop plc also "
        "holds it: https://shop.example/privacy"
    ),
    "one of two companies, the other given by a bare web name": (
        "Please contact the controller, Stacks Ltd, at privacy@helpdesk.example. Shop plc also "
        "holds it, see www.shop.example."
    ),
}


@pytest.mark.parametrize("listed", [False, True], ids=["unknown", "on Stealth's list"])
@pytest.mark.parametrize(
    "text", NOT_PLAINLY_THE_CONTROLLER.values(), ids=list(NOT_PLAINLY_THE_CONTROLLER)
)
def test_only_a_plainly_named_controller_is_written_to(profile, text, listed):
    """A wrong guess sends the person's name to a stranger, and closes this company's case as
    "held nothing". A company already on the list gets no extra letter, but the case would
    still be closed."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page("privacy@helpdesk.example", domain="helpdesk.example"))
        world = make_world(profile, smtp, imap, site=site)
        if listed:
            world.brokers = registry(email_broker("acme"), email_broker("helpdesk"))
            world.cycle()  # its own first letter
        before = len(world.bodies_to("privacy@helpdesk.example"))
        report = answer(world, "We act as a data processor for our business partners. " + text)
        assert report.addresses.redirected == [] and site.asked == []
        assert len(world.bodies_to("privacy@helpdesk.example")) == before
        assert world.case().status is Status.REPLIED  # yours to read, not closed


def test_the_companys_own_website_does_not_stop_a_letter_to_the_controller(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page("privacy@retail.example", domain="retail.example"))
        world = make_world(profile, smtp, imap, site=site)
        report = answer(world, NAMED + "\n\nAcme Ltd, www.acme.example, https://acme.example/")
        assert report.addresses.redirected == ["retail.example"]


def test_a_doubtful_processor_reply_is_left_to_you(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page("privacy@retail.example", domain="retail.example"))
        world = make_world(profile, smtp, imap, site=site)
        report = answer(
            world,
            "We are a data processor, but we have deleted your data anyway. Our client is "
            "Retail Ltd (privacy@retail.example).",
        )
        assert report.addresses.redirected == [] and site.asked == []
        assert world.bodies_to("privacy@retail.example") == []


def test_a_processor_that_names_nobody_is_left_to_you(world):
    report = answer(world, "We act as a data processor. Please contact the relevant controller.")
    assert report.addresses.redirected == [] and world.case().status is Status.REPLIED
    assert world.site.asked == []


# Reading stored replies again ------------------------------------------------------------------


def as_if_read_by_an_older_version(world, kind, status):
    """Store the latest reply's reading as an older Stealth saw it, and the case to match."""
    profile = world.profile
    row = profile.conn.execute(
        "SELECT id, classification FROM message WHERE direction = 'in' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    stored = json.loads(row["classification"])
    stored.update(kind=kind, confident=True)
    profile.conn.execute(
        "UPDATE message SET classification = ? WHERE id = ?", (json.dumps(stored), row["id"])
    )
    profile.conn.execute("UPDATE cases SET status = ? WHERE broker_id = 'acme'", (status.value,))


def test_an_old_refusal_reread_as_device_id_only_becomes_held_nothing(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        world = make_world(profile, smtp, imap)
        profile.save_settings(autopilot=False)
        answer(world, AD_ID)
        as_if_read_by_an_older_version(world, classifier.REFUSED, Status.REFUSED)
        preview = reread.reread(profile)
        assert [(c.before, c.after) for c in preview.changes] == [(Status.REFUSED, Status.NO_DATA)]
        assert world.case().status is Status.REFUSED  # a dry run changes nothing
        reread.reread(profile, live=True)
        assert world.case().status is Status.NO_DATA
        assert reread.reread(profile).changes == []  # and once is enough


def test_an_old_reply_to_read_that_was_only_an_acknowledgement_goes_back_to_waiting(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        world = make_world(profile, smtp, imap)
        deadline = world.case().deadline_on
        answer(
            world, "Thank you for contacting us. We acknowledge your request and will process it."
        )
        as_if_read_by_an_older_version(world, classifier.UNKNOWN, Status.REPLIED)
        reread.reread(profile, live=True)
        case = world.case()
        assert case.status is Status.SENT and case.deadline_on == deadline


def test_an_old_refusal_that_now_reads_as_unclear_goes_back_to_a_reply_to_read(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        world = make_world(profile, smtp, imap)
        profile.save_settings(autopilot=False)
        answer(world, "Hello, we have looked into this.")
        as_if_read_by_an_older_version(world, classifier.REFUSED, Status.REFUSED)
        reread.reread(profile, live=True)
        assert world.case().status is Status.REPLIED  # so Autopilot sends no complaint


def filed_by_an_older_version(world, monkeypatch, text):
    """The reply arrives while Stealth still reads it as a plain acknowledgement, and is filed:
    no change of status, nothing shown. That is what an older version left behind."""
    real = classifier.classify

    def older(*args, **kwargs):
        return replace(real(*args, **kwargs), kind=classifier.ACKNOWLEDGED, confident=True)

    monkeypatch.setattr(classifier, "classify", older)
    answer(world, text)
    monkeypatch.setattr(classifier, "classify", real)
    assert world.case().status is Status.SENT


def test_reread_brings_back_an_acknowledgement_that_hid_something(world, monkeypatch):
    """An older Stealth filed it as "just confirming they got it" and showed nothing. Reading
    it again is the only way the person ever sees it."""
    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)
    deadline = world.case().deadline_on

    preview = reread.reread(world.profile)
    assert [(c.before, c.after) for c in preview.changes] == [(Status.SENT, Status.REPLIED)]
    assert world.case().status is Status.SENT  # a dry run changes nothing

    reread.reread(world.profile, live=True)
    case = world.case()
    assert case.status is Status.REPLIED and case.deadline_on == deadline
    from stealth_app import views

    suggestion = views.suggestion(world.profile, case, {"acme.example"})
    assert not suggestion.confident and "Read it" in suggestion.advice  # the new reading shows
    assert reread.reread(world.profile).changes == []  # and once is enough
    assert len(world.bodies_to(COMPANY)) == 1  # nothing was sent


def test_reread_leaves_a_plain_acknowledgement_filed(world):
    answer(world, "We acknowledge receipt of your request. We will respond within one month.")
    assert world.case().status is Status.SENT
    assert reread.reread(world.profile, live=True).changes == []
    assert world.case().status is Status.SENT


def test_reread_leaves_alone_what_the_person_filed_themselves(world):
    """They read the reply and said it was only an acknowledgement. Stealth's own doubts about
    it were on the page then; reading it again must not undo their answer."""
    answer(world, PORTAL_ONLY)
    case = world.case()
    assert case.status is Status.REPLIED
    transition(
        world.profile.conn, case, Status.SENT, actor="user", reason="just an acknowledgement"
    )
    assert reread.reread(world.profile, live=True).changes == []
    assert world.case().status is Status.SENT


def test_reread_leaves_alone_a_reply_stealth_has_written_after(world, monkeypatch):
    """Filed by an older Stealth, and a complaint has gone since: that complaint is the latest
    word, and the case's dates belong to it."""
    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == ["acme Ltd"]
    assert world.case().status is Status.COMPLAINT_SENT
    assert reread.reread(world.profile, live=True).changes == []
    assert world.case().status is Status.COMPLAINT_SENT


def test_reread_goes_by_what_happened_since_not_by_row_numbers(world, monkeypatch):
    """After a rebuild from Gmail every letter is stored before every reply, so a reply's row
    number is higher than that of a complaint sent long after it."""
    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == ["acme Ltd"]
    world.profile.conn.execute("UPDATE message SET id = id + 1000 WHERE direction = 'in'")
    assert reread.reread(world.profile, live=True).changes == []
    assert world.case().status is Status.COMPLAINT_SENT


def test_reread_leaves_alone_a_case_the_person_has_moved_since(world, monkeypatch):
    """Stealth filed the acknowledgement; later the person recorded an answer themselves (after
    a phone call, say). Their answer is the latest word, not the old email."""
    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)
    engine.confirm(world.profile, "acme", "extended")
    assert world.case().status is Status.EXTENDED
    assert reread.reread(world.profile, live=True).changes == []
    assert world.case().status is Status.EXTENDED


def moves(report):
    return [(c.before, c.after) for c in report.changes]


@pytest.mark.parametrize("text", [REFUSAL, "Your data has been deleted from our systems."])
def test_a_reply_brought_back_by_reading_again_waits_for_you(world, monkeypatch, text):
    """The first run only shows it. A second run must not record it as a refusal (which has
    Autopilot complain) or as deleted (which closes the case)."""
    filed_by_an_older_version(world, monkeypatch, text)
    expected = [(Status.SENT, Status.REPLIED)]
    assert moves(reread.reread(world.profile)) == expected
    assert moves(reread.reread(world.profile, live=True)) == expected
    for live in (False, True, True):
        assert moves(reread.reread(world.profile, live=live)) == []
        assert world.case().status is Status.REPLIED
    assert world.cycle().complaints == []


def test_an_old_refusal_brought_back_by_reading_again_waits_for_you(world):
    world.profile.save_settings(autopilot=False)
    answer(world, "Hello, we have looked into this.")
    as_if_read_by_an_older_version(world, classifier.REFUSED, Status.REFUSED)
    assert moves(reread.reread(world.profile, live=True)) == [(Status.REFUSED, Status.REPLIED)]
    # Rules that learn to read it later still leave it with the person.
    row = world.profile.conn.execute("SELECT path FROM message WHERE direction = 'in'").fetchone()
    path = world.profile.folder / row["path"]
    path.write_bytes(path.read_bytes().replace(b"looked into this", b"deleted your data"))
    assert moves(reread.reread(world.profile)) == []
    assert moves(reread.reread(world.profile, live=True)) == []
    assert world.case().status is Status.REPLIED


@pytest.mark.parametrize(
    "text",
    [
        "We have received your request. If you have questions, please contact us.",
        "We are extending the response period by two months under Article 12(3).",
        "Please verify your identity.",
    ],
    ids=["acknowledgement", "extension", "proof of identity"],
)
def test_reading_again_never_restarts_the_wait_after_a_complaint(world, monkeypatch, text):
    """They refused, Autopilot complained at once, and they wrote back before the first deadline.
    Back at "Letter sent" (or extended), the case would get a second formal complaint."""
    assert answer(world, REFUSAL).complaints == ["acme Ltd"]
    real = classifier.classify
    monkeypatch.setattr(
        classifier, "classify", lambda *a, **k: replace(real(*a, **k), confident=False)
    )
    go_to(LATER + timedelta(days=1))
    world.reply("acme", text, day=LATER + timedelta(days=1))
    world.cycle()
    monkeypatch.setattr(classifier, "classify", real)
    assert world.case().status is Status.REPLIED
    assert moves(reread.reread(world.profile)) == []
    assert moves(reread.reread(world.profile, live=True)) == []
    assert world.case().status is Status.REPLIED
    world.profile.save_settings(autopilot=False)  # so only the case's own state is tested
    world.profile.save_settings(auto_complaints=True)
    go_to(START + timedelta(days=100))
    assert world.cycle().complaints == []


@pytest.mark.parametrize("outcome", ["refused", "id_requested"])
@pytest.mark.parametrize(
    "text", ["We have looked into this.", "Your data has been deleted from our systems."]
)
def test_reading_again_never_overrides_your_own_answer(world, monkeypatch, text, outcome):
    """Stealth wasn't sure, the person read it and recorded what it meant. That stands."""
    world.profile.save_settings(autopilot=False)
    real = classifier.classify
    monkeypatch.setattr(
        classifier, "classify", lambda *a, **k: replace(real(*a, **k), confident=False)
    )
    answer(world, text)
    monkeypatch.setattr(classifier, "classify", real)
    engine.confirm(world.profile, "acme", outcome)
    status = world.case().status
    assert moves(reread.reread(world.profile)) == []
    assert moves(reread.reread(world.profile, live=True)) == []
    assert world.case().status is status


@pytest.mark.parametrize("rebuilt", [False, True, "same time"])
def test_reread_leaves_alone_a_reply_answered_without_a_change_of_status(
    world, monkeypatch, rebuilt
):
    """Giving a phone number leaves the case where it is, so only the letter itself shows that
    the reply was answered. After a rebuild its row number is lower than the reply's."""
    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)
    go_to(LATER + timedelta(days=1))
    engine.save_message(
        world.profile,
        world.case(),
        direction="out",
        kind="response",
        raw=b"Subject: Re\n\nHere it is.",
        rfc_message_id="<answer@example.org>",
        sender="test.person@example.org",
        subject="Re",
    )
    if rebuilt == "same time":  # then the row number is all there is to go by
        world.profile.conn.execute(
            "UPDATE message SET occurred_at = (SELECT max(occurred_at) FROM message)"
        )
    elif rebuilt:
        world.profile.conn.execute("UPDATE message SET id = id + 1000 WHERE direction = 'in'")
    assert moves(reread.reread(world.profile, live=True)) == []
    assert world.case().status is Status.SENT


def test_reread_stopped_half_way_still_shows_the_reply(world, monkeypatch):
    """The case moves first, so a stop before the new reading is kept leaves it with the person.
    The next run puts the reading right, so the page doesn't go on saying "nothing to do"."""
    from stealth_app import views

    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)

    def stop(*_args):
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(reread, "_stored", stop)
        with pytest.raises(RuntimeError):
            reread.reread(world.profile, live=True)
    assert world.case().status is Status.REPLIED
    assert moves(reread.reread(world.profile, live=True)) == []
    suggestion = views.suggestion(world.profile, world.case(), {"acme.example"})
    assert not suggestion.confident and "Read it" in suggestion.advice
    assert world.case().status is Status.REPLIED


PLAIN = "We acknowledge receipt of your request. We will respond within one month."


def later_reply(world, text, days):
    day = LATER + timedelta(days=days)
    go_to(day)
    world.reply("acme", text, day=day)
    return world.cycle()


def advice(world):
    from stealth_app import views

    return views.suggestion(world.profile, world.case(), {"acme.example"}).advice


def test_a_later_acknowledgement_does_not_hide_an_earlier_ask(world):
    """The portal reply is in front of the person when a plain acknowledgement arrives. Back at
    "Letter sent" nobody would see it, and Autopilot would complain that they never answered."""
    answer(world, PORTAL_ONLY)
    later_reply(world, PLAIN, 1)
    assert moves(reread.reread(world.profile)) == []
    assert moves(reread.reread(world.profile, live=True)) == []
    assert world.case().status is Status.REPLIED
    assert "Read it" in advice(world)  # not "nothing to do", which is only true of the newest
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == []


def test_acknowledgements_alone_still_go_back_to_waiting(world, monkeypatch):
    real = classifier.classify
    monkeypatch.setattr(
        classifier, "classify", lambda *a, **k: replace(real(*a, **k), confident=False)
    )
    answer(world, PLAIN)
    later_reply(world, PLAIN, 1)
    monkeypatch.setattr(classifier, "classify", real)
    expected = [(Status.REPLIED, Status.SENT)]
    assert moves(reread.reread(world.profile)) == expected
    assert moves(reread.reread(world.profile, live=True)) == expected


def test_an_earlier_reply_no_longer_on_disk_is_not_taken_for_an_acknowledgement(world, monkeypatch):
    real = classifier.classify
    monkeypatch.setattr(
        classifier, "classify", lambda *a, **k: replace(real(*a, **k), confident=False)
    )
    answer(world, PLAIN)
    later_reply(world, PLAIN, 1)
    monkeypatch.setattr(classifier, "classify", real)
    row = world.profile.conn.execute(
        "SELECT path FROM message WHERE direction = 'in' ORDER BY id LIMIT 1"
    ).fetchone()
    (world.profile.folder / row["path"]).unlink()
    assert moves(reread.reread(world.profile, live=True)) == []
    assert world.case().status is Status.REPLIED


def test_reread_brings_back_a_filed_ask_with_an_acknowledgement_after_it(world, monkeypatch):
    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)
    later_reply(world, PLAIN, 1)
    expected = [(Status.SENT, Status.REPLIED)]
    assert moves(reread.reread(world.profile)) == expected
    assert moves(reread.reread(world.profile, live=True)) == expected
    assert "Read it" in advice(world)
    assert moves(reread.reread(world.profile, live=True)) == []
    assert "Read it" in advice(world)


def test_reread_leaves_a_filed_ask_you_have_dealt_with_since(world, monkeypatch):
    """The person recorded an answer after it. A plain acknowledgement later changes nothing."""
    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)
    engine.confirm(world.profile, "acme", "extended")
    later_reply(world, PLAIN, 1)
    assert moves(reread.reread(world.profile, live=True)) == []
    assert world.case().status is Status.EXTENDED


def test_an_acknowledgement_after_a_reply_was_brought_back_does_not_say_nothing_to_do(
    world, monkeypatch
):
    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)
    reread.reread(world.profile, live=True)
    later_reply(world, PLAIN, 1)
    assert moves(reread.reread(world.profile, live=True)) == []
    assert world.case().status is Status.REPLIED and "Read it" in advice(world)


def test_a_reply_waiting_for_you_keeps_its_reading(world, monkeypatch):
    """Once it's in front of the person, a later run doesn't give it a surer reading."""
    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)
    reread.reread(world.profile, live=True)
    query = "SELECT path, classification FROM message WHERE direction = 'in'"
    before = world.profile.conn.execute(query).fetchone()
    path = world.profile.folder / before["path"]
    path.write_bytes(b"Subject: Re\n\nYour data has been deleted from our systems.")
    assert moves(reread.reread(world.profile, live=True)) == []
    after = world.profile.conn.execute(query).fetchone()
    assert after["classification"] == before["classification"]


def test_an_old_refusal_that_was_only_an_acknowledgement_gets_no_complaint(world):
    world.profile.save_settings(autopilot=False)
    answer(world, PLAIN)
    as_if_read_by_an_older_version(world, classifier.REFUSED, Status.REFUSED)
    expected = [(Status.REFUSED, Status.REPLIED)]
    assert moves(reread.reread(world.profile)) == expected
    assert moves(reread.reread(world.profile, live=True)) == expected
    assert moves(reread.reread(world.profile, live=True)) == []
    world.profile.save_settings(autopilot=True)
    assert world.cycle().complaints == []


@pytest.mark.parametrize(
    ("text", "domain"),
    [
        (
            "Please contact our client Retail Ltd at privacy@retail.helpdesk.example.",
            "helpdesk.example",
        ),
        (
            "Please do not contact our client Retail Ltd at privacy@retail.example.",
            "retail.example",
        ),
        ("Please contact the controller via support@helpdesk.example.", "helpdesk.example"),
        (
            "The controller is Retail Ltd (privacy@retail.example); Shop plc is a joint "
            "controller.",
            "retail.example",
        ),
    ],
)
def test_no_letter_goes_when_the_address_may_be_somebody_elses(profile, text, domain):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        site = Site(privacy_page(f"privacy@{domain}", domain=domain))
        world = make_world(profile, smtp, imap, site=site)
        report = answer(world, "We act as a data processor. Please contact them. " + text)
        assert report.addresses.redirected == [] and site.asked == []
        assert world.bodies_to(f"privacy@{domain}") == []
        assert world.case().status is Status.REPLIED


def test_reread_never_sends_anything(world):
    answer(world, FORM)
    before = len(world.smtp.delivered)
    reread.reread(world.profile, live=True)
    assert len(world.smtp.delivered) == before


# The new checklist step ------------------------------------------------------------------------


def test_device_id_advice_points_to_the_new_checklist_step():
    from stealth.protect import checklist
    from stealth_app import views

    assert "advertising-id" in checklist.BY_ID
    assert "advertising ID" in views.ADVICE[classifier.CANT_IDENTIFY]


def test_transition_from_refused_back_to_replied_is_allowed(world):
    answer(world, REFUSAL)
    case = find_case(world.profile.conn, "acme")
    assert case.status is Status.COMPLAINT_SENT
    # And a refusal recorded by hand can go back to a reply to read:
    world.profile.conn.execute("UPDATE cases SET status = 'refused' WHERE id = ?", (case.id,))
    back = transition(world.profile.conn, find_case(world.profile.conn, "acme"), Status.REPLIED)
    assert back.status is Status.REPLIED


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        (
            "Hello, Thank you for contacting Orbit Ads about the personal data we store. We are "
            "confirming that we did not locate the listed identifiers you provided in the Orbit "
            "Ads system. Thank you, the Privacy Team",
            classifier.NO_DATA,
        ),
        (
            "Hi, Based on the specific identifiers provided, we do not process or hold any "
            "matching personal data or profiles in our systems. Best regards, Orbit Team",
            classifier.NO_DATA,
        ),
        (
            "Hi there, In response to your request, we have already initiated the necessary "
            "procedures to remove your personal data from Orbit's database, as provided. This "
            "process will be completed within the next few business days. All relevant data "
            "associated with your request will be permanently deleted from our systems.",
            classifier.REMOVED,
        ),
        (
            "Thank you for your inquiry. To review the opt-out choices Orbit makes available to "
            "everyone, please visit Orbit's User Choice Porta l. Our Privacy Policy explains our "
            "information practices.",
            classifier.OPT_OUT_ONLY,
        ),
    ],
)
def test_wording_seen_in_real_replies(body, kind):
    reading = classifier.classify("Re: your request", body)
    assert reading.kind == kind and reading.confident


@pytest.mark.parametrize(
    "body",
    [
        "Hello, please note the email sent on 1 December regarding your request. Regards",
        "The query you raised with us has been marked as closed. You can log in to view it.",
        "We did not locate the identifiers you provided, so please send a copy of your passport.",
    ],
)
def test_unclear_replies_still_go_to_the_person(body):
    reading = classifier.classify("Re: your request", body)
    assert not (reading.confident and reading.kind in (classifier.NO_DATA, classifier.REMOVED))


# Two older ways of acting on a reply that did not ask what the careful reading asks -----------

DELETED_WITH_A_DOUBT = [
    "We have deleted your data. We will retain your invoices for six years.",
    "We have deleted the data of another customer.",
    "We have deleted your ticket. Your request is still under review.",
    "We have deleted your personal data from our systems. We will keep a minimal record of this "
    "request to comply with our legal obligations.",
    "Your personal data has been deleted. We will retain your email address on our suppression "
    "list so that you are not contacted again.",
    "We have deleted your data. However, some information may remain in backups for up to 30 days.",
    "We have erased your personal data. If you write to us again, we will respond within 5 "
    "working days.",
    # The deletion is not the first thing said, is said at the end of a long sentence, or is
    # said in other words: the reader sees all of the reply, where one kept sentence did not.
    "We have removed you from our mailing list. We have deleted your personal data. We will "
    "retain your invoices for six years.",
    "You have been removed from our marketing list and your account has been closed. Your "
    "personal data has been deleted. We will retain your email address on our suppression list.",
    "Further to your recent correspondence with our privacy team regarding the personal "
    "information which our company and its subsidiaries may process in connection with the "
    "products and services that we offer to customers in the United Kingdom and elsewhere, we "
    "have deleted your data. We will retain your invoices for six years.",
    "We have already initiated the necessary procedures to remove your personal data from our "
    "database. This process will be completed within the next few business days. All relevant "
    "data will be permanently deleted from our systems. We will retain your invoices for six "
    "years.",
    "We have deleted your data, but will keep your invoices.",
    # A deletion that no deletion rule counts (it has a condition, or is worded another way),
    # beside an answer about marketing: the marketing answer is not all there is.
    "We have removed you from our mailing list. We have deleted your personal data, subject to "
    "a legal duty to keep invoices.",
    "You have been unsubscribed from our marketing emails. We have deleted your personal data, "
    "unless we must keep it by law.",
    "We have removed you from our mailing list. We have already initiated the necessary "
    "procedures to remove your personal data from our database. This process will be completed "
    "within the next few business days. All relevant data will be permanently deleted from our "
    "systems. We will retain your invoices for six years.",
    "You have been unsubscribed from our marketing emails. Your personal data is now deleted. "
    "We will retain your invoices for six years.",
    # A deletion only begun, with no word of when it ends.
    "We have removed you from our mailing list. We have already initiated the necessary "
    "procedures to remove your personal data from our database.",
]


_LIST = "We have removed you from our mailing list. "
_KEPT = " We will retain your invoices for six years."
# Beside the marketing answer the reply says something about the data itself: deleted in words
# no rule knows, not deleted, not yet, refused, or only that the request is finished. Which of
# these it is, is not for a list of wordings to say. All of them are the person's to read.
SAYS_MORE_THAN_MARKETING = [
    _LIST + "Your personal data has been destroyed." + _KEPT,
    _LIST + "We have wiped your personal data." + _KEPT,
    _LIST + "Your personal data is now removed from our systems." + _KEPT,
    _LIST + "The erasure of your personal data is complete." + _KEPT,
    _LIST + "We have completed the erasure of your personal data, subject to our legal duties.",
    _LIST + "Your personal data has been removed from our systems, subject to our legal duties.",
    _LIST + "We no longer hold your personal data, unless the law requires it.",
    _LIST + "We have not only done that but also deleted your personal data." + _KEPT,
    _LIST + "We do not sell data and have deleted yours." + _KEPT,
    _LIST + "We will delete your personal data within 30 days.",
    _LIST + "We have not deleted your personal data because the law requires us to keep it.",
    _LIST + "We have not deleted your personal data.",
    _LIST + "We have not yet deleted your personal data. We will do so next week.",
    _LIST + "We cannot delete your personal data.",
    _LIST + "Your request has now been fully actioned.",
    # One for each kind of word, alone: of deleting, of keeping, and of what is held.
    _LIST + "Anything else will be wiped in due course.",
    _LIST + "We still hold your order history.",
    _LIST + "Your account remains open.",
    # Where the data is kept, named inside the marketing sentence itself.
    "We have removed you from our database and mailing list.",
    "We have removed you from our systems and marketing lists.",
    _LIST + "We have nothing further on file.",
    _LIST + "You no longer exist in our CRM.",
    "You have been unsubscribed from our marketing emails. Your personal data is now removed "
    "from our systems." + _KEPT,
]


@pytest.mark.parametrize("text", DELETED_WITH_A_DOUBT + SAYS_MORE_THAN_MARKETING)
def test_a_deletion_put_in_doubt_is_for_the_person_and_is_never_chased(world, text):
    """ "Removed, but not surely" used to mean only "unsubscribed", which Autopilot chases. A
    plain deletion with a doubt beside it is unsure too now, and was chased as if it were the
    same: the case went back to "Letter sent", and a formal complaint followed that said no
    answer had come."""
    assert answer(world, text).followups == []
    assert world.case().status is Status.REPLIED
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == []
    assert world.case().status is Status.NEEDS_YOU
    assert len(world.bodies_to(COMPANY)) == 1  # the first letter, and nothing since


@pytest.mark.parametrize(
    "text",
    [
        "We have removed you from our mailing list.",
        "You have been unsubscribed from our marketing emails.",
        "We have removed you from our mailing list. You have been unsubscribed from our "
        "newsletters.",
        "You will no longer receive marketing emails.",
        "We have removed your email address from our marketing list.",
        "We have opted you out.",
        "Thank you for getting in touch. We have removed you from our mailing list.\n\n"
        "Kind regards,\nCustomer Support",
    ],
)
def test_an_answer_that_only_stops_marketing_is_still_chased(world, text):
    assert answer(world, text).followups == ["acme Ltd"]


@pytest.mark.parametrize(
    "more",
    [
        "We have closed your request.",
        "If we do not hear from you within 7 days we will close your request.",
        "Requests sent by email will not be actioned.",
        "Please send your request to dpo@other.example instead.",
    ],
)
def test_a_repeated_question_with_something_new_beside_it_is_not_filed(world, more):
    """A question Stealth has already answered is filed when it comes again. Only the question
    was compared, so the same question with "we have closed your request" after it was filed
    unseen, and a formal complaint followed."""
    assert answer(world, RELATIONSHIP).followups == ["acme Ltd"]
    day = LATER + timedelta(days=3)
    go_to(day)
    world.reply("acme", RELATIONSHIP + " " + more, day=day)
    world.cycle()
    assert world.case().status is Status.REPLIED
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == []
    assert world.case().status is Status.NEEDS_YOU


def test_a_repeat_that_cannot_be_compared_is_not_filed(world):
    """The earlier reply's file has gone, so nobody can say the two are the same."""
    assert answer(world, RELATIONSHIP).followups == ["acme Ltd"]
    stored = world.profile.conn.execute(
        "SELECT path FROM message WHERE direction = 'in' AND kind = 'reply'"
    ).fetchone()["path"]
    (world.profile.folder / stored).unlink()
    day = LATER + timedelta(days=3)
    go_to(day)
    world.reply("acme", RELATIONSHIP, day=day)
    world.cycle()
    assert world.case().status is Status.REPLIED


def test_a_reply_read_before_stealth_kept_what_kind_of_removal_it_was_is_not_chased(world):
    """A reply stored by an earlier version says "removed, not surely" and no more. Whether
    that was a mailing list or a doubted deletion can't be told from it, so it is the person's."""
    world.profile.save_settings(autopilot=False)
    answer(world, "You have been unsubscribed from our marketing emails.")
    row = world.profile.conn.execute(
        "SELECT id, classification FROM message WHERE direction = 'in' AND kind = 'reply'"
    ).fetchone()
    stored = json.loads(row["classification"])
    assert stored.pop("marketing_only") is True
    world.profile.conn.execute(
        "UPDATE message SET classification = ? WHERE id = ?", (json.dumps(stored), row["id"])
    )
    world.profile.conn.commit()
    world.profile.save_settings(autopilot=True)
    assert world.cycle().followups == []
