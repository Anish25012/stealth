"""The dashboard's web form controls, using only local companies."""

from dataclasses import replace
from http.client import HTTPConnection
from urllib.parse import urlencode

import pytest

from stealth import cycle
from stealth.cases import engine
from stealth.cases.state import Status, find_case
from stealth.db import events
from stealth.demo import DASHBOARD_BROKERS
from stealth.forms import flow
from stealth.forms.plan import Field, Seen
from stealth.forms.window import FormWindow
from stealth.registry.loader import Selection
from stealth_app import tasks
from tests.test_dashboard import app, client, demo, post, real, wait_for_job  # noqa: F401
from tests.test_forms_flow import check_evidence

# These prove the feature itself, which this version holds back: see held_back_features_on.
pytestmark = pytest.mark.usefixtures("held_back_features_on")

ID = "orbit-data"
FORM = "/forms/" + ID
CASE = "/cases/" + ID


@pytest.fixture(autouse=True)
def _auto_unlocked(monkeypatch):
    """These tests cover the automatic path itself; the shipped lock has its own test."""
    monkeypatch.setattr("stealth.forms.flow.AUTO_ALLOWED", True)


@pytest.fixture(params=["browser", "local"])
def window_type(request, demo, monkeypatch):  # noqa: F811
    """Also exercise app and engine together on hosts without a browser."""
    if request.param == "browser":
        return
    site = demo.forms_site

    class LocalWindow(FormWindow):
        def open(self, url):
            assert self.accepts(url) and url == site.origin

        def read(self):
            fields = [Field("name", "Name"), Field("email", "Email")]
            if site.page == "id":
                fields.append(Field("proof", "ID", type="file"))
            return Seen(
                site.origin,
                site.origin + "/submit",
                "POST",
                fields,
                {"go": "Send"},
                robot_check=site.page == "robot",
            )

        def fill(self, plan):
            assert plan.values.keys() == {"name", "email"}

        def picture(self):
            return b"\x89PNG"

        def result(self):
            return site.origin, "Request"

        def send(self, plan):
            conn = HTTPConnection("127.0.0.1", site.server.server_port, timeout=3)
            try:
                conn.request("POST", "/submit", urlencode(plan.values))
                return site.origin, conn.getresponse().read().decode()
            finally:
                conn.close()

    monkeypatch.setattr(demo, "form_window", lambda: LocalWindow(demo_origin=site.origin))


def show(client):  # noqa: F811
    assert post(client, "/settings/forms", forms="show").status_code == 303


def fill(client, demo):  # noqa: F811
    show(client)
    demo.search_window().headless = True
    job, _ = wait_for_job(client, post(client, FORM + "/fill"))
    if job.error and "search window" in job.error:
        pytest.skip("no Edge or Chrome on this machine")
    assert job.state == "done", job.error
    assert job.next_url == FORM
    html = client.get(FORM).text
    token = demo.review.token
    assert token in html
    return html, token


def test_review(client, demo, window_type):  # noqa: F811
    with demo.store.open() as profile:
        profile.save_settings(forms_approved=2)
    html, token = fill(client, demo)
    assert "Your email address" in html and "Your name" in html and "Send it" in html
    picture = client.get(FORM + "/picture")
    assert picture.headers["cache-control"] == "no-store"
    assert picture.content.startswith(b"\x89PNG")
    item = demo.review.item
    with demo.store.open() as profile:
        person = profile.person()
        # What was typed is listed as words, and nothing else about the person is on the page.
        assert person.display_name in html and person.emails[0] in html
        for value in [*person.emails[1:], *person.addresses, *person.phones]:
            assert value not in html
    result = post(client, FORM + "/send", review=token)
    assert result.headers["location"] == CASE
    assert "Orbit Data confirmed it" in client.get(CASE).text
    assert "You've approved 3 forms" in client.get("/needs").text
    post(client, FORM + "/send", review=token)
    with demo.store.open() as profile:
        assert not flow.send(profile, item, item.window, actor="you").sent
        assert profile.settings().forms_approved == 3
        assert profile.settings().forms == "show"
        case = find_case(profile.conn, ID)
        assert case.status is Status.SENT
        check_evidence(profile, case)
    assert len(demo.forms_site.posts) == 1


