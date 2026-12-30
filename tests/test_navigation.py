"""Going from page to page in place: like an app, not a website, in a real browser.

A click puts the next page's content in place of the old one and leaves the window around it
alone; back and forward show a page as it was left, from memory; and anything out of the
ordinary is left to the browser. Skipped when Playwright or a browser isn't available.
"""

from __future__ import annotations

import random
import re

import pytest

pytest.importorskip("playwright.sync_api")

from tools import screenshots

from stealth.profiles.models import Person
from stealth_app import appearance
from tests.test_busy import READING, _forget_scrub_values, add_box, live, world  # noqa: F401
from tests.test_motion import browser, enter  # noqa: F401

SIDEBAR = [
    "/", "/cases", "/brokers", "/scan", "/protect", "/needs", "/reports", "/settings", "/help",
]  # fmt: skip


def new_tab(browser, server, **options):  # noqa: F811
    context = browser.new_context(viewport={"width": 1024, "height": 640}, **options)
    tab = context.new_page()
    tab.problems = []
    tab.on("pageerror", lambda error: tab.problems.append(str(error)))
    tab.on("console", lambda m: tab.problems.append(m.text) if m.type == "error" else None)
    tab.base = server.base_url
    tab.server = server
    tab.lock = server.dashboard.workspace.lock
    enter(tab, server)
    tab.lock = server.dashboard.workspace.lock  # the demo's
    return tab


@pytest.fixture
def page(browser):  # noqa: F811
    with screenshots.demo_server() as server:
        tab = new_tab(browser, server)
        yield tab
        tab.context.close()


@pytest.fixture
def held(page):
    """Requests for a page wait here until the test lets them go."""
    waiting: list = []

    def hold(path: str):
        waiting.clear()
        page.route(lambda url: url == page.base + path, lambda route: waiting.append(route))

    page.hold = hold
    return waiting


def open_page(page, path: str) -> None:
    """A document of its own, marked, so a test can tell if it is ever replaced."""
    page.goto(page.base + path)
    page.evaluate("window.stamp = 1")


def stamped(page) -> bool:
    return page.evaluate("window.stamp === 1")


def there(page, path: str) -> None:
    """Wait until the page at `path` is on screen: the address and the content together."""
    page.wait_for_function(
        "(path) => location.pathname + location.search === path"
        " && document.querySelector('main h1')"
        " && (typeof shown === 'undefined' || (shown === path && !going))",
        arg=path,
    )


def follow_link(page, path: str) -> None:
    """Click a link to any page, whether or not the page on screen has one."""
    page.evaluate(
        """(path) => {
          const link = Object.assign(document.createElement("a"), {href: path});
          document.querySelector("main").append(link);
          link.click();
          link.remove();
        }""",
        path,
    )
    there(page, path)


def heading(page) -> str:
    return page.inner_text("main h1").strip()


def active(page) -> list[str]:
    return page.evaluate(
        "[...document.querySelectorAll('.sidebar .nav a')]"
        ".filter((a) => a.getAttribute('aria-current') === 'page' && a.querySelector('.nav-pill'))"
        ".map((a) => a.getAttribute('href'))"
    )


# 1. In place ------------------------------------------------------------------------------------


def test_only_the_content_changes(page):
    open_page(page, "/")
    page.evaluate("window.bar = document.querySelector('.sidebar')")
    page.evaluate("window.links = [...document.querySelectorAll('.sidebar .nav a')]")
    for path, name in [("/cases", "Requests"), ("/settings", "Settings"), ("/", "Dashboard")]:
        page.click(f'.sidebar .nav a[href="{path}"]')
        there(page, path)
        assert heading(page) == name
        assert page.title() == ("Stealth" if path == "/" else f"{name} · Stealth")
        assert active(page) == [path]
        assert page.locator(".nav-pill").count() == 1
    assert stamped(page)
    assert page.evaluate("window.bar === document.querySelector('.sidebar')")
    assert page.evaluate(
        "links.every((a, i) => a === document.querySelectorAll('.sidebar .nav a')[i])"
    )
    # A company, from the list: the content, the way back and the sidebar all follow.
    page.click('.sidebar .nav a[href="/cases"]')
    there(page, "/cases")
    page.click('main a[href="/cases/refusing-corp"]')
    there(page, "/cases/refusing-corp")
    assert page.inner_text("a.back").strip() == "Requests" and active(page) == ["/cases"]
    assert page.get_attribute(".theme-switch [name=back]", "value") == "/cases/refusing-corp"
    page.click("a.back")
    there(page, "/cases")
    assert stamped(page) and page.problems == []


def test_the_new_page_is_solid_and_at_its_top_in_its_first_frame(page):
    open_page(page, "/settings")
    page.evaluate("scrollTo(0, 500)")
    page.evaluate(
        """() => new MutationObserver((_, watcher) => {
          const h1 = document.querySelector("main h1");
          if (h1.textContent.trim() !== "Requests") return;
          watcher.disconnect();
          requestAnimationFrame(() => {
            let solid = 1;
            for (let e = h1; e; e = e.parentElement) solid *= Number(getComputedStyle(e).opacity);
            window.first = {
              solid, top: scrollY,
              moving: document.getAnimations().filter((a) => a.effect.target.closest("main")
                && !(a instanceof CSSTransition)).length,
              blank: [...document.querySelectorAll("main svg.icon")]
                .filter((e) => e.getClientRects().length && !e.getBBox().width).length,
            };
          });
        }).observe(document.body, {childList: true, subtree: true})"""
    )
    page.click('.sidebar .nav a[href="/cases"]')
    page.wait_for_function("() => window.first")
    assert page.evaluate("window.first") == {"solid": 1, "top": 0, "moving": 0, "blank": 0}


def test_no_click_is_lost_while_a_page_changes(page):
    open_page(page, "/")
    for turn in range(20):
        first, second = random.Random(turn).sample(SIDEBAR[1:], 2)
        spots = [
            page.locator(f'.sidebar .nav a[href="{path}"]').bounding_box()
            for path in (first, second)
        ]
        for spot, pause in zip(spots, (30, 0), strict=True):
            page.mouse.click(spot["x"] + 40, spot["y"] + 20)
            page.wait_for_timeout(pause)
        there(page, second)
        assert active(page) == [second], turn
    assert stamped(page)
    assert page.problems == []


