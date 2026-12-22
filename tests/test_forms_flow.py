from dataclasses import replace

import pytest

from stealth.cases import engine
from stealth.cases.state import Status, get_case
from stealth.core.errors import StealthError
from stealth.db import events
from stealth.devmail.forms_site import FormsSite
from stealth.forms import flow
from stealth.forms.window import FormWindow
from stealth.registry.loader import Broker, Selection
from stealth.scan.assisted import NoBrowser


@pytest.fixture
def site():
    with FormsSite() as server:
        yield server


@pytest.fixture
def setup(profile, site):
    broker = Broker(
        "orbit",
        "Orbit",
        "orbit.example",
        "EU",
        "other",
        "form",
        None,
        site.origin + "/?secret=hidden",
        "",
        "",
        "",
        (),
        "extended",
        1.0,
    )
    case = engine._create_for(profile, Selection(broker, "extended"), hold=True)
    return case, {broker.id: broker}


@pytest.fixture
def window(site):
    w = FormWindow(headless=True, demo_origin=site.origin)
    try:
        yield w
    finally:
        w.close()


def prepare(profile, setup, window):
    case, brokers = setup
    profile.save_settings(forms="show")
    try:
        return flow.prepare(profile, case, window, brokers)
    except NoBrowser:
        pytest.skip("no Edge or Chrome on this machine")


def test_show(profile, site, setup, window, caplog, person):
    site.page = "details"
    item = prepare(profile, setup, window)
    assert not site.posts and item.picture.startswith(b"\x89PNG")
    assert not flow.send(profile, item, window, actor="stealth").sent
    assert flow.send(profile, item, window, actor="you").sent
    assert not flow.send(profile, item, window, actor="you").sent
    assert len(site.posts) == 1
    post = site.posts[0]
    assert post["phone"] == post["address"] == [""]
    assert post["request"] == ["delete"] and post["email"] == person.emails[:1]
    assert profile.settings().forms_approved == 1
    assert get_case(profile.conn, item.case.id).status is Status.SENT
    check_evidence(profile, item.case)
    history = events.for_case(profile.conn, item.case.id)
    assert history[-1]["actor"] == "you"
    assert next(e for e in history if e["type"] == "form_filled")["payload"]["fields"] == [
        "name",
        "email",
        "request",
        "message",
        "declaration",
    ]
    for value in [person.display_name, *person.emails, *person.phones, *person.addresses, "secret"]:
        assert value not in str(history) + caplog.text


def check_evidence(profile, case):
    rows = profile.conn.execute(
        "SELECT * FROM artifact WHERE case_id=? ORDER BY id", (case.id,)
    ).fetchall()
    assert [r["kind"] for r in rows] == ["form_filled", "form_sent"]
    for row in rows:
        assert (profile.folder / row["path"]).read_bytes().startswith(b"\x89PNG")


@pytest.mark.parametrize("page", ["id", "marketing", "account", "outside", "changed", "robot"])
def test_blocked(profile, site, setup, window, page):
    site.page = page
    item = prepare(profile, setup, window)
    if page == "robot":
        assert item.plan.robot_check and item.picture and not item.plan.blockers
    else:
        assert item.plan.blockers and not item.plan.values
    assert not flow.send(profile, item, window, actor="you").sent
    assert not site.posts and not site.clicks
    if page == "robot":
        window._call(lambda: window._page.locator("form > button").click())
        assert flow.sent_by_person(profile, item, window).sent
        assert not site.clicks and not profile.settings().forms_approved


def test_redirect(profile, site, setup, window):
    site.page = "redirect"
    with pytest.raises(StealthError):
        prepare(profile, setup, window)
    assert not site.posts


@pytest.mark.parametrize("page", ["plain", "error", "robot", "show"])
def test_daily(profile, site, setup, window, page):
    case, brokers = setup
    site.page = page
    profile.save_settings(forms="show" if page == "show" else "auto")
    try:
        window.open(site.origin)
    except NoBrowser:
        pytest.skip("no Edge or Chrome on this machine")

    def make():
        return FormWindow(headless=True, demo_origin=site.origin)

    report = flow.run(profile, brokers, make, limit=1)
    assert not profile.settings().forms_approved and not site.clicks
    if page in ("show", "robot"):
        assert not site.posts
        assert (report.ready if page == "show" else report.blocked) == ["orbit"]
        return
    check_evidence(profile, case)
    if page == "plain":
        assert report.sent == ["orbit"]
        assert get_case(profile.conn, case.id).status is Status.SENT
        assert events.for_case(profile.conn, case.id)[-1]["payload"]["what"] == "form"
    else:
        assert report.blocked == ["orbit"]
        assert get_case(profile.conn, case.id).status is Status.AWAITING_FORM
        flow.run(profile, brokers, make, limit=1)
    assert len(site.posts) == 1


