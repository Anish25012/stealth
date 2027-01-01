"""A web form that is waiting, on its way, or tried already: what else may happen meanwhile.

The near misses of the third safety review's findings (`test_safety3_flow.py`)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from stealth import addresses, reach
from stealth.cases import engine
from stealth.cases.state import Status, find_case, get_case, transition
from stealth.core import clock
from stealth.core.errors import StealthError
from stealth.custom.blocklist import FixedBlocklist
from stealth.db import events
from stealth.forms import flow
from stealth.forms.window import SENDING, SHUT, FormWindow
from stealth_app import tasks, views
from tests.forms_helpers import FakeWindow, broker, case_for, fake_window, sent
from tests.test_dashboard import app, client, demo, post, real, wait_for_job  # noqa: F401
from tests.test_reply_types import Site

pytestmark = pytest.mark.usefixtures("held_back_features_on")

DAY = datetime(2027, 1, 12, 20, 0, tzinfo=UTC)
ID = "orbit-data"


@pytest.fixture(autouse=True)
def _unlocked(monkeypatch):
    monkeypatch.setattr(flow, "AUTO_ALLOWED", True)
    FakeWindow.sent, FakeWindow.opened = [], []


@pytest.fixture
def one(profile):
    """A company that `reach` would look up: not a people-search site."""
    b = replace(broker(category="other", form_url="https://orbit.test/remove"), domain="orbit.test")
    case = case_for(profile, b)
    profile.save_settings(forms="show", autopilot=True)
    return case, {b.id: b}


def look_up(profile, brokers, site=None):
    site = site or Site({"https://orbit.test/privacy": "privacy@orbit.test"})
    return reach.run(profile, brokers, addresses.Lookups(site, FixedBlocklist()))


def status(profile, case):
    return get_case(profile.conn, case.id).status


def kinds(profile, case):
    return [e["type"] for e in events.for_case(profile.conn, case.id)]


def the_tasks(profile, brokers):
    return [t for t in tasks.build(profile, brokers=brokers) if t.company == "Orbit"]


# Nothing else goes meanwhile ------------------------------------------------------------


@pytest.mark.parametrize("robot", [False, True])
def test_no_letter_while_a_form_waits_for_the_person(profile, one, robot):
    case, brokers = one
    with fake_window(robot=robot) as window:
        item = flow.prepare(profile, case, window, brokers)
        flow.wait_for_person(profile, item)
        assert not reach.due(profile) and not look_up(profile, brokers).switched
        if robot:
            flow.hand_over(profile, item, window)
            assert not reach.due(profile)
        flow.let_go(profile, item)
    # Closed, and nothing left: the address may be looked for now.
    assert look_up(profile, brokers).switched == ["Orbit"]
    assert status(profile, case) is Status.QUEUED


def test_a_form_filled_in_while_the_address_is_looked_up(profile, one):
    case, brokers = one
    with fake_window() as window:

        class Meanwhile(Site):
            def __call__(self, url):
                if not flow.pending(profile, case):
                    item = flow.prepare(profile, case, window, brokers)
                    flow.wait_for_person(profile, item)
                return super().__call__(url)

        report = look_up(
            profile, brokers, Meanwhile({"https://orbit.test/privacy": "dpo@orbit.test"})
        )
    assert not report.switched and status(profile, case) is Status.AWAITING_FORM
    assert reach.EVENT not in kinds(profile, case)


def test_the_daily_check_leaves_a_form_the_person_has_open(profile, one):
    case, brokers = one
    profile.save_settings(forms="auto")
    with fake_window() as window:
        item = flow.prepare(profile, case, window, brokers)
        flow.wait_for_person(profile, item)
        flow.run(profile, brokers, FakeWindow, limit=5)
        assert len(FakeWindow.opened) == 1 and not FakeWindow.sent
        assert the_tasks(profile, brokers)  # and it is still on the list
        assert sent(profile, item, window).sent
    assert len(FakeWindow.sent) == 1


def test_last_rounds_form_holds_nothing_back(profile, one):
    case, brokers = one
    with fake_window() as window:
        flow.wait_for_person(profile, flow.prepare(profile, case, window, brokers))
    engine.form_done(profile, case.broker_id)  # they sent it by hand
    case = engine.apply_outcome(profile, get_case(profile.conn, case.id), "removed", actor="you")
    case = transition(profile.conn, case, Status.AWAITING_FORM, reason="repeat request due")
    assert not flow.pending(profile, case) and [c.id for c in reach.due(profile)] == [case.id]


# The day it left ------------------------------------------------------------


@pytest.mark.parametrize("closed", [False, True])
def test_it_went_counts_from_the_day_stealth_saw_it_leave(profile, one, closed):
    """Let through to the robot check one evening, sent the next day, answered the day after."""
    case, brokers = one
    clock.set_time(DAY)
    with fake_window(robot=True, page="Hello") as window:
        item = flow.prepare(profile, case, window, brokers)
        flow.hand_over(profile, item, window)
        window.passed, window.left_at = 1, DAY + timedelta(days=1)
        clock.set_time(DAY + timedelta(days=2))
        if closed:
            flow.let_go(profile, item)
        else:
            assert flow.sent_by_person(profile, item, window).maybe
    done = flow.it_went(profile, get_case(profile.conn, case.id))
    assert done.last_request_on == (DAY + timedelta(days=1)).date()
    assert done.deadline_on > done.last_request_on


# One try for each request ------------------------------------------------------------


def test_it_did_not_go_is_not_a_reason_to_send_it_unasked(profile, one):
    case, brokers = one
    profile.save_settings(forms="auto")
    flow.run(profile, brokers, lambda: FakeWindow(page="Hello"), limit=5)
    assert flow.may_have_gone(profile, case)
    flow.it_did_not_go(profile, case)
    flow.run(profile, brokers, FakeWindow, limit=5)
    assert len(FakeWindow.sent) == 1
    (task,) = the_tasks(profile, brokers)
    assert task.button == "Fill in the form"


def test_the_next_round_is_tried_again(profile, one):
    case, brokers = one
    profile.save_settings(forms="auto")
    flow.run(profile, brokers, lambda: FakeWindow(error=StealthError("No.")), limit=5)
    flow.it_went(profile, case)
    case = engine.apply_outcome(profile, get_case(profile.conn, case.id), "removed", actor="you")
    transition(profile.conn, case, Status.AWAITING_FORM, reason="repeat request due")
    assert flow.run(profile, brokers, FakeWindow, limit=5).sent == ["orbit"]


def test_autopilot_switched_off_while_a_form_is_being_filled_in(profile, one):
    case, brokers = one
    profile.save_settings(forms="auto")

    class Meanwhile(FakeWindow):
        def fill(self, plan):
            profile.save_settings(autopilot=False)

    flow.run(profile, brokers, Meanwhile, limit=5)
    assert not FakeWindow.sent and not flow.pending(profile, case)
    assert the_tasks(profile, brokers)  # theirs again


# The to-do list ------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "listed"),
    [
        ({}, False),
        ({"autopilot_from": "2099-01-01"}, False),  # it goes then
        ({"autopilot": False}, True),
        ({"forms": "show"}, True),
        ({"forms_off": ["orbit"]}, True),
    ],
)
def test_a_form_is_listed_only_if_it_waits_for_the_person(profile, one, change, listed):
    _case, brokers = one
    profile.save_settings(forms="auto", autopilot=True)
    profile.save_settings(**change)
    assert bool(the_tasks(profile, brokers)) is listed


def test_a_form_that_needs_the_person_is_listed_on_auto(profile, one):
    _case, brokers = one
    profile.save_settings(forms="auto")
    flow.run(profile, brokers, lambda: FakeWindow(robot=True), limit=5)
    (task,) = the_tasks(profile, brokers)
    assert "Complete the robot check" in task.text


def test_an_optional_companys_form_is_listed_on_auto(profile):
    b = broker(tier="extended")
    case_for(profile, b, "extended")
    profile.save_settings(forms="auto", autopilot=True)
    assert the_tasks(profile, {b.id: b})


# What is certain ------------------------------------------------------------


@pytest.mark.parametrize(
    ("stage", "opened", "certain"),
    [
        (SHUT, False, True),
        (SHUT, True, False),  # shut again after a try nobody can speak for
        (SENDING, True, False),
    ],
)
def test_only_a_gate_that_was_never_opened_is_certain(stage, opened, certain):
    window = FormWindow()
    window._stage, window._opened = stage, opened
    try:
        with pytest.raises(Exception):  # noqa: B017 - there is no page: whatever that raises
            window._check_first(None)
        assert window.nothing_sent is certain
    finally:
        window.close()


# Words ------------------------------------------------------------


def test_a_form_company_reached_by_email_got_a_letter(profile, one):
    case, brokers = one
    look_up(profile, brokers)
    case = engine.mark_sent(
        profile, get_case(profile.conn, case.id), engine.jurisdiction_of(profile), actor="stealth"
    )
    (row,) = [r for r in views.rows(profile) if r.case.id == case.id]
    assert row.info.label == "Letter sent"
    assert "Now: Letter sent" in [e.text for e in views.timeline(profile, case)]


@pytest.mark.parametrize("mode", ["off", "show", "auto"])
def test_what_autopilot_says_about_web_forms(client, demo, mode):  # noqa: F811
    with demo.store.open() as profile:
        profile.save_settings(forms=mode, forms_approved=3, autopilot=True)
    page = " ".join(client.get("/settings").text.split())
    asks = page.split("It still asks you before anything to do with", 1)[1].split("</p>")[0]
    assert ("<strong>web forms</strong>, <strong>deleting" in asks) is (mode != "auto")
    assert ("so it sends those too" in asks) is (mode == "auto")
    company = client.get(f"/cases/{ID}").text
    assert ("Autopilot fills in and sends this form" in company) is (mode == "auto")


@pytest.mark.parametrize("how", ["cancel", "the app closing", "form-done"])
def test_a_form_that_is_closed_is_no_longer_waiting(client, demo, monkeypatch, how):  # noqa: F811
    def make():
        window = FakeWindow()
        window.demo_origin = demo.forms_site.origin
        return window

    monkeypatch.setattr(demo, "form_window", make)
    post(client, "/settings/forms", forms="show")
    wait_for_job(client, post(client, f"/forms/{ID}/fill"))
    with demo.store.open() as profile:
        assert flow.pending(profile, find_case(profile.conn, ID))
    if how == "cancel":
        post(client, f"/forms/{ID}/cancel", review=demo.review.token)
    elif how == "form-done":
        post(client, f"/cases/{ID}/form-done")
    else:
        from stealth_app import workspace

        workspace.forget(demo)
    assert demo.review is None
    with demo.store.open() as profile:
        case = find_case(profile.conn, ID)
        assert not flow.pending(profile, case)
        assert ("form_closed" in kinds(profile, case)) is (how != "form-done")