def test_the_sliding_highlight_never_covers_a_link(page):
    open_page(page, "/")
    covered = page.evaluate(
        """() => {
          const links = [...document.querySelectorAll(".sidebar .nav a")];
          links.at(-1).dispatchEvent(new PointerEvent("pointerdown", {bubbles: true, button: 0}));
          const slide = links.at(-1).querySelector(".nav-pill").getAnimations()[0];
          slide.pause();
          const wrong = [];
          for (let at = 0; at <= 120; at += 5) {
            slide.currentTime = at;
            for (const link of links) {
              const box = link.getBoundingClientRect();
              const hit = document.elementFromPoint(box.x + 100, box.y + box.height / 2);
              if (hit?.closest("a") !== link) wrong.push(`${link.textContent.trim()} at ${at} ms`);
            }
          }
          return wrong;
        }"""
    )
    assert covered == []


def test_a_click_just_after_a_page_has_changed_counts(page):
    open_page(page, "/")
    for path in SIDEBAR[1:]:
        spot = page.locator(f'.sidebar .nav a[href="{path}"]').bounding_box()
        page.mouse.click(spot["x"] + 40, spot["y"] + 20)
        there(page, path)  # and straight on to the next
    assert stamped(page)


# 2. At once -------------------------------------------------------------------------------------


def test_the_sidebar_answers_before_the_page_does(page, held):
    open_page(page, "/")
    page.hold("/cases")
    spot = page.locator('.sidebar .nav a[href="/cases"]').bounding_box()
    page.mouse.move(spot["x"] + 40, spot["y"] + 20)
    page.mouse.down()
    assert active(page) == ["/cases"]  # before the button is even let go
    page.mouse.up()
    page.wait_for_timeout(50)
    assert active(page) == ["/cases"] and heading(page) == "Dashboard"
    page.wait_for_function("() => document.querySelector('main.leaving')")
    assert page.get_attribute("main", "aria-busy") == "true"
    assert page.locator(".spinner").count() == 0
    held[0].continue_()
    there(page, "/cases")
    assert page.get_attribute("main", "aria-busy") is None and stamped(page)


def test_a_quick_page_never_dims_the_old_one(page):
    open_page(page, "/")
    page.evaluate(
        """() => { window.dimmed = 0; new MutationObserver((all) => {
          dimmed += all.filter((m) => m.target.matches?.("main.leaving")).length;
        }).observe(document.body, {attributes: true, subtree: true}) }"""
    )
    # The answer is made up, so that how busy this computer is doesn't matter.
    body = page.request.get(page.base + "/help").text()
    page.evaluate(
        """(body) => { window.fetch = async (url) => {
          const answer = new Response(body, {headers: {"content-type": "text/html"}});
          Object.defineProperty(answer, "url", {value: String(url)});
          return answer; } }""",
        body,
    )
    page.click('.sidebar .nav a[href="/help"]')
    there(page, "/help")
    page.wait_for_timeout(300)
    assert page.evaluate("dimmed") == 0


def test_the_sidebar_goes_back_to_the_truth(page, held):
    open_page(page, "/")
    spot = page.locator('.sidebar .nav a[href="/cases"]').bounding_box()
    page.mouse.move(spot["x"] + 40, spot["y"] + 20)
    page.mouse.down()
    assert active(page) == ["/cases"]
    page.mouse.move(600, 400)  # thought better of it
    page.mouse.up()
    page.wait_for_function(
        "() => document.querySelector('.nav a[aria-current]').getAttribute('href') === '/'"
    )
    # On the way somewhere, and then a click on the page that is still showing: it stays.
    page.hold("/reports")
    page.click('.sidebar .nav a[href="/reports"]')
    page.wait_for_function("() => document.querySelector('main.leaving')")
    page.click('.sidebar .nav a[href="/"]')
    assert active(page) == ["/"] and page.locator("main.leaving").count() == 0
    assert page.url == page.base + "/" and stamped(page)
    held[0].abort()


def test_the_link_to_the_page_on_show_goes_to_its_top(page):
    open_page(page, "/settings")
    page.evaluate("document.querySelector('main').mine = 1; scrollTo(0, 400)")
    page.click('.sidebar .nav a[href="/settings"]')
    page.wait_for_function("() => scrollY === 0")
    page.wait_for_timeout(300)
    assert page.evaluate("document.querySelector('main').mine") == 1 and stamped(page)


def test_the_link_to_the_page_on_show_asks_for_it_again(page):
    """What it shows may be from hours ago: a press on its own link brings it up to date."""
    open_page(page, "/cases")
    page.click('.sidebar .nav a[href="/settings"]')
    there(page, "/settings")
    steps = page.evaluate("history.length")
    page.evaluate("document.querySelector('main h1').textContent = 'From this morning'")
    asked = []
    page.on("request", lambda r: asked.append(r.url) if r.url.endswith("/settings") else None)
    page.click('.sidebar .nav a[href="/settings"]')
    page.wait_for_function(
        "() => document.querySelector('main h1').textContent.trim() === 'Settings'"
    )
    assert len(asked) == 1 and page.evaluate("history.length") == steps and stamped(page)
    page.evaluate("history.back()")
    there(page, "/cases")
    assert page.problems == []


# 3. Back and forward ----------------------------------------------------------------------------


def test_back_and_forward_are_there_at_once_and_then_up_to_date(page):
    open_page(page, "/cases")
    page.evaluate("document.querySelector('details.help').open = true")
    page.evaluate("scrollTo(0, 300)")
    top = page.evaluate("scrollY")
    assert top > 100
    page.evaluate("document.querySelector('main h1').textContent = 'As it was left'")
    page.click('.sidebar .nav a[href="/help"]')
    there(page, "/help")
    page.evaluate("scrollTo(0, 150)")

    def pages(url: str) -> bool:
        return not re.search(r"/(static|status|updates)\b", url)

    page.route(pages, lambda route: route.abort())  # no answers from now on
    page.evaluate("history.back()")
    page.wait_for_function("() => document.title.startsWith('Requests')")
    assert heading(page) == "As it was left" and active(page) == ["/cases"]
    assert page.evaluate("scrollY") == top
    assert page.evaluate("document.querySelector('details.help').open") is True
    page.evaluate("history.forward()")
    page.wait_for_function("() => document.title.startsWith('Help')")
    assert page.evaluate("scrollY") == 150 and active(page) == ["/help"]
    page.evaluate("history.back()")
    page.wait_for_function("() => document.title.startsWith('Requests')")
    page.wait_for_timeout(300)
    assert heading(page) == "As it was left"
    page.unroute(pages)  # the answers are back: the page puts itself right, in place
    page.wait_for_function(
        "() => document.querySelector('main h1').textContent.trim() === 'Requests'"
    )
    assert page.evaluate("scrollY") == top and stamped(page)
    assert page.evaluate("document.querySelector('details.help').open") is True


