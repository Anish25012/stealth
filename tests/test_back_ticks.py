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


def until(live, arrived):  # noqa: F811
    """Wait for something a route handler writes down, however slow the computer is. Handlers run
    while the page waits, so this waits in short steps."""
    for _ in range(300):
        if arrived():
            return
        live.wait_for_timeout(50)
    raise AssertionError("nothing arrived within 15 seconds")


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


def held(live):  # noqa: F811
    return live.world.settings().held_back


def by_the_menu_and_back(live):  # noqa: F811
    """Away through the menu, and back to the letters through the links, as a person goes."""
    live.click('.sidebar .nav a[href="/help"]')
    live.wait_for_function("() => document.title.startsWith('Help')")
    live.click('.sidebar .nav a[href="/"]')
    live.locator('main a[href^="/approve"]').first.click()
    live.wait_for_function("() => document.querySelector('main input[name=broker][value=acme]')")
    live.wait_for_timeout(500)


def test_an_unticked_letter_is_still_unticked_by_the_menu_and_in_a_new_window(live):  # noqa: F811
    live.goto(live.base + "/approve")
    with live.expect_response("**/approve/hold") as saved:
        live.locator("input[name=broker][value=acme]").uncheck()
    assert saved.value.status == 204
    assert held(live) == ["acme"]
    by_the_menu_and_back(live)
    ticks = live.evaluate(TICKS)
    assert ticks == {"acme": False, "bolt": True, "crane": True, "delta": True}
    live.goto(live.base + "/approve")  # loaded whole, as a window opened later does
    assert live.evaluate(TICKS)["acme"] is False
    with live.expect_navigation():
        live.locator("button[value=approve]").click()
    live.wait_for_timeout(3000)
    assert "acme" not in live.world.sent_to() and "bolt" in live.world.sent_to()
    live.goto(live.base + "/approve")
    assert live.evaluate(TICKS) == {"acme": False}  # until the person changes it
    with live.expect_response("**/approve/hold"):
        live.locator("input[name=broker][value=acme]").check()
    assert held(live) == []
    by_the_menu_and_back(live)
    assert live.evaluate(TICKS) == {"acme": True}


def test_quick_changes_to_one_tick_end_as_the_last_one(live):  # noqa: F811
    live.goto(live.base + "/approve")
    box = live.locator("input[name=broker][value=bolt]")
    for _ in range(3):
        box.uncheck()
        box.check()
    box.uncheck()
    live.wait_for_function("() => true")
    live.wait_for_timeout(1500)
    assert held(live) == ["bolt"]
    by_the_menu_and_back(live)
    assert live.evaluate(TICKS)["bolt"] is False


def test_a_tick_that_cant_be_kept_is_said(live):  # noqa: F811
    live.goto(live.base + "/approve")
    live.route("**/approve/hold", lambda route: route.abort())
    live.locator("input[name=broker][value=crane]").uncheck()
    live.locator(".toast", has_text="Stealth couldn't save that tick").wait_for(timeout=15000)
    assert held(live) == []
    assert live.evaluate(TICKS)["crane"] is True  # as Stealth has it: nothing was kept


def test_a_tick_that_cant_be_kept_goes_back_to_what_stealth_has(live):  # noqa: F811
    """Unticked, ticked and unticked again in a hurry, with none saved: it ends ticked, as it
    was. And a tick that can't be put back is tried once only: later, it could undo a tick
    taken off somewhere else since."""
    live.goto(live.base + "/approve")
    with live.expect_response("**/approve/hold"):
        live.locator("input[name=broker][value=delta]").uncheck()
    assert held(live) == ["delta"]
    tried = []
    live.route(
        "**/approve/hold", lambda route: (tried.append(route.request.post_data), route.abort())
    )
    live.locator("input[name=broker][value=delta]").check()
    live.locator(".toast", has_text="Stealth couldn't save that tick").first.wait_for(timeout=15000)
    live.wait_for_timeout(4000)
    assert len(tried) == 1 and "held=no" in tried[0]
    box = live.locator("input[name=broker][value=crane]")
    box.uncheck()
    box.check()
    box.uncheck()
    live.wait_for_timeout(6000)
    assert [each for each in tried[1:] if "held=yes" in each and "crane" in each]
    assert held(live) == ["delta"]
    ticks = live.evaluate(TICKS)
    assert ticks["crane"] is True and ticks["delta"] is False


