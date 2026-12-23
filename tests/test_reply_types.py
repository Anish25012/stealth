"""Autopilot and the reply types it learned in v0.3.4: device IDs, web forms, "how do you know us?",
phone numbers with a country code, bounced addresses and companies that only process data."""

import json
import smtplib
from dataclasses import replace
from datetime import timedelta

import pytest

from stealth import addresses, autopilot, cycle, followups
from stealth.cases.state import Status, all_cases, find_case, transition
from stealth.core.errors import MailAuthError, MailConnectionError, MailSendError
from stealth.custom import store as custom
from stealth.custom.blocklist import FixedBlocklist
from stealth.custom.policy_fetch import Page
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp, bounce_of
from stealth.inbox import classifier, reread
from stealth.inbox.processor import process_inbox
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


def test_automatic_answers_count_towards_the_days_limit(world):
    """Settings says "Emails a day, at most". An automatic answer is an email like any other:
    once the day's limit is used up it waits for tomorrow, and then goes."""
    world.profile.save_settings(daily_send_limit=1)  # the first letter went today: that's the one
    go_to(START)
    world.reply("acme", RELATIONSHIP, day=START)
    report = world.cycle()
    assert report.followups == []
    assert len(world.bodies_to(COMPANY)) == 1
    assert world.case().status is Status.REPLIED  # still theirs to be answered

    go_to(START + timedelta(days=1))
    assert world.cycle().followups == ["acme Ltd"]
    assert len(world.bodies_to(COMPANY)) == 2


def two_written_a_day_apart(profile, smtp, imap):
    """Two companies, written to a day apart, with room for one email a day from then on.
    "acme" comes first by name but joined the list a day later, so its deadline is the later
    one."""
    w = AutoWorld(profile, smtp, imap, registry(email_broker("zeta")))
    profile.save_settings(autopilot=True, auto_complaints=False)
    w.cycle()
    go_to(START + timedelta(days=1))
    w.brokers = registry(email_broker("zeta"), email_broker("acme"))
    w.cycle()
    assert w.case("zeta").deadline_on < w.case("acme").deadline_on
    profile.save_settings(daily_send_limit=1)
    return w


def test_when_the_limit_holds_an_answer_back_the_nearest_deadline_goes_first(profile):
    """Two answers are due and the day has room for one. An answer isn't sent once its
    company's deadline has passed, so the one whose time is nearly up can't be the one left
    for tomorrow: it used to be whichever name came first."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = two_written_a_day_apart(profile, smtp, imap)
        last_day = w.case("zeta").deadline_on  # zeta's last day; acme has one more
        go_to(last_day)
        w.reply("acme", RELATIONSHIP, day=last_day)
        w.reply("zeta", RELATIONSHIP, day=last_day)
        assert w.cycle().followups == ["zeta Ltd"]
        assert len(w.bodies_to("privacy@acme.example")) == 1  # held back, not lost
        go_to(last_day + timedelta(days=1))
        assert "acme Ltd" in w.cycle().followups
        assert len(w.bodies_to("privacy@acme.example")) == 2
        assert len(w.bodies_to("privacy@zeta.example")) == 2


def test_no_more_answers_go_than_the_day_has_room_for(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = two_written_a_day_apart(profile, smtp, imap)
        day = START + timedelta(days=5)
        go_to(day)
        w.reply("acme", RELATIONSHIP, day=day)
        w.reply("zeta", RELATIONSHIP, day=day)
        assert len(w.cycle().followups) == 1
        assert w.cycle().followups == []  # the same day: the room is used
        go_to(day + timedelta(days=1))
        assert len(w.cycle().followups) == 1


def several_waiting(profile, smtp, imap, count, limit):
    """`count` companies have each asked how we know them, and the day has room for `limit`
    answers. Their replies are read; nothing has been answered yet."""
    names = [f"c{number:02d}" for number in range(count)]
    w = AutoWorld(profile, smtp, imap, registry(*[email_broker(name) for name in names]))
    profile.save_settings(autopilot=True, auto_complaints=False)
    w.cycle()
    go_to(LATER)
    for name in names:
        w.reply(name, RELATIONSHIP, day=LATER)
    process_inbox(profile, w.mailbox, w.brokers, follow_links=True)
    profile.save_settings(daily_send_limit=limit)
    assert len(followups.due(profile)) == count
    return w


class Failing:
    """A mailbox every send fails on, in one way. It remembers who it was asked to write to."""

    wants_bcc = True

    def __init__(self, error):
        self.error, self.asked = error, []

    def send(self, message, bcc=None):
        self.asked.append(str(message["To"]))
        raise self.error("It didn't go.")


@pytest.mark.parametrize("error", [MailConnectionError, MailAuthError, MailSendError])
def test_a_mailbox_that_is_not_working_is_tried_no_more_than_the_day_has_room_for(profile, error):
    """With the mail server down, the sign-in failing or the provider saying "too much today",
    every answer fails the same way. Trying them all means a sign-in refused over and over,
    and a check that takes minutes."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        several_waiting(profile, smtp, imap, count=6, limit=2)
        mailbox = Failing(error)
        sent, failed = followups.send_due(profile, mailbox, NO_SLEEP)
        assert sent == []
        assert len(mailbox.asked) == 2
        assert len(failed) == 2


