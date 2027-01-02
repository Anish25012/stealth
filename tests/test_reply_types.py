"""Autopilot and the reply types it learned in v0.3.4: device IDs, web forms, "how do you know us?",
phone numbers with a country code, bounced addresses and companies that only process data."""

import json
import smtplib
from dataclasses import replace
from datetime import timedelta
from email.message import Message

import pytest

from stealth import addresses, autopilot, cycle, followups, unsure
from stealth.cases import engine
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


def make_world(profile, smtp, imap, broker=None, site=None, write=True):
    w = AutoWorld(profile, smtp, imap, registry(broker or email_broker("acme")), site=site)
    profile.save_settings(autopilot=True, auto_complaints=False)
    if write:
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


# Device IDs: a status of their own, never a complaint ----------------------------------------


def test_only_a_device_id_will_do_is_not_recorded_as_held_nothing(world):
    report = answer(world, AD_ID)
    case = world.case()
    assert case.status is Status.CANT_FIND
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
        # A line that drops says nothing about whether the email went, so it is asked about. One
        # question is enough: the rest wait for a line that works.
        dropped = error is MailConnectionError
        assert len(mailbox.asked) == (1 if dropped else 2)
        assert len(failed) == (0 if dropped else 2)
        assert len(unsure.on_its_way(profile)) == (1 if dropped else 0)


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
        for _ in range(3):  # each check ends its answers at the first that may have gone
            assert followups.send_due(profile, w.transport, NO_SLEEP) == ([], [])
        assert len(unsure.on_its_way(profile)) == 2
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
        w.reply("acme", PHONE, day=last_day)
        process_inbox(profile, w.mailbox, w.brokers)
        assert w.case("acme").status is Status.REPLIED  # it asks for something, so the person
        engine.confirm(profile, "acme", "no_data")  # says what the rest of it comes to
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


# An acknowledgement that says what was wrong with the number, and asks for nothing outright: it
# is filed, and its case goes on waiting. One that says "please reply with..." is a reply for
# the person to read, like every acknowledgement that asks for something (the test after the
# next two).
ACKNOWLEDGED_AND_THE_NUMBER = (
    "This is to acknowledge receipt of your request. We will respond within one month. We could "
    "not process the phone number because it does not include a country code."
)
ACKNOWLEDGED_AND_ASKS_FOR_THE_NUMBER = (
    "This is to acknowledge receipt of your request. We will respond within one month. Please "
    "reply with your phone number in international format."
)
DELETED_AND_THE_NUMBER = (
    "We have deleted your personal data. We could not process the phone number because it does "
    "not include a country code. Please reply with the number in international format."
)


def test_a_phone_answer_to_an_acknowledgement_waits_behind_one_whose_time_is_nearly_up(
    profile, monkeypatch
):
    """An acknowledgement that asks for the number leaves the case waiting, and the number is
    still sent after the deadline. So it can wait a day. Sorted by its deadline (here already
    past) it took the day's one place, and the other company's answer was never sent. Since 0.5.4
    such a reply isn't filed, so this is one that an earlier version did."""
    real = classifier._answers
    monkeypatch.setattr(
        classifier,
        "_answers",
        lambda *a, receipt=False, **k: {"receipt": ""} if receipt else real(*a, **k),
    )
    monkeypatch.setattr(reread, "check_filed", lambda *_: False)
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
        process_inbox(profile, w.mailbox, w.brokers)
        assert w.case("acme").status is Status.REPLIED
        engine.confirm(profile, "acme", "removed")
        w.reply("zeta", RELATIONSHIP, day=last_day)
        assert w.cycle().followups == ["zeta Ltd"]
        assert w.case("acme").status is Status.REMOVED
        go_to(last_day + timedelta(days=1))
        assert w.cycle().followups == ["acme Ltd"]