def test_answers_that_come_back_in_the_wrong_order_dont_mislead(live):  # noqa: F811
    """Unticked and ticked again, both saved, the first one's answer arriving last; then a
    change that can't be saved. The box goes back to ticked, which is what Stealth has."""
    live.goto(live.base + "/approve")
    asked, late = [], []

    def one_at_a_time(route):
        asked.append(route.request.post_data)
        if len(asked) == 1:
            late.append((route, route.fetch()))  # saved, and its answer kept back
        elif len(asked) == 2:
            route.continue_()
        else:
            route.abort()

    live.route("**/approve/hold", one_at_a_time)
    box = live.locator("input[name=broker][value=acme]")
    box.uncheck()
    until(live, lambda: late)
    assert held(live) == ["acme"] and len(late) == 1
    with live.expect_response("**/approve/hold"):
        box.check()
    assert held(live) == []
    route, answer = late[0]
    with live.expect_response("**/approve/hold"):
        route.fulfill(response=answer)
    live.wait_for_timeout(500)  # the page has dealt with it
    box.uncheck()
    live.locator(".toast", has_text="Stealth couldn't save that tick").first.wait_for(timeout=15000)
    assert held(live) == []
    live.wait_for_function(
        "() => document.querySelector('main input[name=broker][value=acme]').checked"
    )


def test_a_tick_saved_whose_answer_was_lost_is_shown_as_saved(live):  # noqa: F811
    """Stealth put the tick back, and the answer never arrived. The page says it couldn't save
    it, then reads what Stealth has: the box ends ticked, never unticked over a letter that
    would go."""
    live.goto(live.base + "/approve")
    with live.expect_response("**/approve/hold"):
        live.locator("input[name=broker][value=delta]").uncheck()
    assert held(live) == ["delta"]
    live.route("**/approve/hold", lambda route: (route.fetch(), route.abort()))
    live.locator("input[name=broker][value=delta]").check()
    live.locator(".toast", has_text="Stealth couldn't save that tick").first.wait_for(timeout=15000)
    assert held(live) == []
    live.wait_for_function(
        "() => document.querySelector('main input[name=broker][value=delta]').checked"
    )


def test_a_late_answer_after_a_failed_change_ends_as_stealth_has_it(live):  # noqa: F811
    """Ticked again and saved, with the answer held up; unticked, which can't be saved; then
    the first answer arrives. Stealth has the letter as ticked, and so does the page."""
    live.goto(live.base + "/approve")
    with live.expect_response("**/approve/hold"):
        live.locator("input[name=broker][value=acme]").uncheck()
    asked, late = [], []

    def first_kept_back(route):
        asked.append(route.request.post_data)
        if len(asked) == 1:
            late.append((route, route.fetch()))
        else:
            route.abort()

    live.route("**/approve/hold", first_kept_back)
    box = live.locator("input[name=broker][value=acme]")
    box.check()
    until(live, lambda: late)
    assert held(live) == [] and len(late) == 1
    box.uncheck()
    live.locator(".toast", has_text="Stealth couldn't save that tick").first.wait_for(timeout=15000)
    route, answer = late[0]
    route.fulfill(response=answer)
    live.wait_for_function(
        "() => document.querySelector('main input[name=broker][value=acme]').checked"
    )
    assert held(live) == []


