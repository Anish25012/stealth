"""Ticks on a page gone back to, when its list changed meanwhile: each stays with its own company
(the desktop review's finding C1)."""

import pytest

pytest.importorskip("playwright.sync_api")

from stealth.cases import engine
from tests.helpers import email_broker, registry
from tests.test_busy import COMPANIES, Letters, live, world  # noqa: F401
from tests.test_motion import browser  # noqa: F401

TICKS = """() => Object.fromEntries([...document.querySelectorAll('main .letter')].map((a) =>
  [a.querySelector('input').value, a.querySelector('input').checked]))"""


def leave_and_come_back(live, change, ready):  # noqa: F811
    live.click('.sidebar .nav a[href="/help"]')
    live.wait_for_function("() => document.title.startsWith('Help')")
    change()
    live.evaluate("history.back()")
    live.wait_for_function(ready)
    live.wait_for_timeout(500)


def test_an_unticked_letter_stays_unticked(live):  # noqa: F811
    live.goto(live.base + "/approve")
    live.locator("input[value=acme]").uncheck()

    def a_new_letter_is_written():  # what the daily check does with a new company on the list
        w = live.world
        with w.store.open(w.id) as profile:
            engine.open_cases(profile, registry(email_broker("aaa")), hold=True)

    leave_and_come_back(
        live, a_new_letter_is_written, "() => document.querySelector('main input[value=aaa]')"
    )
    ticks = live.evaluate(TICKS)
    with live.expect_navigation():
        live.locator("button[value=approve]").click()
    live.wait_for_timeout(3000)
    assert ticks["acme"] is False, ticks
    assert "acme" not in live.world.sent_to()


def test_an_unticked_follow_up_stays_unticked(live):  # noqa: F811
    w = live.world
    first, *rest = COMPANIES
    with w.store.open(w.id) as profile:
        engine.approve(profile, rest)
        engine.send_requests(
            profile, w.ws.brokers(), Letters(), sleep=lambda _s: None, hold_for_approval=True
        )
    w.post("/details/add", kind="email", value="other@example.org")
    live.goto(live.base + "/details/follow-up")
    ticks = """() => Object.fromEntries([...document.querySelectorAll('main .rows li')].map((a) =>
      [a.querySelector('.row-title').textContent, a.querySelector('[name=pair]').checked]))"""
    box = live.locator("main .rows li").first.locator("[name=pair]")
    box.uncheck()
    before = live.evaluate(ticks)
    unticked = next(k for k, v in before.items() if not v)

    def another_was_written_to():
        # As a check does for a letter approved earlier: written without the new address.
        with w.store.open(w.id) as profile:
            person = profile.person()
            profile.conn.execute("BEGIN")
            profile.conn.execute("ROLLBACK")
            keep = list(person.emails)
            person.emails = ["sam@example.org"]
            profile.save_person(person)
            engine.approve(profile, [first])
            engine.send_requests(
                profile, w.ws.brokers(), Letters(), sleep=lambda _s: None, hold_for_approval=True
            )
            person.emails = keep
            profile.save_person(person)

    leave_and_come_back(
        live,
        another_was_written_to,
        f"() => document.querySelectorAll('main .rows li').length > {len(before)}",
    )
    after = live.evaluate(ticks)
    assert after[unticked] is False, after