def test_an_acknowledgement_that_asks_outright_for_the_number_is_shown_and_answered_once(profile):
    """Two rules meet here. An acknowledgement that asks for something is never filed away: the
    person sees it. And Autopilot gives the number in the form asked for, once."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = AutoWorld(profile, smtp, imap, registry(email_broker("acme")))
        profile.save_settings(autopilot=True, auto_complaints=False)
        w.cycle()
        go_to(START + timedelta(days=3))
        w.reply("acme", ACKNOWLEDGED_AND_ASKS_FOR_THE_NUMBER, day=START + timedelta(days=3))
        assert w.cycle().followups == ["acme Ltd"]
        assert w.case("acme").status is Status.REPLIED  # waiting for the person to read it
        assert w.cycle().followups == []
        go_to(START + timedelta(days=4))
        assert w.cycle().followups == []
        assert len(w.bodies_to("privacy@acme.example")) == 2


def test_two_answers_on_their_last_day_and_room_for_one(profile):
    """A trade-off, written down. An acknowledgement that asks outright for the number arrives
    after its own deadline, another company's question arrives on its last day, and the day has
    room for one email. Neither answer can wait: the first goes to the person once this check
    is over, the second tomorrow. The one whose deadline came first is sent; the other company's
    question is put to the person. Nothing is complained about and nothing goes twice."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = two_written_a_day_apart(profile, smtp, imap)  # zeta's deadline is a day before acme's
        last_day = w.case("acme").deadline_on
        go_to(last_day)
        w.reply("zeta", ACKNOWLEDGED_AND_ASKS_FOR_THE_NUMBER, day=last_day)
        w.reply("acme", RELATIONSHIP, day=last_day)
        assert w.cycle().followups == ["zeta Ltd"]
        assert w.case("zeta").status is Status.NEEDS_YOU
        go_to(last_day + timedelta(days=1))
        report = w.cycle()
        assert report.followups == [] and report.complaints == []
        assert w.case("acme").status is Status.NEEDS_YOU
        assert len(w.bodies_to("privacy@acme.example")) == 1
        assert len(w.bodies_to("privacy@zeta.example")) == 2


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
    assert world.case().status is Status.REPLIED  # they haven't looked for the number yet
    assert report.followups == ["acme Ltd"]
    letter = flat(world.bodies_to(COMPANY)[-1])
    assert "Phone: +44 7700 900123" in letter
    assert "07700" not in letter
    assert world.case().status is Status.REPLIED  # giving the number doesn't change that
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
    engine.confirm(world.profile, "acme", "no_data")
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
        assert report.inbox.replies and report.to_read == []  # nothing of theirs is left to read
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


def test_an_old_refusal_reread_as_device_id_only_is_no_refusal(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        world = make_world(profile, smtp, imap)
        profile.save_settings(autopilot=False)
        answer(world, AD_ID)
        as_if_read_by_an_older_version(world, classifier.REFUSED, Status.REFUSED)
        preview = reread.reread(profile)
        assert [(c.before, c.after) for c in preview.changes] == [
            (Status.REFUSED, Status.CANT_FIND)
        ]
        assert world.case().status is Status.REFUSED  # a dry run changes nothing
        reread.reread(profile, live=True)
        assert world.case().status is Status.CANT_FIND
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
    monkeypatch.setattr(reread, "check_filed", lambda *_: False)  # as up to 0.5.3
    go_to(START + timedelta(days=45))
    assert world.cycle().complaints == ["acme Ltd"]
    assert world.case().status is Status.COMPLAINT_SENT
    assert reread.reread(world.profile, live=True).changes == []
    assert world.case().status is Status.COMPLAINT_SENT


def test_reread_goes_by_what_happened_since_not_by_row_numbers(world, monkeypatch):
    """After a rebuild from Gmail every letter is stored before every reply, so a reply's row
    number is higher than that of a complaint sent long after it."""
    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)
    monkeypatch.setattr(reread, "check_filed", lambda *_: False)  # as up to 0.5.3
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
    """The move and the new reading are saved together or not at all, and the next run does both,
    so the page never says "nothing to do" about a reply that was brought back."""
    from stealth_app import views

    filed_by_an_older_version(world, monkeypatch, PORTAL_ONLY)

    def stop(*_args):
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(reread, "_stored", stop)
        with pytest.raises(RuntimeError):
            reread.reread(world.profile, live=True)
    assert world.case().status is Status.SENT
    assert moves(reread.reread(world.profile, live=True)) == [(Status.SENT, Status.REPLIED)]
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
            "Thank you for your inquiry. To review the opt-out choices Orbit makes available to "
            "everyone, please visit Orbit's User Choice Porta l. Our Privacy Policy explains our "
            "information practices.",
            classifier.OPT_OUT_ONLY,
        ),
    ],
)
def test_wording_seen_in_real_replies(body, kind):
    headers = Message()
    headers["From"] = "privacy@orbitads.example"
    company = "Orbit Ads" if "Orbit Ads" in body else "Orbit"  # the app always gives it
    reading = classifier.classify("Re: your request", body, headers, company=company)
    assert reading.kind == kind and reading.confident