@pytest.mark.parametrize("page", ["plain", "robot", "id", "error"])
def test_stop(client, demo, page, window_type):  # noqa: F811
    demo.forms_site.page = page
    html, token = fill(client, demo)
    window = demo.review.item.window
    if page in {"robot", "id"}:
        assert FORM + "/send" not in html
        if page == "robot":
            # The way out is opened only when the person asks for the robot check.
            assert "Go to the robot check" in html and FORM + "/robot" in html
            assert FORM + "/sent" not in html
        else:
            assert "proof of identity" in html and CASE + "/form-done" in html
    if page == "error":
        result = post(client, FORM + "/send", review=token)
        assert (
            "The page reported an error." in result.text
            and f'action="{FORM}/send"' not in result.text
        )
        post(client, FORM + "/send", review=token)
        assert len(demo.forms_site.posts) == 1
    else:
        post(client, FORM + "/cancel", review=token)
        assert not demo.forms_site.posts
    assert demo.review is None and window._context is None
    assert not demo.forms_site.clicks
    assert client.get(FORM + "/picture").status_code == 404


def test_choices(client, demo):  # noqa: F811
    assert "Orbit Data only takes requests" in client.get("/needs").text
    show(client)
    assert post(client, "/settings/forms", forms="auto").status_code == 400
    assert "You've approved 0" in client.get("/settings").text
    assert "Stealth can fill in Orbit Data" in client.get("/needs").text
    with demo.store.open() as profile:
        case = find_case(profile.conn, ID)
        events.append(profile.conn, "form_blocked", case_id=case.id, reason="Check this box.")
        profile.save_settings(forms_approved=3)
        count = tasks.count(tasks.for_profile(profile))
    html = client.get("/needs").text
    assert "Orbit Data&#39;s form needs you: Check this box." in html
    assert f'aria-label="{count} waiting"' in html
    assert post(client, "/settings/forms", forms="auto").status_code == 303
    assert post(client, CASE + "/forms").status_code == 303
    assert FORM not in client.get("/needs").text
    assert "Fill in this company's form for me" in client.get(CASE).text


def test_cycle(demo, window_type):  # noqa: F811
    made = []
    demo.search_window().headless = True

    def make():
        window = demo.form_window()
        made.append(window)
        return window

    with demo.store.open() as profile:

        def run():
            return cycle.run_cycle(
                profile,
                demo.brokers(),
                *demo.mail(profile),
                sleep=demo.sleep,
                hold_for_approval=True,
                make_window=make,
            )

        profile.save_settings(forms="show", autopilot=True)
        run()
        profile.save_settings(forms="auto", forms_off=[ID])
        run()
        assert not made
        profile.save_settings(forms_off=[])
        report = run()
        assert len(made) == 1
        if report.forms.blocked:
            case = find_case(profile.conn, ID)
            reason = events.for_case(profile.conn, case.id)[-1]["payload"]["reason"]
            if "search window" in reason:
                pytest.skip("no Edge or Chrome on this machine")
        assert report.forms.sent == [ID]
        assert report.form_lines == ["Form sent to Orbit Data."]


def test_local_address_refused(client, real, profile):  # noqa: F811
    broker = replace(DASHBOARD_BROKERS[ID], form_url="http://127.0.0.1:1/")
    real._brokers = {ID: broker}
    engine._create_for(profile, Selection(broker, "core"), hold=True)
    show(client)
    job, page = wait_for_job(client, post(client, FORM + "/fill"))
    assert job.state == "failed" and "not an approved company form address" in page.text


def test_csrf(client, demo):  # noqa: F811
    for path in [
        "/settings/forms",
        CASE + "/forms",
        *(FORM + "/" + a for a in ("fill", "send", "sent", "cancel", "robot", "went", "not-gone")),
    ]:
        assert client.post(path).status_code == 403