def test_answers_that_may_have_gone_count_towards_the_days_room(profile, monkeypatch):
    """The server takes the message and the line drops before it says so. Stealth can't know it
    went, so it records nothing, but the email has left: it has to count, or six can go on a
    day with room for two."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = several_waiting(profile, smtp, imap, count=6, limit=2)
        before = len(smtp.delivered)
        really_send = smtplib.SMTP.data

        def send_then_lose_the_line(self, message):
            really_send(self, message)
            self.close()
            raise smtplib.SMTPServerDisconnected("The line dropped.")

        monkeypatch.setattr(smtplib.SMTP, "data", send_then_lose_the_line)
        sent, failed = followups.send_due(profile, w.transport, NO_SLEEP)
        assert sent == [] and len(failed) == 2
        assert len(smtp.delivered) - before == 2


def test_refused_addresses_never_make_more_leave_the_mailbox_than_the_day_has_room_for(profile):
    """When a company's address is refused, the person's own copy of that email still goes. So
    a refusal uses one of the day's places like any other try: with room for three, three
    messages leave, whoever they reach, and the rest wait for a later day."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = several_waiting(profile, smtp, imap, count=6, limit=3)
        smtp.reject |= {"privacy@c00.example", "privacy@c01.example"}
        before = len(smtp.delivered)
        pauses = []
        profile.save_settings(send_delay_seconds=20)
        sent, failed = followups.send_due(profile, w.transport, pauses.append)
        assert (sent, failed) == (["c02 Ltd"], ["c00 Ltd", "c01 Ltd"])
        assert len(smtp.delivered) - before == 3
        assert pauses == [20, 20]  # a pause between tries, none before the first or after the last
        assert len(w.bodies_to("privacy@c03.example")) == 1  # only the first letter: it waits


def test_a_settled_companys_phone_answer_waits_behind_one_whose_time_is_nearly_up(profile):
    """A company that has said it holds nothing is still given the phone number after its
    deadline, so that answer can wait a day. An answer to "how do you know us?" can't: after
    its company's last day it is never sent. Their deadlines here are the same day, and the
    phone answer's name comes first: it used to take the day's one place."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = AutoWorld(profile, smtp, imap, registry(email_broker("acme"), email_broker("zeta")))
        profile.save_settings(autopilot=True, auto_complaints=False)
        w.cycle()
        last_day = w.case("zeta").deadline_on
        assert w.case("acme").deadline_on == last_day
        profile.save_settings(daily_send_limit=1)
        go_to(last_day)
        w.reply("acme", PHONE, day=last_day)  # "not stored in our database": settled
        w.reply("zeta", RELATIONSHIP, day=last_day)
        assert w.cycle().followups == ["zeta Ltd"]
        assert w.case("acme").status is Status.NO_DATA
        go_to(last_day + timedelta(days=1))
        assert w.cycle().followups == ["acme Ltd"]
        assert len(w.bodies_to("privacy@acme.example")) == 2
        assert len(w.bodies_to("privacy@zeta.example")) == 2


ONLY_THE_NUMBER = (
    "Thank you for your request. We could not process the phone number because it does not "
    "include a country code. Please reply with the number in international format."
)


def test_a_phone_answer_for_a_company_still_open_does_not_wait(profile):
    """Here the company's reply is waiting to be dealt with: soon after its deadline it goes
    to the person, and the number is no longer sent by itself. So this phone answer is as
    urgent as its deadline, and goes before one with a day to spare."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = two_written_a_day_apart(profile, smtp, imap)  # zeta's deadline is a day before acme's
        last_day = w.case("zeta").deadline_on
        go_to(last_day)
        w.reply("zeta", ONLY_THE_NUMBER, day=last_day)
        w.reply("acme", RELATIONSHIP, day=last_day)
        assert w.cycle().followups == ["zeta Ltd"]
        assert w.case("zeta").status is Status.REPLIED
        go_to(last_day + timedelta(days=1))
        assert w.cycle().followups == ["acme Ltd"]
        assert len(w.bodies_to("privacy@acme.example")) == 2
        assert len(w.bodies_to("privacy@zeta.example")) == 2


ACKNOWLEDGED_AND_THE_NUMBER = (
    "This is to acknowledge receipt of your request. We will respond within one month. Please "
    "reply with your phone number in international format."
)
DELETED_AND_THE_NUMBER = (
    "We have deleted your personal data. We could not process the phone number because it does "
    "not include a country code. Please reply with the number in international format."
)


