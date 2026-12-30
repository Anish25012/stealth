"""Proofs from the third safety review of web forms: honest companies, ordinary mistakes.
Each test states a promise. Made-up people and companies; every site is on this computer."""

from datetime import UTC, datetime, timedelta

import pytest

from stealth import addresses, reach
from stealth.cases import engine
from stealth.cases.state import Status, get_case, transition
from stealth.core import clock
from stealth.core.errors import StealthError
from stealth.core.jurisdictions import for_country
from stealth.custom.blocklist import FixedBlocklist
from stealth.forms import flow
from stealth.forms.plan import Field, Seen, plan
from stealth.forms.window import NOT_OPEN, FormWindow
from stealth.registry.details import FULL
from stealth_app import tasks, views
from tests.forms_helpers import (
    FakeWindow,
    Server,
    broker,
    case_for,
    fake_window,
    prepared,
    removal,
    sent,
)
from tests.test_reply_types import Site

pytestmark = pytest.mark.usefixtures("held_back_features_on")


@pytest.fixture(autouse=True)
def _unlocked(monkeypatch):
    monkeypatch.setattr(flow, "AUTO_ALLOWED", True)
    FakeWindow.sent, FakeWindow.opened = [], []


@pytest.fixture
def one(profile):
    b = broker()
    case = case_for(profile, b)
    profile.save_settings(forms="show")
    return case, {b.id: b}


def go(profile, one, **kw):
    case, brokers = one
    with fake_window(**kw) as window:
        return sent(profile, flow.prepare(profile, case, window, brokers), window)


def the_task(profile, brokers):
    (task,) = [t for t in tasks.build(profile, brokers=brokers) if t.company == "Orbit"]
    return task


# Promise 5: Needs you tells the truth ---------------------------------------------------------


def test_after_it_did_not_go_needs_you_stops_saying_it_may_have(profile, one):
    case, brokers = one
    go(profile, one, page="Hello")
    flow.it_did_not_go(profile, case)
    assert "may have gone" not in the_task(profile, brokers).text


def test_a_new_round_does_not_show_the_last_rounds_trouble(profile, one):
    case, brokers = one
    go(profile, one, page="Hello")
    flow.it_went(profile, case)
    case = engine.apply_outcome(profile, get_case(profile.conn, case.id), "removed", actor="you")
    transition(profile.conn, case, Status.AWAITING_FORM, reason="repeat request due")
    assert "may have gone" not in the_task(profile, brokers).text


def test_the_history_does_not_say_stealth_pressed_send_when_nobody_did(profile, one):
    """The person is let through to a robot check, changes their mind and closes the form."""
    case, brokers = one
    with fake_window(robot=True) as window:
        item = flow.prepare(profile, case, window, brokers)
        flow.hand_over(profile, item, window)
        flow.let_go(profile, item)
    said = [entry.text for entry in views.timeline(profile, case)]
    assert "Stealth pressed send on their web form" not in said


# Promise 5: the clock starts on the day it went -----------------------------------------------


def test_a_form_sent_just_before_midnight_counts_from_that_day(profile, one):
    case, brokers = one
    late = datetime(2027, 1, 12, 23, 59, 50, tzinfo=UTC)
    clock.set_time(late)

    class Slow(FakeWindow):
        def send(self, plan):
            clock.set_time(late + timedelta(seconds=20))  # the answer takes twenty seconds
            return super().send(plan)

    window = Slow()
    try:
        item = flow.prepare(profile, case, window, brokers)
        assert flow.send(profile, item, window, actor="you").sent
    finally:
        window.close()
    assert get_case(profile.conn, case.id).last_request_on == late.date()


def test_a_robot_form_counts_from_the_day_it_left(profile, one):
    """The person sends it, and comes back to say so the next morning."""
    case, brokers = one
    day = datetime(2027, 1, 12, 20, 0, tzinfo=UTC)
    clock.set_time(day)
    with fake_window(robot=True) as window:
        item = flow.prepare(profile, case, window, brokers)
        flow.hand_over(profile, item, window)
        window.passed = 1  # it left now
        clock.set_time(day + timedelta(hours=13))
        assert flow.sent_by_person(profile, item, window).sent
    assert get_case(profile.conn, case.id).last_request_on == day.date()


# Promise 2: nothing more goes until the person has said ---------------------------------------


def test_no_letter_goes_while_a_form_may_have_gone(profile):
    """The daily check looks for an email address for form-only companies (`reach`)."""
    b = broker(category="other", form_url="https://orbit.test/remove")
    case = case_for(profile, b)
    profile.conn.execute("UPDATE cases SET broker_domain = 'orbit.test' WHERE id = ?", (case.id,))
    case = get_case(profile.conn, case.id)
    profile.save_settings(forms="show", autopilot=True)
    with fake_window() as window:
        window.domains = {"orbit.test"}
        item = flow.prepare(profile, case, window, {b.id: _at(b, "orbit.test")})
        window.page = "Hello"
        sent(profile, item, window)
    assert flow.may_have_gone(profile, case)
    site = Site({"https://orbit.test/privacy": "privacy@orbit.test"})
    reach.run(profile, {b.id: _at(b, "orbit.test")}, addresses.Lookups(site, FixedBlocklist()))
    assert get_case(profile.conn, case.id).status is Status.AWAITING_FORM  # not a queued letter


