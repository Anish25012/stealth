"""Motion and live updates, in a real browser against the demo.

The theme changes as one picture and survives fast clicking; blocks rise only on the first page
of a session; pages that follow running work change in place, keeping scroll, focus and open
sections. Skipped when Playwright or a browser isn't available.
"""

from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")

from tools import screenshots

LIVE = """<!doctype html><html lang="en-GB"><head><title>{title}</title>
<link rel="stylesheet" href="/static/app.css">
<script src="/static/first.js"></script><script src="/static/app.js" defer></script>{meta}</head>
<body class="{body}"><div class="sidebar"><nav class="nav"><a href="/needs">Needs you
<span class="count">{count}</span></a></nav></div>
<main id="main"><h1>Working</h1>{notice}
<details id="more"><summary>More</summary><p>Detail</p></details>
<input id="box" value="typed">
<ul class="timeline">{lines}</ul>
<div class="tall">{filler}</div>
<p><span class="stat-number">{number}</span></p></main></body></html>"""


def live(step: int) -> str:
    return LIVE.format(
        title=f"Step {step}",
        meta='<meta name="stealth-live" content="1">' if step < 3 else "",
        body="refreshing" if step < 3 else "",
        count=step,
        # A block above everything else that goes when the work ends: nothing below it may be
        # rebuilt because of that.
        notice='<div class="notice"><p>Stealth is working</p></div>' if step < 3 else "",
        lines="".join(f"<li>line {n}</li>" for n in range(step)),
        filler="<p>.</p>" * 200,
        number=step * 10,
    )


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        try:
            found = screenshots._browser(playwright)
        except RuntimeError as exc:
            pytest.skip(str(exc))
        yield found
        found.close()


@pytest.fixture
def page(browser):
    with screenshots.demo_server() as server:
        context = browser.new_context()
        tab = context.new_page()
        tab.problems = []
        tab.on("pageerror", lambda error: tab.problems.append(str(error)))
        tab.on("console", lambda m: tab.problems.append(m.text) if m.type == "error" else None)
        tab.base = server.base_url
        enter(tab, server)
        yield tab
        context.close()


def enter(tab, server) -> None:
    """Open the window as the app does, start the demo, and forget this was the first page."""
    tab.route("**/favicon.ico", lambda route: route.fulfill(status=204))
    tab.goto(server.login_url())
    tab.request.post(f"{server.base_url}/demo/start", form={"csrf": server.dashboard.csrf})
    tab.evaluate("sessionStorage.clear()")
    tab.problems.clear()


def classes(page) -> str:
    return page.evaluate("document.documentElement.className")


def test_blocks_rise_only_as_stealth_opens(page):
    page.goto(page.base + "/")
    assert "arriving" in classes(page)
    page.goto(page.base + "/cases")
    assert "arriving" not in classes(page)
    page.goto(page.base + "/")
    assert "arriving" not in classes(page)
    assert page.evaluate("getComputedStyle(document.querySelector('main > *')).animationName") == (
        "none"
    )
    assert page.problems == []


def test_the_theme_changes_as_one_picture(page):
    page.goto(page.base + "/")
    page.click(".theme-switch button[value=dark]")
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    # While it changes, nothing fades by itself.
    assert "theme-changing" in classes(page)
    assert page.evaluate(
        "getComputedStyle(document.querySelector('.button')).transitionDuration"
    ) in (
        "0s",
        "",
    )
    page.wait_for_function("() => !document.documentElement.classList.contains('theme-changing')")
    assert page.evaluate("getComputedStyle(document.body).transitionDuration") == "0s"
    assert page.problems == []


def test_fast_clicks_on_the_theme_are_safe(page):
    page.goto(page.base + "/")
    for _ in range(4):
        for theme in ("dark", "light", "system", "dark"):
            page.click(f".theme-switch button[value={theme}]", no_wait_after=True)
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    page.wait_for_function("() => !document.documentElement.classList.contains('theme-changing')")
    pressed = page.evaluate(
        "[...document.querySelectorAll('.theme-switch button[aria-pressed=true]')].map(b=>b.value)"
    )
    assert pressed == ["dark"]
    page.wait_for_load_state("networkidle")
    page.goto(page.base + "/cases")  # the server kept the last choice, not an earlier one
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    assert page.problems == []