def test_an_old_answer_after_the_page_was_read_again_changes_nothing(live):  # noqa: F811
    """Unticked and saved, with the answer held up; ticked again and saved, with the answer
    lost, so the page is read again and shows the tick. The first answer then arrives: the box
    stays ticked, as Stealth has it."""
    live.goto(live.base + "/approve")
    asked, late = [], []

    def kept_back_then_lost(route):
        asked.append(route.request.post_data)
        if len(asked) == 1:
            late.append((route, route.fetch()))
        else:
            route.fetch()
            route.abort()

    live.route("**/approve/hold", kept_back_then_lost)
    box = live.locator("input[name=broker][value=acme]")
    box.uncheck()
    until(live, lambda: late)
    assert held(live) == ["acme"]
    box.check()
    live.locator(".toast", has_text="Stealth couldn't save that tick").first.wait_for(timeout=15000)
    assert held(live) == []
    ticked = "() => document.querySelector('main input[name=broker][value=acme]').checked"
    live.wait_for_function(ticked)
    live.wait_for_timeout(1500)  # the page has been read again
    route, answer = late[0]
    route.fulfill(response=answer)
    live.wait_for_timeout(1000)
    assert live.evaluate(ticked) is True and held(live) == []


def test_a_change_that_arrives_after_a_later_one_failed_is_shown(live):  # noqa: F811
    """Ticked again, and that change is held up on its way; unticked, which can't be saved, so
    the page is read again and shows no tick. Then the first change arrives and is saved:
    Stealth has the letter as ticked, and the page says so."""
    live.goto(live.base + "/approve")
    with live.expect_response("**/approve/hold"):
        live.locator("input[name=broker][value=acme]").uncheck()
    asked, late = [], []

    def first_held_up(route):
        asked.append(route.request.post_data)
        late.append(route) if len(asked) == 1 else route.abort()

    live.route("**/approve/hold", first_held_up)
    box = live.locator("input[name=broker][value=acme]")
    box.check()
    box.uncheck()
    live.locator(".toast", has_text="Stealth couldn't save that tick").first.wait_for(timeout=15000)
    live.wait_for_timeout(1500)
    ticked = "() => document.querySelector('main input[name=broker][value=acme]').checked"
    assert live.evaluate(ticked) is False and held(live) == ["acme"]
    late[0].continue_()
    live.wait_for_function(ticked)
    assert held(live) == []


def test_a_page_come_back_to_shows_what_another_window_did(live):  # noqa: F811
    """This window's own memory of a tick doesn't outlast a change made somewhere else."""
    live.goto(live.base + "/approve")
    with live.expect_response("**/approve/hold"):
        live.locator("input[name=broker][value=acme]").uncheck()
    with live.expect_response("**/approve/hold"):
        live.locator("input[name=broker][value=bolt]").uncheck()
    with live.expect_response("**/approve/hold"):
        live.locator("input[name=broker][value=bolt]").check()
    live.click('.sidebar .nav a[href="/help"]')
    live.wait_for_function("() => document.title.startsWith('Help')")
    other = live.context.new_page()
    other.goto(live.base + "/approve")
    with other.expect_response("**/approve/hold"):
        other.locator("input[name=broker][value=acme]").check()
    with other.expect_response("**/approve/hold"):
        other.locator("input[name=broker][value=bolt]").uncheck()
    other.close()
    assert held(live) == ["bolt"]
    live.go_back()
    live.wait_for_function("() => document.querySelector('main input[name=broker][value=acme]')")
    live.wait_for_function(
        "() => document.querySelector('main input[name=broker][value=acme]').checked"
        " && !document.querySelector('main input[name=broker][value=bolt]').checked"
    )
    with live.expect_navigation():
        live.locator("button[value=approve]").click()
    live.wait_for_timeout(3000)
    assert "bolt" not in live.world.sent_to() and "acme" in live.world.sent_to()
    assert held(live) == ["bolt"]


def test_a_second_window_cant_send_what_the_first_unticked(live):  # noqa: F811
    live.goto(live.base + "/approve")
    other = live.context.new_page()
    other.goto(live.base + "/approve")
    with live.expect_response("**/approve/hold"):
        live.locator("input[name=broker][value=acme]").uncheck()
    assert other.locator(
        "input[name=broker][value=acme]"
    ).is_checked()  # as it was when this one opened
    with other.expect_navigation():
        other.locator("button[value=approve]").click()
    other.wait_for_timeout(3000)
    assert "acme" not in live.world.sent_to() and "bolt" in live.world.sent_to()
    assert held(live) == ["acme"]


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