def test_off(profile, setup, window):
    case, brokers = setup
    assert profile.settings().forms == "off"
    for mode, excluded in [("off", []), ("auto", ["orbit"])]:
        profile.save_settings(forms=mode, forms_off=excluded)
        flow.run(profile, brokers, lambda: pytest.fail("opened"), limit=1)
        with pytest.raises(StealthError):
            flow.prepare(profile, case, window, brokers)
    profile.save_settings(forms="show", forms_off=[])
    assert not flow.waiting(profile, brokers, skip=lambda c: True)


@pytest.mark.parametrize("url", ["https://127.0.0.1", "https://192.168.1.1"])
def test_private(profile, setup, url):
    case, brokers = setup
    profile.save_settings(forms="show")
    w = FormWindow(headless=True)
    try:
        for custom in (False, True):
            if custom:
                profile.conn.execute("UPDATE cases SET custom_url=? WHERE id=?", (url, case.id))
            broker = replace(brokers["orbit"], domain=url[8:], form_url=url)
            with pytest.raises(StealthError, match="approved"):
                flow.prepare(profile, case, w, {"orbit": broker})
    finally:
        w.close()


@pytest.mark.parametrize("mode", ["auto", "show", "error"])
def test_receipt_without_browser(profile, setup, site, mode):
    from stealth.forms.plan import Field, Seen

    class LocalWindow(FormWindow):
        def open(self, url):
            assert self.accepts(url)

        def read(self):
            return Seen(site.origin, site.origin, "POST", [Field("a", "Name")], {"b": "Submit"})

        def fill(self, plan):
            assert plan.values == {"a": "Test Person"}

        def picture(self):
            return b"\x89PNG"

        def result(self):
            return site.origin, "Request form"

        def send(self, plan):
            return site.origin, "Error" if mode == "error" else "Your request has been received"

    case, brokers = setup
    profile.save_settings(forms="show" if mode == "show" else "auto")

    def make():
        return LocalWindow(demo_origin=site.origin)

    if mode == "show":
        w = make()
        try:
            item = flow.prepare(profile, case, w, brokers)
            assert flow.send(profile, item, w, actor="you").sent
            assert not flow.send(profile, item, w, actor="you").sent
        finally:
            w.close()
    else:
        report = flow.run(profile, brokers, make, limit=1)
        assert (report.blocked if mode == "error" else report.sent) == ["orbit"]
        if mode == "auto":
            assert events.for_case(profile.conn, case.id)[-1]["payload"]["what"] == "form"
    check_evidence(profile, case)
    assert profile.settings().forms_approved == int(mode == "show")
    assert get_case(profile.conn, case.id).status is (
        Status.AWAITING_FORM if mode == "error" else Status.SENT
    )


@pytest.mark.parametrize(
    "marker",
    [
        "g-recaptcha",
        "h-captcha",
        "cf-turnstile",
        "I'm not a robot",
        "Image puzzle",
        "Press and hold",
        "challenge",
    ],
)
def test_robot_markers(profile, site, setup, window, marker):
    from unittest.mock import patch

    from stealth.devmail.forms_site import EXTRA

    site.page = "robot"
    with patch.dict(EXTRA, robot=f'<div class="{marker}">{marker}</div>'):
        item = prepare(profile, setup, window)
        assert item.plan.robot_check and item.picture
        assert not flow.send(profile, item, window, actor="you").sent
        assert not site.posts


def test_changed_after_review(profile, site, setup, window):
    item = prepare(profile, setup, window)
    window._call(
        lambda: window._page.evaluate("document.forms[0].action='http://127.0.0.1:1/other'")
    )
    with pytest.raises(StealthError):
        flow.send(profile, item, window, actor="you")
    assert not site.posts and not profile.settings().forms_approved


def test_form_settings(profile):
    from stealth.core.errors import ProfileError

    for change in [{"forms": "always"}, {"forms_approved": -1}, {"forms_off": "orbit"}]:
        with pytest.raises(ProfileError):
            profile.save_settings(**change)
    profile.save_settings(forms="show", forms_approved=3, forms_off=["orbit"])
    assert flow.can_offer_auto(profile.settings())
    assert profile.settings().forms == "show"
    assert profile.settings().forms_off == ["orbit"]
