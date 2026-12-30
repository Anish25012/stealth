"""Proofs from the third safety review of web forms: what the app's pages say."""

import html
import re

import pytest

from stealth.cases.state import Status, find_case
from stealth.forms import flow
from tests.forms_helpers import FakeWindow
from tests.test_dashboard import app, client, demo, post, real, wait_for_job  # noqa: F401

pytestmark = pytest.mark.usefixtures("held_back_features_on")

ID = "orbit-data"


@pytest.fixture(autouse=True)
def _unlocked(monkeypatch):
    monkeypatch.setattr(flow, "AUTO_ALLOWED", True)
    FakeWindow.sent, FakeWindow.opened = [], []


def words(text):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def section(page, heading):
    return words(page.split(f'aria-labelledby="{heading}"', 1)[1].split("</section>")[0])


def test_settings_says_automatic_forms_need_autopilot(client, demo):  # noqa: F811
    with demo.store.open() as profile:
        profile.save_settings(forms="auto", forms_approved=3, autopilot=False)
        assert not flow._due(profile, demo.brokers(), None)  # nothing goes by itself
    assert "Autopilot" in section(client.get("/settings").text, "forms-h")


def test_autopilots_own_words_are_true_with_automatic_forms(client, demo):  # noqa: F811
    with demo.store.open() as profile:
        profile.save_settings(forms="auto", forms_approved=3, autopilot=True)
    said = section(client.get("/settings").text, "autopilot-h")
    asks = said.split("It still asks you before anything to do with", 1)[1].split(".")[0]
    assert "web forms" not in asks


def test_a_form_that_went_is_not_called_a_letter(client, demo, monkeypatch):  # noqa: F811
    def make():
        window = FakeWindow()
        window.demo_origin = demo.forms_site.origin
        return window

    monkeypatch.setattr(demo, "form_window", make)
    post(client, "/settings/forms", forms="show")
    wait_for_job(client, post(client, f"/forms/{ID}/fill"))
    post(client, f"/forms/{ID}/send", review=demo.review.token)
    with demo.store.open() as profile:
        assert find_case(profile.conn, ID).status is Status.SENT
    assert "Letter sent" not in words(client.get(f"/cases/{ID}").text.split("<main", 1)[1])