def test_a_box_that_was_scrolled_is_where_it_was(page):
    open_page(page, "/help")
    page.evaluate(
        """() => {
          const box = document.createElement("div");
          box.id = "box"; box.className = "capture";
          box.append(...Array.from({length: 200}, () => document.createElement("br")));
          document.querySelector("main").append(box);
        }"""
    )
    page.evaluate("() => { box.style.height = '100px'; box.style.overflow = 'auto'; }")
    page.evaluate("() => { box.scrollTop = 250; }")
    page.wait_for_timeout(100)
    page.route(lambda url: url == page.base + "/help", lambda route: route.abort())
    follow_link(page, "/people")
    page.evaluate("history.back()")
    page.wait_for_function("() => document.title.startsWith('Help')")
    assert page.evaluate("box.scrollTop") == 250


def test_going_back_further_than_is_kept_asks_for_the_page(page):
    open_page(page, "/cases")
    for turn in range(22):
        follow_link(page, ["/help", "/people"][turn % 2])
    assert page.evaluate("kept.size") == 20
    page.evaluate("history.go(-22)")
    there(page, "/cases")
    assert heading(page) == "Requests" and active(page) == ["/cases"] and stamped(page)


def test_places_on_a_page_still_work(page):
    open_page(page, "/needs")
    follow_link(page, "/details")
    page.evaluate("scrollTo(0, 200)")
    page.click('main a[href="/settings#mail-h"], a.back')
    page.wait_for_function("() => location.pathname === '/settings'")
    page.evaluate("document.querySelector('.skip').click()")  # native, as ever
    page.wait_for_function("() => location.hash === '#main'")
    assert page.evaluate("document.activeElement.id") == "main"
    page.evaluate("history.back()")
    page.wait_for_function("() => location.hash === ''")
    assert heading(page) == "Settings"
    page.evaluate("history.back()")
    there(page, "/details")
    page.evaluate(
        """() => { const a = document.createElement("a"); a.href = "/settings#updates-h";
          document.querySelector("main").append(a); a.click(); }"""
    )
    page.wait_for_function("() => location.hash === '#updates-h'")
    top = page.evaluate("document.getElementById('updates-h').getBoundingClientRect().top")
    assert 0 <= top < 640 and page.evaluate("document.activeElement.id") == "updates-h"
    assert stamped(page) and page.problems == []


def test_nothing_about_the_pages_is_written_down(page):
    open_page(page, "/")
    for path in ["/cases/refusing-corp", "/needs", "/details", "/settings"]:
        follow_link(page, path)
        state = page.evaluate("history.state")
        assert set(state) == {"page"} and re.fullmatch(r"[a-z0-9]{1,10}", state["page"])
    page.evaluate("history.back()")
    there(page, "/details")
    page.wait_for_timeout(500)
    left = page.evaluate(
        """async () => ({
          local: Object.keys(localStorage),
          session: Object.entries(sessionStorage),
          databases: (await indexedDB.databases()).length,
          caches: (await caches.keys()).length,
          workers: (await navigator.serviceWorker.getRegistrations()).length,
        })"""
    )
    # Two small notes from before: that this session has opened, and the last figures shown.
    kept = [
        (key, value)
        for key, value in left.pop("session")
        if not (key == "stealth-open" or (key.startswith("stealth-n:") and value.isdigit()))
    ]
    assert kept == []
    assert left == {"local": [], "databases": 0, "caches": 0, "workers": 0}
    # Nor may the browser keep them: a page is the same page however it's asked for.
    usual = page.request.get(page.base + "/cases")
    asked = page.request.get(page.base + "/cases", headers={"X-Stealth-Nav": "1"})
    assert asked.headers["cache-control"] == usual.headers["cache-control"] == "no-store"
    policy = "content-security-policy"
    assert asked.headers[policy] == usual.headers[policy] and asked.text() == usual.text()


def test_a_password_typed_and_left_is_forgotten(page):
    open_page(page, "/protect")
    page.evaluate(
        """() => { const i = document.createElement("input"); i.type = "password"; i.id = "pw";
          i.value = "hunter2"; document.querySelector("main").append(i); }"""
    )
    follow_link(page, "/help")
    assert page.evaluate(
        "[...kept.values()].flatMap((p) => [...p.main.querySelectorAll('#pw')])"
        ".map((box) => box.value)"
    ) == [""]


def test_sending_a_form_forgets_every_page(page):
    open_page(page, "/cases")
    page.click('.sidebar .nav a[href="/settings"]')
    there(page, "/settings")
    assert page.evaluate("kept.size") == 1
    form = 'form[action="/settings/complaints"]'
    was = page.is_checked(f"{form} input[type=checkbox]")
    page.evaluate("document.querySelector('main').mine = 1")
    page.locator(f"{form} input[type=checkbox]").set_checked(not was)
    page.click(f"{form} button[type=submit]")
    page.wait_for_url("**/settings?saved=complaints**")
    assert not stamped(page) and page.evaluate("kept.size") == 0
    asked = []
    page.on("request", lambda r: asked.append(r.url) if r.is_navigation_request() else None)
    page.go_back()
    there(page, "/settings")
    assert asked  # the page itself, not a memory of it
    assert page.evaluate("document.querySelector('main').mine") is None
    assert page.is_checked(f"{form} input[type=checkbox]") is not was
    # A download leaves the window where it is, but it may have changed something too.
    follow_link(page, "/help")
    assert page.evaluate("kept.size") == 1
    page.evaluate(
        """() => {
          const frame = Object.assign(document.createElement("iframe"), {name: "sink"});
          const form = Object.assign(document.createElement("form"),
            {method: "post", action: "/made-up-download", target: "sink"});
          form.dataset.download = "";
          form.append(document.createElement("button"));
          document.querySelector("main").append(frame, form);
          form.requestSubmit();
        }"""
    )
    page.wait_for_function("() => kept.size === 0")