def test_clicks_a_moment_apart_show_the_newest_choice_at_once(page):
    """A slower computer leaves a moment between "fast" clicks: long enough for one fade to
    end, so the next click would start a fade of its own, and a fade shows its choice only
    when the browser gets round to it. Someone trying the choices one after another gets each
    at once, with no fade to wait for. (The click and the look are one step in the page, so
    no frame can slip in between and hide a late change.)"""
    click_and_look = """(theme) => {
        document.querySelector(`.theme-switch button[value=${theme}]`).click();
        return document.documentElement.dataset.theme || "system";
    }"""
    page.goto(page.base + "/")
    page.click(".theme-switch button[value=light]")
    for theme in ("dark", "light", "system", "dark"):
        page.wait_for_timeout(350)  # longer than the fade, shorter than a second
        assert page.evaluate(click_and_look, theme) == theme
    page.wait_for_function("() => !document.documentElement.classList.contains('theme-changing')")
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    pressed = page.evaluate(
        "[...document.querySelectorAll('.theme-switch button[aria-pressed=true]')].map(b=>b.value)"
    )
    assert pressed == ["dark"]
    assert page.problems == []


def test_reduced_motion_changes_the_theme_at_once(browser):
    with screenshots.demo_server() as server:
        context = browser.new_context(reduced_motion="reduce")
        tab = context.new_page()
        tab.problems = []
        enter(tab, server)
        tab.goto(server.base_url + "/")
        tab.click(".theme-switch button[value=dark]")
        assert tab.evaluate("document.documentElement.dataset.theme") == "dark"
        tab.wait_for_function(
            "() => !document.documentElement.classList.contains('theme-changing')"
        )
        context.close()


def test_a_page_following_work_changes_in_place(page):
    step = {"n": 1}
    asked = []

    def answer(route):
        asked.append(step["n"])
        route.fulfill(status=200, content_type="text/html", body=live(step["n"]))
        step["n"] = min(step["n"] + 1, 3)

    page.route("**/jobs/made-up", answer)
    page.goto(page.base + "/jobs/made-up")
    page.click("#more summary")
    page.focus("#box")
    page.fill("#box", "my words")
    page.evaluate("window.scrollTo(0, 900); window.stamp = 1")
    page.evaluate("document.getElementById('more').mine = 1")
    place = "document.querySelector('.tall p:nth-child(40)').getBoundingClientRect().top"
    # This is the session's first page, so its blocks rise 8px into place: measure after that.
    page.wait_for_function("() => document.getAnimations().length === 0")
    before = page.evaluate(place)
    page.wait_for_function("() => document.title === 'Step 3'")
    assert page.evaluate("window.stamp") == 1  # never reloaded
    assert page.evaluate("document.getElementById('more').open") is True
    assert page.evaluate("document.getElementById('more').mine") == 1  # the same block, kept
    assert page.evaluate("document.querySelector('main .notice')") is None
    assert page.evaluate("document.activeElement.id") == "box"
    assert page.input_value("#box") == "my words"
    # What the reader was looking at hasn't moved, though lines were added above it.
    assert abs(page.evaluate(place) - before) < 2 and page.evaluate("window.scrollY") >= 900
    assert page.evaluate("document.querySelectorAll('.timeline li').length") == 3
    assert page.evaluate("document.querySelector('.timeline li:last-child').className") == "fresh"
    assert page.inner_text(".sidebar .count") == "3"
    assert page.evaluate("document.body.className") == ""
    page.wait_for_function("() => document.querySelector('.stat-number').textContent === '30'")
    page.wait_for_timeout(2500)
    assert len(asked) == 3  # the last answer said the work was over: no more asking
    assert page.problems == []


def test_live_pages_still_refresh_without_scripts(page):
    html = page.request.get(page.base + "/static/app.js").text()
    assert "stealth-live" in html
    import pathlib

    templates = pathlib.Path(screenshots.__file__).parents[1] / "src/stealth_app/templates"
    for name in ("job.html", "overview.html", "setup_google.html"):
        text = (templates / name).read_text(encoding="utf-8")
        assert '<noscript><meta http-equiv="refresh"' in text and 'name="stealth-live"' in text
