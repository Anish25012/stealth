"""Attacker's proofs, third review: one company's page holding up everybody else's."""

import contextlib
import time

import pytest

from stealth.core.errors import StealthError
from stealth.forms import flow
from stealth.forms.window import FormWindow
from tests.forms_helpers import FakeWindow, Server, broker, case_for, prepared, removal
from tests.test_forms_limits import several

pytestmark = pytest.mark.usefixtures("held_back_features_on")


def test_a_huge_hidden_value_is_read_outside_the_time_limit(profile, monkeypatch):
    """The browser's side has a limit (WAIT); reading what it returned, in `plan`, has none."""
    monkeypatch.setattr("stealth.forms.window.WAIT", 30)
    spent, real = [], flow.plan

    def timed(*a, **kw):
        start = time.monotonic()
        try:
            return real(*a, **kw)
        finally:
            spent.append(time.monotonic() - start)

    monkeypatch.setattr(flow, "plan", timed)
    with Server() as site:
        site.pages["/"] = removal(
            "<input type=hidden name=token id=t>", more="<script>t.value='a '.repeat(2e7)</script>"
        )
        b = broker(category="other", region="EU", form_url=site.origin + "/")
        case = case_for(profile, b)
        profile.save_settings(forms="show")
        window = FormWindow(headless=True, demo_origin=site.origin)
        try:
            with contextlib.suppress(StealthError):
                prepared(profile, case, window, {b.id: b})
        finally:
            window.close()
    assert spent, "the page wasn't read at all"
    assert max(spent) < 30, f"deciding took {max(spent):.0f} s, with a limit of 30 s"


def test_forms_that_never_open_use_up_every_days_places(profile, monkeypatch):
    monkeypatch.setattr(flow, "AUTO_ALLOWED", True)
    FakeWindow.sent, FakeWindow.opened = [], []
    brokers = several(profile, "aaa", "bbb", "zzz")

    class Broken(FakeWindow):
        def open(self, url):
            super().open(url)
            if "zzz" not in url:
                raise StealthError("The company's page didn't open.")

    for _day in range(5):
        flow.run(profile, brokers, Broken, limit=2)
    assert FakeWindow.sent, "in five days the third company's form was never reached"