def test_a_slip_still_leads_back_to_the_form(page):
    open_page(page, "/cases")
    follow_link(page, "/details")
    form = add_box(page)
    form.locator("[name=value]").fill("abc")
    with page.expect_navigation():
        form.locator("button[type=submit]").click()
    assert "doesn't look like a phone number" in page.inner_text("main")
    # An answer to a form can't be asked for again, so it is never a page to go back to in place.
    assert page.evaluate("'fullLoad' in document.body.dataset")
    page.click("[data-back]")
    page.wait_for_url("**/details")
    assert add_box(page).locator("[name=value]").input_value() == "abc"
    page.evaluate("window.stamp = 1")
    page.evaluate("history.back()")  # and on, to a page this document never held
    there(page, "/cases")
    assert heading(page) == "Requests"


REPLY = 'form[action="/cases/chatty-data/outcome"]'
PRESS = """(selector) => {
  const form = document.querySelector(selector);
  const choice = form.querySelector("[value=removed]");
  if (choice) choice.checked = true;
  form.querySelector("button[type=submit]").click();
}"""


@pytest.fixture
def posts(page):
    sent: list = []
    page.on("request", lambda r: sent.append(r.url) if r.method == "POST" else None)
    return sent


def test_a_page_gone_back_to_cant_be_answered_until_it_is_checked(page, held, posts):
    open_page(page, "/cases/chatty-data")
    follow_link(page, "/help")
    page.hold("/cases/chatty-data")
    page.evaluate("history.back()")
    page.wait_for_function("() => location.pathname === '/cases/chatty-data'")
    page.evaluate(PRESS, REPLY)
    page.locator(".toast", has_text="checking that this page is up to date").wait_for()
    page.wait_for_timeout(500)
    assert posts == [] and stamped(page)
    page.route(page.base + "/cases/chatty-data", lambda route: route.continue_())
    held[0].continue_()
    page.wait_for_function("() => !unchecked")
    page.evaluate(PRESS, REPLY)
    page.wait_for_function("() => window.stamp !== 1")
    assert posts == [page.base + "/cases/chatty-data/outcome"]
    assert page.problems == []


def test_a_check_given_up_for_another_page_is_made_after_all(page, held):
    """Another form on the page stops the check. If what it leads to never comes, the page
    still on screen can be answered in the end."""
    open_page(page, "/cases/chatty-data")
    follow_link(page, "/help")
    page.hold("/cases/chatty-data")
    page.evaluate("history.back()")
    page.wait_for_function("() => unchecked && refreshing")
    page.evaluate("changing()")
    page.route(page.base + "/cases/chatty-data", lambda route: route.continue_())
    page.wait_for_timeout(300)
    assert page.evaluate("unchecked === true && !refreshing")
    page.evaluate(PRESS, REPLY)
    page.wait_for_function("() => !unchecked")
    assert stamped(page) and page.problems == []


def test_if_it_cant_be_checked_the_page_says_so(page, posts):
    open_page(page, "/cases/chatty-data")
    follow_link(page, "/help")
    page.route(page.base + "/cases/chatty-data", lambda route: route.abort())
    page.evaluate("history.back()")
    page.locator(".toast", has_text="can't check that this page is up to date").wait_for()
    page.evaluate(PRESS, REPLY)
    page.wait_for_timeout(500)
    assert posts == [] and page.locator(".toast").count() == 2
    page.unroute_all()
    page.wait_for_function("() => !unchecked")
    page.evaluate(PRESS, REPLY)
    page.wait_for_function("() => window.stamp !== 1")
    assert len(posts) == 1


def test_what_was_chosen_about_one_reply_isnt_kept_for_another(page):
    open_page(page, "/cases/chatty-data")
    page.locator(f"{REPLY} [value=refused]").check()
    about = page.locator(f"{REPLY} [name=about]").input_value()
    follow_link(page, "/help")
    with page.server.dashboard.demo.store.open() as profile:  # it has been asked again since
        profile.conn.execute("UPDATE cases SET round = round + 1 WHERE broker_id = 'chatty-data'")
    page.evaluate("history.back()")
    there(page, "/cases/chatty-data")
    page.wait_for_function("() => !unchecked")
    assert page.locator(f"{REPLY} [name=about]").input_value() != about
    assert not page.locator(f"{REPLY} [value=refused]").is_checked()


@pytest.mark.parametrize(
    ("path", "form", "final"),
    [
        ("/cases/chatty-data", 'form[action="/cases/chatty-data/respond"]', True),
        ("/settings", 'form[action="/settings/complaints"]', False),
    ],
)
def test_what_cant_be_undone_stays_shut_while_it_may_be_going_through(
    page, posts, path, form, final
):
    open_page(page, path)
    page.evaluate(  # twenty seconds pass in half a second
        "() => { const wait = setTimeout;"
        " window.setTimeout = (done, ms) => wait(done, ms === 20000 ? 500 : ms); }"
    )
    # An answer that never turns into a page, so what is on screen stays.
    page.route(page.base + form.split('"')[1], lambda route: route.fulfill(status=204))
    page.evaluate(PRESS, form)
    page.wait_for_timeout(1000)
    assert len(posts) == 1
    shut = page.evaluate("(form) => 'sent' in document.querySelector(form).dataset", form)
    assert shut is final
    if final:
        # Asked of the page itself: a locator would first wait for the answer above to turn
        # into a page, which it never does.
        page.wait_for_function(
            "() => [...document.querySelectorAll('.toast')].some((toast) =>"
            " toast.checkVisibility()"
            " && toast.textContent.includes('no need to press the button again'))"
        )
        page.evaluate(PRESS, form)
        page.wait_for_timeout(1500)
        assert len(posts) == 1


# 4. Left to the browser -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        {"status": 303, "headers": {"location": "/auth?t=old"}},
        {"status": 500, "content_type": "text/html", "body": "<main><h1>Oh no</h1></main>"},
        {"status": 200, "content_type": "text/plain", "body": "Just words"},
        {"status": 200, "content_type": "text/html", "body": "<h1>No content element</h1>"},
        {
            "status": 200,
            "content_type": "text/html",
            "body": "<body data-full-load><main><h1>Whole</h1></main>",
        },
    ],
    ids=["auth", "error", "not-html", "no-main", "says-so"],
)
def test_anything_else_is_a_full_load(page, answer):
    open_page(page, "/")
    asked = []

    def reply(route):
        asked.append(route.request.is_navigation_request())
        # (Playwright can't answer a page itself with a redirect, so it goes on to the server.)
        if route.request.is_navigation_request() and answer["status"] == 303:
            route.continue_(url=page.base + "/auth?t=old")
        else:
            route.fulfill(**answer)

    page.route(lambda url: url == page.base + "/reports", reply)
    page.click('.sidebar .nav a[href="/reports"]')
    page.wait_for_function("() => window.stamp !== 1")
    assert asked == [False, True]