@pytest.mark.parametrize(
    "body",
    [
        "Hello, please note the email sent on 1 December regarding your request. Regards",
        "The query you raised with us has been marked as closed. You can log in to view it.",
        "We did not locate the identifiers you provided, so please send a copy of your passport.",
        # Begun and promised, not done.
        "Hi there, In response to your request, we have already initiated the necessary "
        "procedures to remove your personal data from Orbit's database, as provided. This "
        "process will be completed within the next few business days. All relevant data "
        "associated with your request will be permanently deleted from our systems.",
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
    # What they have, with no word of data, deleting or keeping: is the rest gone, was there
    # never any, or is it only not mentioned? Not clear, so it is asked, not chased.
    _LIST + "We do not have anything else about you.",
    _LIST + "We don't have anything else about you.",
    _LIST + "We have nothing else about you.",
    _LIST + "There is nothing else we have about you.",
    _LIST + "That is all we had about you.",
    _LIST + "That was all we ever had.",
    _LIST + "Beyond that we have nothing on you.",
    _LIST + "We do not have anything else.",
    _LIST + "We have nothing else.",
    _LIST + "You are not on anything else of ours.",
    _LIST + "There is nothing more here that is yours.",
    _LIST + "We have none of the other things you listed.",
    "We have removed you from our mailing list and have nothing else for you.",
    _LIST + "If you have any questions, please contact us. We have nothing else about you.",
    _LIST + "We only had one thing about you.",
    _LIST + "You were only on that list.",
    _LIST + "We still have your order history.",
]


# Beside the marketing sentence, a word about what the company has, had or has left.
WHAT_THEY_HAVE = [
    "We do not have anything else about you.",
    "We only had one thing about you.",
    "We still have some things about you.",
    "There are orders linked to you.",
    "We have no further updates on you.",
    "This was the only place we had you.",
    "We never had more than your email.",
    "Your email was the only thing we had.",
    "That's all we've got.",
    "That is all we've ever had.",
    "That's it from our side.",
    "You do not appear anywhere else.",
    "We can't find you anywhere else.",
    "You were only on that list.",
    "You have never been a customer.",
    "We searched and found no trace of you.",
    "The rest is gone.",
    "We still have your order history.",
    "We still have your phone number and address.",
    "Your purchase history stays with us.",
    "If you were on anything else, it has gone too.",
    "If you check, there is not anything else here.",
    "Nothing on our side is needed as we have you nowhere.",
    "We have no other emails from you.",
    "We have nothing else and no further emails will be sent.",
    "We\u2019ve got nothing else on you.",
    "There's nothing left.",
    "We hold nothing more.",
    "Nothing else is stored.",
    "I have nothing else for you on our side.",
    "There isn't anything else.",
    "There wasn't anything else here.",
    "You're not on anything else.",
    "There is nothing more here that is yours.",
    "We still have a copy.",
    "We still have the invoices.",
    "Your order history is still here.",
    "Your membership is still active.",
    "You are not on any other list.",
    "I can't see anything else under your name.",
    "We are not aware of anything else.",
    # Beside the everyday wordings further down that must still be chased.
    "Everything else has gone.",
    "There is nothing to delete.",
    "There are no more records.",
    "We only have your email address.",
    "You are not a customer of ours.",
    "We have no other information.",
    "We have not found you elsewhere.",
    "We deleted the account that was connected to you.",
    "Your order history is still here if you need it.",
    "Your membership is still active for another year.",
    "The only thing we can find is your email address.",
    "The only thing we can see is your order from 2021.",
    "You are not registered elsewhere.",
    "You are not subscribed elsewhere.",
    "We only have a small number of orders from you.",
    "We only have a limited order history for you.",
    "There are orders connected with you.",
    "We don't hold any other details.",
]
# The same words where they say nothing about what is held. These replies are still chased.
EVERYDAY = [
    "We have just unsubscribed you.",
    "I have just done this for you.",
    "We have only stopped the newsletter.",
    "Enjoy the rest of your day.",
    "That's all you need to do.",
    "That's all sorted for you.",
    "It's all done.",
    "That's it, you're unsubscribed.",
    "I hope that's everything.",
    "Check it hasn't gone to spam.",
    "You will hear nothing more from us.",
    "Nothing else needs to be done.",
    "There is nothing left to do.",
    "We would love to have you back.",
    "We have your request and have dealt with it.",
    "We have no control over emails already sent.",
    "We have some emails already scheduled, so you may get one more.",
    "We have other newsletters you may like.",
    "This is the only email you will get from us about this.",
    "We are only in the office Monday to Friday.",
    "This applies only in the UK.",
    "We remain here to help.",
    "If you'd like to stay in touch, follow us.",
    "We are sorry you had any trouble.",
    "If you think we have got it wrong, reply to this email.",
    "Tell us something about you.",
    "No sign-in is needed.",
    "You need do nothing more.",
    "You will receive nothing further from us.",
    "Discover everything we have to offer.",
    "There is nothing to worry about.",
    "If you need anything, please contact us.",
    "Should you need anything else, please contact us.",
    "Is there anything else I can help you with?",
    "If we can help with anything else, please ask.",
    "If there is anything else, let us know.",
    "You don't need to do anything.",
    "There is nothing else for you to do.",
    "There is nothing more you need to do.",
    "There isn't anything else you need to do.",
    "There is no more to do.",
    "Nothing further is required from you.",
    "You will not receive any further promotional emails.",
    "You will no longer receive anything from us.",
    "We will not send you anything else.",
    "You will not receive any more texts or emails.",
    "Hope everything is well.",
    "For all other enquiries, please call us.",
    "For anything else, please visit our help centre.",
    "All other rights reserved.",
    "We have done this for you.",
    "We have unsubscribed this address for you.",
    "We are here for you.",
    "We care about you.",
    "This email and any attachments are intended only for you.",
    "Please let me know if there is anything else I can do for you.",
    "If you have any other questions, please contact us.",
    "If we have any further questions we will be in touch.",
    "We have nothing further to add.",
    "We do not have anything else to add.",
    "Yours sincerely, Customer Support",
    "Yours faithfully, The Privacy Team",
    "Thank you for your patience.",
    "We have passed this to the team.",
    "I have done that for you today.",
    "We have also updated your preferences.",
    "Please allow up to 10 days for this to take effect.",
    "We hope to see you again soon.",
    "You can resubscribe at any time.",
    "Sorry to see you go.",
    # What has happened to the request, what is left to send, and who decides: none of it is
    # about what the company holds.
    "Your request has gone through.",
    "One email has gone out already, please ignore it.",
    "If something has gone wrong, please let us know.",
    "Check your junk folder in case it has gone there.",
    "There are no more emails scheduled.",
    "We have no further emails planned.",
    "We still have some emails in the queue, so you may get one more.",
    "There is nothing wrong with your request.",
    "There is nothing to pay.",
    "We only have a small team, so replies may be slow.",
    "Our team is still here to help.",
    "We are still here if you need us.",
    "The choice is yours.",
    "If you subscribed elsewhere, please unsubscribe there too.",
    "This link is still active for 7 days.",
    "We have nothing further to discuss.",
    "We have no other way to contact you.",
    "The rest is up to you.",
    "It's all about you.",
    "We would like to stay connected with you.",
    "If you are not a customer, please ignore this email.",
    "The only thing we ask is that you wait 48 hours.",
]


@pytest.mark.parametrize("more", WHAT_THEY_HAVE)
def test_a_word_about_what_they_have_is_not_only_marketing(more):
    assert not classifier.classify("Re: your request", _LIST + more).marketing_only


@pytest.mark.parametrize("footer", EVERYDAY)
def test_an_everyday_footer_is_still_only_marketing(footer):
    assert classifier.classify("Re: your request", _LIST + footer).marketing_only


def test_a_very_long_reply_is_read_quickly():
    import time

    for words in ("we don't really have ", "we we we we ", "there is nothing else that you "):
        started = time.process_time()  # the work itself, however busy the computer is
        classifier.WHAT_THEY_HAVE.search(words * 20000 + "x")
        assert time.process_time() - started < 2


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
        # The same words as "we have nothing else about you", in an everyday footer.
        _LIST + "If you have any other questions, please contact us.",
        _LIST + "If there is anything else we can help with, please contact us.",
        _LIST + "There is nothing more you need to do.",
        _LIST + "You will receive no further emails from us.",
        _LIST + "You will not get any more marketing from us.",
        _LIST + "Thank you for your patience.",
        _LIST + "Yours sincerely,\nThe Privacy Team",
        _LIST + "Should you need anything else, please contact us.",
        _LIST + "We have unsubscribed this address for you.",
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