def _at(b, domain):
    from dataclasses import replace

    return replace(b, domain=domain)


@pytest.fixture
def live(profile):
    with Server() as site:
        b = broker(form_url=site.origin + "/")
        case = case_for(profile, b)
        profile.save_settings(forms="show")
        window = FormWindow(headless=True, demo_origin=site.origin)
        try:
            yield site, window, case, {b.id: b}
        finally:
            window.close()


@pytest.mark.parametrize("robot", [False, True])
def test_closing_the_window_before_send_is_known_to_have_sent_nothing(profile, live, robot):
    site, window, case, brokers = live
    site.pages["/"] = removal('<div class="g-recaptcha"></div>' if robot else "")
    item = prepared(profile, case, window, brokers)
    assert not item.plan.blockers and item.plan.robot_check is robot
    window._call(lambda: window._page.close())  # the person closes it, then presses the button
    with pytest.raises(StealthError) as told:
        if robot:
            flow.hand_over(profile, item, window)
        else:
            flow.send(profile, item, window, actor="you")
    assert not site.posts
    assert "Nothing was sent" in told.value.message and not flow.may_have_gone(profile, case)


# Promise 4: automatic sending -----------------------------------------------------------------


def test_a_form_that_fails_is_not_opened_again_every_day(profile):
    b = broker()
    case_for(profile, b)
    profile.save_settings(forms="auto", autopilot=True)

    class Down(FakeWindow):
        def open(self, url):
            super().open(url)
            raise StealthError(NOT_OPEN)

    for _day in range(3):
        flow.run(profile, {b.id: b}, Down, limit=5)
        clock.set_time(clock.now() + timedelta(days=1))
    assert len(FakeWindow.opened) == 1


def test_a_form_that_changes_as_it_is_filled_in_is_not_typed_into_every_day(profile):
    b = broker()
    case_for(profile, b)
    profile.save_settings(forms="auto", autopilot=True)
    typed = []

    class Changes(FakeWindow):
        def fill(self, plan):
            typed.append(plan.values)
            raise StealthError("The form mentions marketing, so please read it yourself.")

    for _day in range(3):
        flow.run(profile, {b.id: b}, Changes, limit=5)
        clock.set_time(clock.now() + timedelta(days=1))
    assert len(typed) == 1


def test_a_start_date_set_while_a_form_is_being_filled_in_counts(profile):
    b = broker()
    case_for(profile, b)
    profile.save_settings(forms="auto", autopilot=True)
    later = (clock.now().date() + timedelta(days=30)).isoformat()

    class Meanwhile(FakeWindow):
        def fill(self, plan):
            profile.save_settings(autopilot_from=later)

    flow.run(profile, {b.id: b}, Meanwhile, limit=5)
    assert not FakeWindow.sent


def test_a_form_stealth_will_send_by_itself_is_not_on_the_to_do_list(profile):
    b = broker()
    case = case_for(profile, b)
    profile.save_settings(forms="auto", autopilot=True)
    assert flow._due(profile, {b.id: b}, None) == [case]  # it goes at the next check
    found = [t for t in tasks.build(profile, brokers={b.id: b}) if t.group != tasks.OPTIONAL]
    assert found == []


# Promise 1: the right detail in the right box -------------------------------------------------

URL = "https://forms.orbit.example/request"


def decide(person, *fields):
    seen = Seen(URL, URL, "POST", list(fields), {"send": "Submit request"})
    return plan(seen, person, None, FULL, for_country("GB"), {"orbit.example"})


def test_a_county_is_not_typed_into_the_town_box(person):
    person.addresses = ["12 Acacia Avenue, Reading, Berkshire, RG1 4DJ"]
    p = decide(person, Field("t", "Town"), Field("p", "Postcode"))
    assert p.values.get("t") != "Berkshire"


def test_the_street_is_not_lost_when_there_is_one_address_line(person):
    person.addresses = ["Flat 2, 12 Acacia Avenue, Bristol, BS1 4DJ"]
    p = decide(
        person,
        Field("a", "Address line 1", required=True),
        Field("t", "Town", required=True),
        Field("p", "Postcode", required=True),
    )
    assert p.blockers or "Acacia Avenue" in " ".join(map(str, p.values.values()))


def test_a_box_called_only_contact_is_not_given_a_phone_number(person):
    p = decide(person, Field("e", "Email"), Field("c", "Contact"))
    assert "c" not in p.values


def test_a_second_name_box_is_not_filled_in_without_knowing_whose_it_is(person):
    """'Your details', then 'If you are asking for someone else': the words over a box are in
    its section's heading, which the plan never sees per box."""
    p = decide(
        person,
        Field("n", "Full name", "subject_name"),
        Field("e", "Email", "email"),
        Field("m", "Full name", "agent_name"),
    )
    assert "m" not in p.values