def test_no_answer_and_a_very_slow_one_are_full_loads(page, held):
    open_page(page, "/")
    page.hold("/reports")
    page.click('.sidebar .nav a[href="/reports"]')
    page.wait_for_timeout(100)
    held[0].abort()
    for _ in range(100):
        if len(held) > 1:
            break
        page.wait_for_timeout(50)
    assert held[1].request.is_navigation_request()
    held[1].continue_()
    page.wait_for_function("() => window.stamp !== 1 && document.querySelector('main h1')")

    page.evaluate("window.stamp = 1")
    page.hold("/scan")
    page.click('.sidebar .nav a[href="/scan"]')
    for _ in range(140):  # the first is given up on after four seconds
        if len(held) > 1:
            break
        page.wait_for_timeout(50)
    assert held[1].request.is_navigation_request()
    held[1].continue_()
    page.wait_for_function("() => window.stamp !== 1 && document.querySelector('main h1')")
    assert heading(page) == "Exposure"


def test_setup_and_downloads_are_never_swapped_in(page):
    open_page(page, "/reports")
    asked = []
    page.on("request", lambda r: asked.append(r) if "/evidence.zip" in r.url else None)
    with page.expect_download():
        page.locator("a[href$='evidence.zip']").first.click()
    assert stamped(page) and all("x-stealth-nav" not in r.headers for r in asked)
    follow_link(page, "/help")
    assert stamped(page)
    page.goto(page.base + "/setup/restore")
    assert "full-load" in page.evaluate("document.body.outerHTML.slice(0, 60)")
    page.evaluate("window.stamp = 1")
    page.click('.sidebar .nav a[href="/help"]')
    page.wait_for_function("() => window.stamp !== 1 && document.title.startsWith('Help')")
    page.wait_for_load_state()
    assert page.evaluate("kept.size") == 0


def test_a_link_opened_with_a_key_held_is_the_browsers(page):
    open_page(page, "/")
    with page.context.expect_page() as other:
        # Ctrl on Windows and Linux, Cmd on a Mac: the key that opens a link somewhere else.
        page.click('.sidebar .nav a[href="/help"]', modifiers=["ControlOrMeta"])
    other.value.close()
    assert page.url == page.base + "/" and active(page) == ["/"]


# 5. What a page had running, stops; what the window has running, is one -------------------------


def test_searching_changes_the_page_in_place(page):
    open_page(page, "/cases")
    page.fill("#f-q", "refusing")
    page.press("#f-q", "Enter")
    page.wait_for_function("() => location.search.includes('q=refusing')")
    page.wait_for_function("() => document.querySelectorAll('main tbody tr').length === 1")
    assert stamped(page) and page.input_value("#f-q") == "refusing"
    page.select_option("#f-sort", "company")
    page.click("main button:has-text('Apply')")
    page.wait_for_function("() => location.search.includes('sort=company')")
    page.click("main >> text=Clear")
    page.wait_for_function("() => !location.search.includes('refusing')")
    assert stamped(page)


def test_a_search_keeps_the_keyboard_in_its_box_and_back_shows_what_the_list_shows(page):
    open_page(page, "/cases")
    page.fill("#f-q", "refusing")
    page.press("#f-q", "Enter")
    page.wait_for_function("() => location.search.includes('q=refusing')")
    page.wait_for_function("() => document.querySelectorAll('main tbody tr').length === 1")
    # Still in the box, at the end of the word, to carry on typing.
    assert page.evaluate("document.activeElement.id") == "f-q"
    assert page.evaluate("document.activeElement.selectionStart") == len("refusing")
    page.evaluate("history.back()")
    page.wait_for_function("() => !location.search")
    page.wait_for_function("() => document.querySelectorAll('main tbody tr').length > 1")
    assert page.input_value("#f-q") == ""  # not the word typed on the way out
    assert stamped(page) and page.problems == []


def test_what_was_open_isnt_opened_again_and_what_was_said_stays_behind(page):
    opening = (
        "document.querySelector('details.help').getAnimations({subtree: true})"
        ".filter((a) => a.animationName === 'reveal').length"
    )
    open_page(page, "/cases")
    page.evaluate("document.querySelector('details.help').open = true")
    page.evaluate("toast('Saved')")
    assert page.locator(".toast").count() == 1
    page.click('.sidebar .nav a[href="/help"]')
    there(page, "/help")
    assert page.locator(".toast").count() == 0  # it was about the page that was left
    page.evaluate("history.back()")
    page.wait_for_function("() => document.title.startsWith('Requests')")
    assert page.evaluate("document.querySelector('details.help').open") is True
    assert page.evaluate(opening) == 0  # open, as it was left: nothing replays
    page.wait_for_timeout(400)  # nor when the page has been brought up to date
    assert page.evaluate(opening) == 0
    # Shut and opened again by the reader, it opens as it always does.
    page.evaluate("document.querySelector('details.help').open = false")
    page.wait_for_function("() => !('shown' in document.querySelector('details.help').dataset)")
    page.evaluate("document.querySelector('details.help').open = true")
    assert page.evaluate(opening) > 0
    assert stamped(page) and page.problems == []


def test_settings_gone_back_to_shows_what_is_saved_not_a_change_never_saved(page):
    open_page(page, "/settings")
    saved = page.is_checked("#f-autopilot")
    page.click("#f-autopilot")  # and no Save
    assert page.is_checked("#f-autopilot") is not saved
    page.click('.sidebar .nav a[href="/help"]')
    there(page, "/help")
    page.evaluate("history.back()")
    page.wait_for_function("() => document.title.startsWith('Settings')")
    assert page.is_checked("#f-autopilot") is saved
    page.wait_for_timeout(400)  # nor once the page has been brought up to date
    assert page.is_checked("#f-autopilot") is saved and stamped(page)


def test_a_setting_saved_twice_isnt_shown_as_it_was_in_between(page):
    """The browser puts a form back as it was left. Left at "on" and since saved as "off", the
    switch said "on": for Autopilot, the opposite of what Stealth was doing."""
    box, save = "#f-auto_complaints", 'form[action="/settings/complaints"] button[type=submit]'
    page.goto(page.base + "/settings")
    saved = page.is_checked(box)
    for _ in range(2):  # changed and saved, then changed back and saved
        page.click(box)
        with page.expect_navigation():
            page.click(save)
    assert page.is_checked(box) is saved
    for _ in range(2):
        with page.expect_navigation():
            page.evaluate("history.back()")
        page.wait_for_function("() => document.readyState === 'complete'")
        page.wait_for_timeout(200)
        assert page.is_checked(box) is saved


