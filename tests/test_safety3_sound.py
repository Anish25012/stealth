"""Things the third safety review tried that held. Not proofs of a fault."""

import threading
import time

import pytest

from stealth.cases.state import Status, get_case
from stealth.core.errors import StealthError
from stealth.forms import flow
from stealth.forms.window import FormWindow
from tests.forms_helpers import FakeWindow, Server, broker, case_for, prepared, removal, sent
from tests.test_dashboard import app, client, demo, post, real, wait_for_job  # noqa: F401

pytestmark = pytest.mark.usefixtures("held_back_features_on")


@pytest.fixture
def live(profile):
    with Server() as site:
        site.pages["/"] = removal()
        b = broker(form_url=site.origin + "/")
        case = case_for(profile, b)
        profile.save_settings(forms="show")
        window = FormWindow(headless=True, demo_origin=site.origin)
        try:
            yield site, window, case, {b.id: b}
        finally:
            window.close()


def test_the_window_closed_from_elsewhere_while_sending(profile, live):
    """The app closed, or web forms switched off, with a form on its way."""
    site, window, case, brokers = live
    site.answer = lambda h: (time.sleep(4), h.html("ok"))
    item = prepared(profile, case, window, brokers)

    def close():
        while not site.posts:
            time.sleep(0.05)
        window.close()

    closer = threading.Thread(target=close)
    closer.start()
    out = sent(profile, item, window)
    closer.join()
    assert not out.sent and len(site.posts) == 1 and flow.may_have_gone(profile, case)
    assert not sent(profile, item, window).sent and len(site.posts) == 1


def test_the_browsers_own_check_stops_a_form(profile, live):
    site, window, case, brokers = live
    site.pages["/"] = removal(
        "<label>Phone<input type=tel name=phone pattern='0[0-9]{10}'></label>"
    )
    out = sent(profile, prepared(profile, case, window, brokers), window)
    assert "Nothing was sent" in out.reason and not flow.may_have_gone(profile, case)
    assert not site.posts and not profile.settings().forms_approved


def test_two_windows_on_one_company_send_once(profile, live):
    site, window, case, brokers = live
    other = FormWindow(headless=True, demo_origin=site.origin)
    try:
        one = prepared(profile, case, window, brokers)
        two = prepared(profile, case, other, brokers)
        site.answer = lambda h: h.html("Hello")
        assert not sent(profile, one, window).sent and not sent(profile, two, other).sent
        assert len(site.posts) == 1 and flow.may_have_gone(profile, case)
    finally:
        other.close()


def test_a_receipt_that_cannot_be_recorded_is_asked_about(profile, live, monkeypatch):
    _site, window, case, brokers = live
    item = prepared(profile, case, window, brokers)

    def locked(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(flow.engine, "mark_sent", locked)
    with pytest.raises(RuntimeError):
        flow.send(profile, item, window, actor="you")
    assert flow.may_have_gone(profile, case) and not profile.settings().forms_approved
    with pytest.raises(StealthError):
        flow.prepare(profile, case, window, brokers)


def test_it_went_is_not_an_approval(profile):
    b = broker()
    case = case_for(profile, b)
    profile.save_settings(forms="show")
    window = FakeWindow(page="Hello")
    sent(profile, flow.prepare(profile, case, window, {b.id: b}), window)
    window.close()
    flow.it_went(profile, case)
    assert get_case(profile.conn, case.id).status is Status.SENT
    assert not profile.settings().forms_approved


def test_settings_save_while_a_check_runs_and_answers_wait_their_turn(client, demo):  # noqa: F811
    with demo.lock.claim("Checking"):
        assert post(client, "/settings/forms", forms="show").status_code == 303
        assert post(client, "/cases/orbit-data/forms").status_code == 303
        early = post(client, "/forms/orbit-data/went")
        assert early.status_code >= 400 and early.status_code != 500
    with demo.store.open() as profile:
        s = profile.settings()
        assert s.forms == "show" and s.forms_off == ["orbit-data"]