def test_a_phone_answer_to_an_acknowledgement_waits_behind_one_whose_time_is_nearly_up(profile):
    """An acknowledgement that asks for the number leaves the case waiting, and the number is
    still sent after the deadline. So it can wait a day. Sorted by its deadline (here already
    past) it took the day's one place, and the other company's answer was never sent."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = two_written_a_day_apart(profile, smtp, imap)  # zeta's deadline is a day before acme's
        last_day = w.case("acme").deadline_on
        go_to(last_day)
        w.reply("zeta", ACKNOWLEDGED_AND_THE_NUMBER, day=last_day)
        w.reply("acme", RELATIONSHIP, day=last_day)
        assert w.cycle().followups == ["acme Ltd"]
        assert w.case("zeta").status is Status.SENT
        go_to(last_day + timedelta(days=1))
        assert w.cycle().followups == ["zeta Ltd"]
        assert len(w.bodies_to("privacy@acme.example")) == 2
        assert len(w.bodies_to("privacy@zeta.example")) == 2


def test_a_phone_answer_after_a_deletion_waits_behind_one_whose_time_is_nearly_up(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = AutoWorld(profile, smtp, imap, registry(email_broker("acme"), email_broker("zeta")))
        profile.save_settings(autopilot=True, auto_complaints=False)
        w.cycle()
        last_day = w.case("zeta").deadline_on
        profile.save_settings(daily_send_limit=1)
        go_to(last_day)
        w.reply("acme", DELETED_AND_THE_NUMBER, day=last_day)
        w.reply("zeta", RELATIONSHIP, day=last_day)
        assert w.cycle().followups == ["zeta Ltd"]
        assert w.case("acme").status is Status.REMOVED
        go_to(last_day + timedelta(days=1))
        assert w.cycle().followups == ["acme Ltd"]


def test_an_answer_to_an_id_request_waits_behind_one_whose_time_is_nearly_up(profile):
    """A case waiting on an ID request has no deadline, so its answer can go any day."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = AutoWorld(profile, smtp, imap, registry(email_broker("acme"), email_broker("zeta")))
        profile.save_settings(autopilot=True, auto_complaints=False)
        w.cycle()
        last_day = w.case("zeta").deadline_on
        profile.save_settings(daily_send_limit=1)
        go_to(last_day)
        w.reply(
            "acme",
            "Before we can action your request we need to verify your identity.",
            day=last_day,
        )
        w.reply("zeta", RELATIONSHIP, day=last_day)
        assert w.cycle().followups == ["zeta Ltd"]
        assert w.case("acme").status is Status.ID_REQUESTED
        go_to(last_day + timedelta(days=1))
        assert w.cycle().followups == ["acme Ltd"]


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


def test_a_number_added_since_the_letter_is_never_given_to_them(world):
    """Only the number the first letter gave goes again. One added to the profile afterwards
    was never theirs to have."""
    person = world.profile.person()
    world.profile.save_person(replace(person, phones=[*person.phones, "07700 900999"]))
    report = answer(world, PHONE)
    assert report.followups == ["acme Ltd"]
    letter = flat(world.bodies_to(COMPANY)[-1])
    assert "Phone: +44 7700 900123" in letter
    assert "900999" not in letter


@pytest.mark.parametrize("verb", ["providing", "sharing"])
def test_thanks_for_the_number_is_not_a_request_for_it(world, verb):
    report = answer(
        world,
        f"We have deleted your personal data. Thank you for {verb} your phone number with "
        "the country code.",
    )
    assert world.case().status is Status.REMOVED
    assert report.followups == []
    assert len(world.bodies_to(COMPANY)) == 1  # the first letter, and nothing more


def test_thanks_in_one_sentence_does_not_hide_a_request_in_the_next():
    reading = classifier.classify(
        "Re",
        "Thank you for providing your details. Please send your phone number with the "
        "country code.",
    )
    assert reading.phone_format


def test_a_number_with_an_extension_is_not_mistaken_for_a_longer_number(world):
    from stealth.inbox import responses

    case = world.case()
    assert responses.phones_to_give(world.profile, case) == ["+44 7700 900123"]
    person = world.profile.person()
    world.profile.save_person(replace(person, phones=["+44 7700 900 123 ext 4", "+447700900123"]))
    # The same number written without spaces still counts; the one with an extension is new.
    assert responses.phones_to_give(world.profile, case) == ["+447700900123"]


def test_an_old_request_for_the_number_is_not_answered_again_next_time_round(world):
    answer(world, PHONE)
    assert len(world.bodies_to(COMPANY)) == 2  # the letter, and the number
    go_to(world.case().next_action_on)
    world.cycle()  # the repeat request goes
    case = world.case()
    assert case.status is Status.SENT and case.round == 2
    letters = len(world.bodies_to(COMPANY))
    assert world.cycle().followups == []  # they haven't asked again
    assert len(world.bodies_to(COMPANY)) == letters


def test_one_reply_asking_for_details_and_the_number_gets_one_answer(world):
    report = answer(
        world,
        "Please provide more details about your request. Please send your phone number in "
        "international format.",
    )
    assert report.followups == ["acme Ltd"]
    letters = world.bodies_to(COMPANY)
    assert len(letters) == 2 and "Phone: +44 7700 900123" in flat(letters[-1])
    assert world.cycle().followups == []
    assert len(world.bodies_to(COMPANY)) == 2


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