def test_news_that_is_nowhere_else_outlasts_a_change_of_page(page):
    open_page(page, "/cases")
    page.evaluate("toast('Saved')")
    page.evaluate("toast('You left that page before it was done.', 'waiting')")
    page.click('.sidebar .nav a[href="/help"]')
    there(page, "/help")
    assert page.locator(".toast").count() == 1
    assert "before it was done" in page.inner_text(".toast")


def test_a_section_open_as_its_page_arrives_doesnt_open_before_your_eyes(page):
    opening = (
        "[...document.querySelectorAll('main details[open]')].flatMap((d) => "
        "d.getAnimations({subtree: true})).filter((a) => a.animationName === 'reveal').length"
    )
    page.goto(page.base + "/protect")  # its first unfinished step arrives open
    assert page.locator("main details[open]").count() > 0 and page.evaluate(opening) == 0
    page.click('.sidebar .nav a[href="/help"]')
    there(page, "/help")
    page.click('.sidebar .nav a[href="/protect"]')
    there(page, "/protect")
    assert page.locator("main details[open]").count() > 0 and page.evaluate(opening) == 0
    shut = page.locator("main details:not([open]) > summary").first
    shut.click()  # opened by a press, it opens as ever
    assert page.evaluate(opening) > 0


LIVE = """<!doctype html><html lang="en-GB"><head><title>Step {n}</title>{meta}</head>
<body class="{body}"><nav class="sidebar"><ul class="nav"></ul></nav>
<main id="main" data-whose="{whose}"><h1>Working</h1><p id="n">{n}</p></main></body></html>"""


def test_a_live_page_is_followed_while_it_shows_and_only_once(page):
    step = {"n": 0}
    asked = {"live": 0, "status": 0}

    def answer(route):
        step["n"] += 1
        asked["live"] += 1
        meta = '<meta name="stealth-live" content="1">'
        body = LIVE.format(n=step["n"], meta=meta, body="refreshing", whose=whose)
        route.fulfill(status=200, content_type="text/html", body=body)

    page.route("**/jobs/made-up", answer)
    open_page(page, "/")
    # As every page of the app says whose it is: one that doesn't is loaded whole, not followed.
    whose = page.evaluate("document.querySelector('main').dataset.whose")
    assert whose
    for turn in range(10):
        follow_link(page, "/jobs/made-up" if turn % 2 else "/help")
    page.wait_for_function("() => document.title.startsWith('Step')")
    shown = int(page.inner_text("#n"))
    page.wait_for_function(f"() => Number(document.getElementById('n').textContent) > {shown}")
    assert stamped(page) and page.evaluate("document.body.className") == "refreshing"
    page.on("request", lambda r: asked.update(status=asked["status"] + 1)
            if r.url.endswith("/status") else None)  # fmt: skip
    note = "document.querySelector('[data-at-work]').textContent"
    with page.lock.take(READING):  # busy, so that the note is asked for every 2 seconds
        page.evaluate("askStatus()")
        page.wait_for_function(f"() => {note}.trim() !== ''")
        follow_link(page, "/help")
        follow_link(page, "/jobs/made-up")
        asked.update(live=0, status=0)
        page.wait_for_timeout(6500)
    assert 3 <= asked["live"] <= 7, asked  # about once a second, not several times
    assert 1 <= asked["status"] <= 4, asked  # about every two
    follow_link(page, "/help")
    asked["live"] = 0
    page.wait_for_timeout(2500)
    assert asked["live"] == 0  # left: nobody is following it
    assert page.title().startswith("Help") and page.evaluate("document.body.className") == ""
    page.evaluate("history.back()")
    page.wait_for_function("() => document.title.startsWith('Step')")
    page.wait_for_function("() => document.querySelector('meta[name=stealth-live]')")
    asked["live"] = 0
    page.wait_for_timeout(3000)
    assert 1 <= asked["live"] <= 4
    assert page.problems == []


def test_forms_wait_their_turn_on_a_page_put_in_place(page):
    open_page(page, "/")
    page.click('.sidebar .nav a[href="/settings"]')
    there(page, "/settings")
    follow_link(page, "/details")
    note = "() => document.querySelector('[data-at-work]').textContent.trim()"
    hold = page.lock.take(READING)
    page.wait_for_function(f"{note} === 'Checking for replies'")
    form = add_box(page)
    form.locator("[name=value]").fill("020 7946 0123")
    form.locator("button[type=submit]").click()
    page.locator(".waiting-turn").wait_for()
    # Leaving the page calls it off, as it always has.
    follow_link(page, "/help")
    page.evaluate("history.back()")
    there(page, "/details")
    assert page.locator(".waiting-turn").count() == 0
    form = add_box(page)
    assert form.locator("[name=value]").input_value() == "020 7946 0123"  # still as it was typed
    form.locator("button[type=submit]").click()
    page.locator(".waiting-turn").wait_for()
    assert "Stealth is checking for replies" in page.inner_text(".waiting-turn")
    page.wait_for_timeout(1200)
    assert stamped(page) and page.url == page.base + "/details"
    hold.release()
    page.wait_for_url("**/details?note=added")
    assert "020 7946 0123" in page.inner_text("main")
    page.wait_for_function(f"{note} === ''")
    assert page.problems == []


@pytest.mark.parametrize("sheet", [False, True])
def test_leaving_a_waiting_form_calls_it_off_and_says_so(page, sheet):
    posts = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    open_page(page, "/details")
    with page.lock.take(READING):
        if sheet:  # one that can't be undone, asked about first
            page.locator("[data-open^=remove-]").first.click()
            page.locator("dialog[open] button.destructive").click()
        else:
            form = add_box(page)
            form.locator("[name=value]").fill("020 7946 0123")
            form.locator("button[type=submit]").click()
        page.locator(".waiting-turn").wait_for()
        follow_link(page, "/help")
        page.locator(".toast", has_text="You left that page before it was done").wait_for()
        assert page.locator(".toast").count() == 1 and page.locator(".waiting-turn").count() == 0
    page.wait_for_timeout(4500)  # longer than anything holds a form for
    assert posts == [] and page.evaluate("turnWait === null")
    assert stamped(page) and page.url == page.base + "/help" and page.problems == []


def test_what_was_typed_is_put_back_on_a_page_put_in_place(page):
    open_page(page, "/details")
    form = add_box(page)
    form.locator("[name=value]").fill("020 7946 0123")
    # As when another form on the page goes, and its answer is a different page.
    page.evaluate("() => { keepTyped(null); changing(); }")
    follow_link(page, "/help")
    follow_link(page, "/details")
    box = add_box(page).locator("[name=value]")
    assert box.input_value() == "020 7946 0123" and stamped(page)
    assert page.evaluate("sessionStorage.getItem('stealth-typed')") is None
    assert page.problems == []


def test_what_was_typed_is_kept_for_each_page(page):
    """Something is saved on one page, and then on another, with a change left on each."""
    keep = "() => { keepTyped(null); changing(); }"
    open_page(page, "/details")
    add_box(page).locator("[name=value]").fill("020 7946 0123")
    page.evaluate(keep)
    follow_link(page, "/protect")
    page.evaluate("document.querySelectorAll('details').forEach((d) => (d.open = true))")
    other = page.locator("[name=provider]:not(:checked)")
    which = other.get_attribute("value")
    other.check()
    page.evaluate(keep)
    follow_link(page, "/help")
    follow_link(page, "/details")
    assert add_box(page).locator("[name=value]").input_value() == "020 7946 0123"
    follow_link(page, "/protect")
    assert page.locator("[name=provider]:checked").get_attribute("value") == which
    assert page.evaluate("sessionStorage.getItem('stealth-typed')") is None
    assert page.problems == []


def test_the_offer_of_an_update_is_asked_about_once_at_a_time(page):
    page.server.dashboard.updates_pending = lambda: True  # what makes a page ask
    asked, answer, later = [], {"status": 202}, []

    def offer(route):
        asked.append(1)
        route.fulfill(content_type="text/html", **answer)

    page.route("**/updates/offer", offer)
    page.route("**/updates/later", lambda route: (later.append(1), route.fulfill(status=204)))
    open_page(page, "/")
    for path in ["/help", "/people", "/cases", "/help", "/people"]:
        follow_link(page, path)
    assert len(asked) <= 2  # not once for every page
    answer.update(
        status=200,
        body='<dialog class="sheet"><form method="post"><input type="hidden" name="csrf" value="x">'
        '<button formmethod="dialog">Not now</button></form></dialog>',
    )
    sheet = page.locator("dialog[open]")
    sheet.wait_for()
    page.evaluate("history.back()")  # it goes with its page, and that isn't an answer
    there(page, "/help")
    page.wait_for_function("() => document.title.startsWith('Help')")
    sheet.wait_for()  # so the next page asks
    assert sheet.count() == 1 and later == []
    page.server.dashboard.updates_pending = lambda: False
    page.click("dialog[open] button")
    page.wait_for_function("() => !document.querySelector('dialog[open]')")
    follow_link(page, "/people")
    page.wait_for_timeout(300)
    assert later == [1] and page.locator("body > dialog").count() == 0
    assert stamped(page) and page.problems == []


def test_a_form_sent_beats_a_page_asked_for_just_before(page, held):
    open_page(page, "/settings")
    page.hold("/reports")
    page.click('.sidebar .nav a[href="/reports"]')
    page.click('form[action="/settings/complaints"] button[type=submit]')
    page.wait_for_url("**/settings?saved=complaints**")
    assert heading(page) == "Settings"


def test_the_theme_chosen_stays_on_every_page(page):
    open_page(page, "/settings")
    follow_link(page, "/cases")
    page.click(".theme-switch button[value=light]")
    page.wait_for_function("() => !document.documentElement.classList.contains('theme-changing')")
    page.evaluate("history.back()")
    there(page, "/settings")
    assert page.is_checked("#theme-light")
    page.locator("label[for=theme-dark]").click()
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    page.wait_for_function("() => sessionStorage.getItem('stealth-theme') === null")
    page.wait_for_function("() => !document.documentElement.classList.contains('theme-changing')")
    follow_link(page, "/help")
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    assert page.get_attribute(".theme-switch [value=dark]", "aria-pressed") == "true"
    assert stamped(page) and page.problems == []


def test_the_theme_change_stops_taking_clicks_when_it_stops_showing(page):
    open_page(page, "/")
    page.click(".theme-switch button[value=light]")
    page.wait_for_function(
        "() => document.getAnimations()"
        ".some((a) => a.effect?.pseudoElement?.includes('view-transition'))"
    )
    longest = page.evaluate(
        "Math.max(...document.getAnimations()"
        ".filter((a) => a.effect?.pseudoElement?.startsWith('::view-transition'))"
        ".map((a) => a.effect.getComputedTiming().endTime))"
    )
    assert longest <= 200


# 6. Everybody -----------------------------------------------------------------------------------


def test_the_keyboard_and_a_screen_reader_come_along(page):
    open_page(page, "/")
    page.focus('.sidebar .nav a[href="/reports"]')
    page.keyboard.press("Enter")
    there(page, "/reports")
    focused = "[document.activeElement.localName, document.activeElement.textContent.trim()]"
    assert page.evaluate(focused) == ["h1", "Reports"]
    assert page.evaluate("document.activeElement.matches(':focus-visible')")
    spoken = "[...document.querySelectorAll('body > [aria-live=polite]')].map((e) => e.textContent)"
    assert page.evaluate(spoken) == ["Reports · Stealth"]
    page.keyboard.press("Tab")  # on into the page, never stuck
    assert page.evaluate("!!document.activeElement.closest('main') && "
                         "document.activeElement.matches(':focus-visible')")  # fmt: skip
    page.evaluate("document.activeElement.blur()")
    page.focus(".skip")
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.id") == "main"
    # A field that the page itself puts the keyboard in keeps it.
    follow_link(page, "/companies/add")
    assert page.evaluate("document.activeElement.id") == "f-site"
    # Back puts it on the link that was followed.
    follow_link(page, "/needs")
    link = page.locator("main .task a[href^='/cases/']").first
    href = link.get_attribute("href")
    link.focus()
    page.keyboard.press("Enter")
    there(page, href)
    page.evaluate("history.back()")
    there(page, "/needs")
    page.wait_for_timeout(500)  # brought up to date by now
    assert page.evaluate("document.activeElement.getAttribute('href')") == href
    assert stamped(page)


def test_the_highlight_slides_quickly_and_not_at_all_with_reduced_motion(browser):  # noqa: F811
    slide = """(path) => {
      const link = document.querySelector(`.sidebar .nav a[href="${path}"]`);
      link.dispatchEvent(new PointerEvent("pointerdown", {bubbles: true, button: 0}));
      const pill = link.querySelector(".nav-pill");
      return document.getAnimations().filter((a) => a.effect.target === pill)
        .map((a) => [a.effect.getComputedTiming().endTime,
          [...new Set(a.effect.getKeyframes().flatMap((k) => Object.keys(k)))]
            .filter((k) => !["offset", "computedOffset", "easing", "composite"].includes(k))]);
    }"""
    with screenshots.demo_server() as server:
        for motion in ("no-preference", "reduce"):
            tab = new_tab(browser, server, reduced_motion=motion)
            open_page(tab, "/")
            seen = tab.evaluate(slide, "/help")
            if motion == "reduce":
                assert seen == []
                tab.click('.sidebar .nav a[href="/reports"]')
                there(tab, "/reports")
                assert active(tab) == ["/reports"] and stamped(tab)
            else:
                [(length, moved)] = seen
                assert length <= 120 and moved == ["transform"]
            tab.context.close()


# 7. The same pages ------------------------------------------------------------------------------

LOOK = """() => {
  document.activeElement.blur();
  document.querySelector("main h1[tabindex]")?.removeAttribute("tabindex");
  return {
    main: document.querySelector("main").outerHTML,
    toolbar: document.querySelector(".toolbar").outerHTML,
    fields: [...document.querySelectorAll("main input, main select, main textarea")]
      .map((f) => `${f.name}=${f.value}/${f.checked}`),
    title: document.title,
    body: document.body.className,
    live: document.querySelector('meta[name="stealth-live"]')?.content ?? null,
    theme: document.documentElement.dataset.theme ?? null,
    nav: [...document.querySelectorAll(".sidebar .nav a")].map((a) =>
      [a.getAttribute("href"), a.getAttribute("aria-current"), a.textContent.trim(),
       !!a.querySelector(".nav-pill")].join()),
  };
}"""


def test_a_page_put_in_place_is_the_page_the_browser_would_load(browser):  # noqa: F811
    with screenshots.demo_server() as server:
        page = new_tab(browser, server, reduced_motion="reduce")  # numbers are there at once
        page.goto(page.base + "/cases/chatty-data")
        message = page.get_attribute('main a[href*="/messages/"]', "href")
        month = page.request.get(page.base + "/reports").text()
        [month, *_] = re.findall(r'href="(/reports/monthly/\d{4}-\d{2})"', month)
        paths = [
            *SIDEBAR, "/cases/refusing-corp", "/cases/chatty-data", message, "/needs/one",
            "/needs/one?at=1", "/activity", "/details", "/people", "/approve", "/recovery",
            "/old-accounts", "/companies/add", "/sent-automatically", month,
            "/cases?show=waiting&q=&sort=company", "/brokers?risk=higher", "/cases/chatty-data",
        ]  # fmt: skip
        whole = {}
        for path in paths:
            page.goto(page.base + path)
            page.evaluate("() => document.fonts.ready")
            whole[path] = page.evaluate(LOOK)
        open_page(page, "/help")
        page.evaluate("window.token = document.querySelector('[name=csrf]').value")
        for path in random.Random(5).sample(paths, len(paths)):
            follow_link(page, "/scan" if path != "/scan" else "/help")
            follow_link(page, path)
            page.wait_for_timeout(30)
            assert stamped(page), path
            assert page.evaluate(LOOK) == whole[path], path
            assert page.evaluate(
                "[...document.querySelectorAll('[name=csrf]')].every((i) => i.value === token)"
            )
        assert stamped(page) and page.problems == []
        page.context.close()


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_a_long_walk_finds_nothing_wrong(browser, theme):  # noqa: F811
    chance = random.Random(f"walk-{theme}")
    with screenshots.demo_server() as server:
        appearance.set_theme(theme)
        page = new_tab(browser, server, color_scheme=theme)
        page.on("requestfailed", lambda r: page.problems.append(f"failed: {r.url}"))
        page.on(
            "response",
            lambda r: r.status >= 400 and page.problems.append(f"HTTP {r.status}: {r.url}"),
        )
        open_page(page, "/")
        links = page.locator("a[href^='/']:not([download], [target], .brand, [href^='/setup'])")
        walked = ["/"]
        for step in range(60):
            if step % 7 == 6:
                before = page.evaluate("history.state.page")
                page.evaluate("history.back()")
                page.wait_for_function("(was) => history.state?.page !== was", arg=before)
                page.wait_for_function("() => refreshing === null || !going")
            else:
                near = [link for link in links.all() if link.is_visible()]
                link = chance.choice(near)
                to = link.get_attribute("href").split("#")[0]
                link.click()
                there(page, to)
            page.wait_for_load_state("networkidle")
            walked.append(page.evaluate("location.pathname"))
            assert page.evaluate("document.querySelector('main h1, main h2').textContent.trim()")
            assert page.locator("main").count() == 1 and page.locator(".nav-pill").count() <= 1
            assert page.evaluate("document.documentElement.dataset.theme") == theme
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), walked[-1]
        assert stamped(page), walked  # not one of them needed a new document
        assert page.problems == [], walked
        assert len(set(walked)) > 10
        page.context.close()


def test_nothing_typed_for_one_person_is_put_back_for_another(live, world):  # noqa: F811
    other, _code = world.store.create()
    with world.store.open(other) as profile:
        profile.save_person(
            Person(display_name="Pat Other", names=["Pat Other"], emails=["pat@example.org"])
        )
    kept = "sessionStorage.getItem('stealth-typed')"

    def type_and_leave():
        world.store.set_active(world.id)
        live.goto(live.base + "/details")
        add_box(live).locator("[name=value]").fill("020 7946 0123")
        live.evaluate("keepTyped(null)")
        assert "0123" in live.evaluate(kept)

    type_and_leave()
    world.store.set_active(other)
    live.goto(live.base + "/details")
    assert add_box(live).locator("[name=value]").input_value() == ""
    assert live.evaluate(kept) is None  # gone, and not only out of sight
    # Gone on any page of theirs, too, and kept through one of the same person's.
    type_and_leave()
    live.goto(live.base + "/help")
    assert "0123" in live.evaluate(kept)
    world.store.set_active(other)
    live.goto(live.base + "/help")
    assert live.evaluate(kept) is None
