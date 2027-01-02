"""What the polish rounds found, kept fixed: checked in a real browser against the demo.

Skipped when Playwright or a browser isn't available.
"""

from __future__ import annotations

import re

import pytest

pytest.importorskip("playwright.sync_api")

from stealth_app import dashboard
from tests.test_motion import browser, page  # noqa: F401

TOOLBAR = 56  # the sticky bar's height in CSS px


def colour(page, selector: str) -> tuple[int, ...]:  # noqa: F811
    text = page.evaluate(
        "(s) => getComputedStyle(document.querySelector(s)).backgroundColor", selector
    )
    inside = text[text.index("(") + 1 : text.index(")")]
    if inside.startswith("srgb"):  # color(srgb 0.68 0.13 0.16)
        return tuple(round(float(n) * 255) for n in inside.split()[1:4])
    return tuple(int(float(n)) for n in inside.split(",")[:3])


def test_static_files_are_kept_by_the_window(page):  # noqa: F811
    versioned = page.request.get(f"{page.base}/static/icons.svg?v={dashboard.STATIC_VERSION}")
    assert "immutable" in versioned.headers["cache-control"]
    assert page.request.get(page.base + "/static/icons.svg").headers["cache-control"] == "no-store"
    assert page.request.get(page.base + "/").headers["cache-control"] == "no-store"
    page.goto(page.base + "/")
    assert f"/static/icons.svg?v={dashboard.STATIC_VERSION}#" in page.content()


def test_a_red_button_stays_red_under_the_pointer(page):  # noqa: F811
    page.goto(page.base + "/styleguide")
    if page.locator(".button.destructive").count() == 0:
        pytest.skip("the style guide is off")
    page.hover(".button.destructive")
    page.wait_for_timeout(300)
    # Half-way through its change the colour is given in another form (oklab): wait it out.
    page.wait_for_function(
        "() => /^(rgb|color\\(srgb)/.test("
        "getComputedStyle(document.querySelector('.button.destructive')).backgroundColor)"
    )
    red, _green, blue = colour(page, ".button.destructive")
    assert red > blue + 60


@pytest.mark.parametrize("path", ["/settings", "/needs", "/cases"])
def test_tabbing_backwards_keeps_focus_below_the_top_bar(page, path):  # noqa: F811
    page.set_viewport_size({"width": 1024, "height": 640})
    page.goto(page.base + path)
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    page.keyboard.press("End")
    hidden = []
    for _ in range(30):
        page.keyboard.press("Shift+Tab")
        box = page.evaluate(
            """() => {
              const e = document.activeElement;
              if (!e || e === document.body || e.closest(".toolbar, .sidebar, .skip")) return null;
              const r = e.getBoundingClientRect();
              return {top: r.top, name: (e.textContent || e.id || "").trim().slice(0, 30)};
            }"""
        )
        if box and box["top"] < TOOLBAR - 1:
            hidden.append(box)
    assert hidden == []


@pytest.mark.parametrize("path", ["/cases", "/brokers"])
def test_tables_are_never_cut_off(page, path):  # noqa: F811
    for width in (853, 1024, 1280):
        page.set_viewport_size({"width": width, "height": 640})
        page.goto(page.base + path)
        cut = page.evaluate(
            "() => [...document.querySelectorAll('.table-wrap')]"
            ".some((w) => w.scrollWidth > w.clientWidth + 1)"
        )
        assert not cut, f"{path} at {width}"
        assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")


def test_saving_a_setting_says_so(page):  # noqa: F811
    page.goto(page.base + "/settings")
    assert page.locator(".saved").count() == 0
    page.click('form[action="/settings/complaints"] button[type="submit"]')
    page.wait_for_url("**/settings?saved=complaints#complaints-h")
    note = page.locator('form[action="/settings/complaints"] .saved')
    assert note.inner_text().strip() == "Saved" and note.get_attribute("role") == "status"
    names = page.evaluate(
        "() => [...document.querySelectorAll('button[type=submit]')]"
        ".filter((b) => b.textContent.trim() === 'Save').map((b) => b.getAttribute('aria-label'))"
    )
    assert len(names) == len(set(names)) and all(names)


def test_a_slip_has_a_way_back_to_the_form(page):  # noqa: F811
    page.goto(page.base + "/details")
    page.fill("#add-phone", "abc")
    with page.expect_navigation():  # a form asks whether it's its turn before it goes
        page.click('form:has(#add-phone) button[type="submit"]')
    assert "doesn't look like a phone number" in page.inner_text("main")
    page.click("[data-back]")
    page.wait_for_url("**/details")
    assert page.input_value("#add-phone") == "abc"  # what was typed is still there


def test_needs_you_leads_back_to_needs_you(page):  # noqa: F811
    page.goto(page.base + "/needs")
    link = page.locator('.task a[href^="/cases/"][href$="from=needs"]').first
    link.click()
    page.wait_for_url("**/cases/*from=needs")  # the page changes in place, a moment later
    assert page.inner_text("a.back").strip() == "Needs you"
    assert page.locator('input[name="from"][value="needs"]').count() >= 1
    page.goto(page.base + "/cases")
    page.locator('a[href^="/cases/"]').first.click()
    page.wait_for_url("**/cases/*")
    assert page.inner_text("a.back").strip() == "Requests"


def test_a_complaint_can_be_read_before_it_is_sent(page):  # noqa: F811
    page.goto(page.base + "/cases/silent-lists")
    page.click("details.draft summary")
    letter = page.inner_text("details.draft pre")
    assert "complaint" in letter.lower() and len(letter) > 200


def test_the_sidebar_number_is_the_same_everywhere(page):  # noqa: F811
    seen = {}
    for path in ["/", "/needs", "/reports", "/cases", "/people", "/settings", "/jobs/none"]:
        page.goto(page.base + path)
        badge = page.locator('.sidebar a[href="/needs"] .count')
        seen[path] = badge.inner_text() if badge.count() else None
    assert len(set(seen.values())) == 1 and seen["/"], seen
    page.goto(page.base + "/")
    assert page.inner_text("#needs-h + .count") == seen["/"]


def test_no_page_shows_a_code_name_or_a_bracketed_plural(page):  # noqa: F811
    for path in ["/", "/needs", "/activity", "/cases/refusing-corp", "/reports", "/settings"]:
        page.goto(page.base + path)
        text = page.inner_text("main")
        assert "(s)" not in text and "auto_settled" not in text, path
        assert "cycle" not in text.lower(), path


def test_a_theme_choice_survives_leaving_the_page_before_it_is_saved(page):  # noqa: F811
    page.goto(page.base + "/")
    start = page.evaluate("document.documentElement.dataset.theme || 'system'")
    other = "light" if start != "light" else "dark"
    # The save never lands: as on a slow computer where you click on before it finishes.
    page.route("**/settings/theme", lambda route: route.abort())
    page.click(f'.theme-switch button[value="{other}"]')
    page.goto(page.base + "/help")
    assert page.evaluate("document.documentElement.dataset.theme") == other  # shown at once
    page.unroute("**/settings/theme")
    with page.expect_response("**/settings/theme") as saved:
        page.goto(page.base + "/cases")  # and saved again from the next page
    assert saved.value.ok
    page.wait_for_function("() => sessionStorage.getItem('stealth-theme') === null")
    page.evaluate("sessionStorage.clear()")
    page.goto(page.base + "/")
    assert page.evaluate("document.documentElement.dataset.theme") == other  # the server has it


def test_arriving_numbers_never_show_before_they_count(page):  # noqa: F811
    page.route("**/static/app.js*", lambda route: route.abort())  # the count-up hasn't started
    page.goto(page.base + "/")
    hidden = "() => getComputedStyle(document.querySelector('.strip-number')).visibility"
    assert page.evaluate(hidden) == "hidden"
    page.wait_for_function(hidden.replace("visibility", "visibility === 'visible'"), timeout=6000)
    page.unroute("**/static/app.js*")
    page.goto(page.base + "/reports")  # not arriving any more: there from the start
    assert "arriving" not in page.evaluate("document.documentElement.className")


# Round 2 ---------------------------------------------------------------------------------------


def test_a_second_press_does_nothing_more(page):  # noqa: F811
    page.goto(page.base + "/cases/refusing-corp")
    posts = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    page.dblclick('form[action$="/complain"] button[type="submit"]')  # a real double-click
    page.wait_for_url("**/jobs/**")
    page.wait_for_function("() => document.querySelector('h1').textContent.trim() === 'Finished'")
    assert len([url for url in posts if url.endswith("/complain")]) == 1
    page.goto(page.base + "/cases/refusing-corp")
    assert page.inner_text("main").count("Formal complaint sent") == 1


def test_enter_in_the_edit_sheet_saves(page):  # noqa: F811
    page.goto(page.base + "/details")
    page.locator("[data-open^='edit-']").first.click()
    box = page.locator("dialog[open] input[name='value']")
    old = box.input_value()
    box.fill(old + " Changed")
    box.press("Enter")
    page.wait_for_url("**/details?note=changed")
    assert (old + " Changed") in page.inner_text("main")
    page.locator("[data-open^='edit-']").first.click()
    page.click("dialog[open] [data-close]")
    assert page.locator("dialog[open]").count() == 0


@pytest.mark.parametrize("path", ["/", "/reports/monthly/2026-11"])
def test_the_big_figures_share_a_line(page, path):  # noqa: F811
    for width in (1024, 1280):
        page.set_viewport_size({"width": width, "height": 800})
        page.goto(page.base + path)
        tops = page.evaluate(
            "() => [...document.querySelectorAll('.strip .strip-number')]"
            ".map((n) => Math.round(n.getBoundingClientRect().top))"
        )
        assert len(tops) >= 4 and len(set(tops)) == 1, (path, width, tops)


def test_chart_numbers_sit_on_their_lines(page):  # noqa: F811
    page.goto(page.base + "/")
    # Both in one look: the first page of a session rises into place, so between two looks on a
    # busy computer it moves.
    lines, labels = page.evaluate(
        "() => [[...document.querySelectorAll('.chart .chart-grid')]"
        ".map((l) => l.getBoundingClientRect().top).sort((a, b) => a - b),"
        " [...document.querySelectorAll('.chart-y span')].map((s) => {"
        " const r = s.getBoundingClientRect(); return (r.top + r.bottom) / 2; })"
        ".sort((a, b) => a - b)]"
    )
    assert len(lines) == len(labels) >= 3
    assert all(abs(a - b) <= 2 for a, b in zip(lines, labels, strict=True)), (lines, labels)


def test_the_icon_rail_fits_a_short_window(page):  # noqa: F811
    page.set_viewport_size({"width": 853, "height": 533})
    page.goto(page.base + "/")
    fits = page.evaluate(
        "() => { const s = document.querySelector('.sidebar-inner');"
        " return s.scrollHeight <= s.clientHeight && s.scrollWidth <= s.clientWidth; }"
    )
    assert fits


def test_focus_is_never_under_the_approve_bar(page):  # noqa: F811
    page.set_viewport_size({"width": 640, "height": 430})
    page.goto(page.base + "/approve")
    covered = []
    for _ in range(25):
        page.keyboard.press("Tab")
        hit = page.evaluate(
            """() => {
              const e = document.activeElement, bar = document.querySelector(".action-bar");
              if (!e || e === document.body || !bar || bar.contains(e)) return null;
              if (e.closest(".toolbar, .sidebar, .skip")) return null;
              const r = e.getBoundingClientRect(), b = bar.getBoundingClientRect();
              return r.bottom > b.top + 1 && r.top < b.bottom ? e.outerHTML.slice(0, 60) : null;
            }"""
        )
        if hit:
            covered.append(hit)
    assert covered == []
    assert page.locator(".action-bar").count() == 1  # the bar was there to be under


def test_an_email_shows_its_date_the_way_the_app_writes_dates(page):  # noqa: F811
    page.goto(page.base + "/cases/chatty-data")
    link = page.locator('a[href*="/messages/"], a[href*="/message"]').first
    if link.count() == 0:
        pytest.skip("no stored email to open")
    link.click()
    page.wait_for_url("**/messages/*")
    head = page.inner_text(".page-head")
    # The demo's email is dated the day before the test runs, so no month is named here.
    assert "+0000" not in head and re.search(r"Dated \d{1,2} [A-Z][a-z]+ 20\d\d, \d\d:\d\d", head)


def test_one_by_one_keeps_its_place(page):  # noqa: F811
    """Things skipped stay skipped: what's done leads to the same place in the run, which is
    then the next thing."""
    page.goto(page.base + "/needs/one?at=2")
    link = page.locator('.task a[href^="/cases/"]').first
    if link.count() == 0:
        pytest.skip("the third thing isn't a company page")
    assert link.get_attribute("href").endswith("from=one-2")
    link.click()
    page.wait_for_url("**/cases/*from=one-2")
    assert page.get_attribute("a.back", "href") == "/needs/one?at=2"
    assert page.get_attribute('main input[name="from"]', "value") == "one-2"
    assert dashboard.after({"from": ["one-2"]}, "x") == "/needs/one?at=2"
    assert dashboard.after({"from": ["one-2/../x"]}, "x") == "/cases/x"
    page.goto(page.base + "/needs/one")
    approve = page.locator('.task a[href^="/approve"]')
    if approve.count():
        approve.click()
        page.wait_for_url("**/approve*")
        assert page.get_attribute("a.back", "href") == "/needs/one?at=0"


ROWS = """<!doctype html><html lang="en-GB"><head><title>{title}</title>
<link rel="stylesheet" href="/static/app.css">
<script src="/static/first.js"></script><script src="/static/app.js" defer></script>{meta}</head>
<body><main id="main"><h1>Working</h1>
{card}
<section class="card" aria-labelledby="needs-h"><h2 id="needs-h">Needs you</h2>
<ul class="rows">
{rows}
</ul>
</section>
<details id="help"><summary>Help</summary><p>Words</p></details>
</main></body></html>"""


def test_a_new_row_or_card_leaves_the_rest_alone(page):  # noqa: F811
    """A row added above others, and a card added above a card, rebuild nothing below them."""
    step = {"n": 1}

    def row(name: str) -> str:
        return f'  <li><a href="/cases/{name}" id="{name}">{name}</a></li>'

    def answer(route):
        late = step["n"] > 1
        body = ROWS.format(
            title=f"Step {step['n']}",
            meta='<meta name="stealth-live" content="1">' if step["n"] < 3 else "",
            card='<section class="card" aria-labelledby="new-h"><h2 id="new-h">Reminders</h2>'
            "</section>"
            if late
            else "",
            rows="\n".join(row(n) for n in (["form-only"] if late else []) + ["orbit", "refusing"]),
        )
        step["n"] = min(step["n"] + 1, 3)
        route.fulfill(status=200, content_type="text/html", body=body)

    page.route("**/jobs/rows", answer)
    page.goto(page.base + "/jobs/rows")
    page.click("#help summary")
    page.evaluate("() => { document.getElementById('orbit').mine = 1; }")
    page.focus("#orbit")
    page.wait_for_function("() => document.title === 'Step 3'")
    assert page.evaluate("() => document.getElementById('orbit').mine") == 1  # not rebuilt
    assert page.evaluate("() => document.activeElement.id") == "orbit"
    assert page.evaluate("() => document.getElementById('help').open") is True
    names = page.evaluate("() => [...document.querySelectorAll('.rows a')].map((a) => a.id)")
    assert names == ["form-only", "orbit", "refusing"]
    fresh = page.evaluate("() => [...document.querySelectorAll('.rows li.fresh a')].map(a => a.id)")
    assert "orbit" not in fresh and "refusing" not in fresh  # they don't arrive again
    assert page.locator("#new-h").count() == 1


def test_a_double_click_leaves_the_sheet_open(page):  # noqa: F811
    page.goto(page.base + "/details")
    page.locator("[data-open^='edit-']").first.dblclick()
    page.wait_for_timeout(300)
    assert page.locator("dialog[open]").count() == 1
    page.wait_for_timeout(400)
    page.mouse.click(5, 5)  # a click on the dimmed area still closes it
    assert page.locator("dialog[open]").count() == 0


def test_skipping_letters_asks_first(page):  # noqa: F811
    page.goto(page.base + "/approve")
    if page.locator("[data-open='skip-sheet']").count() == 0:
        pytest.skip("no letters are waiting")
    waiting = page.locator("article.letter").count()
    page.click("[data-open='skip-sheet']")
    assert "can't be brought back" in page.inner_text("dialog[open]")
    page.click("dialog[open] [data-close]")
    assert page.locator("article.letter").count() == waiting


def test_history_never_shows_a_code_name():
    """Every kind of event a company's history can hold has words."""
    import re
    from pathlib import Path

    from stealth import addresses, reach
    from stealth_app import views

    kinds = {addresses.SEARCH_EVENT, addresses.REDIRECT_EVENT, reach.EVENT}
    for state in ("queued", "sent", "skipped"):
        kinds |= {f"email_followup_{state}", f"sender_request_{state}"}
    for source in Path("src/stealth").rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        said = r"events\.append\(\s*[\w.]+,\s*\"([a-z_]+)\",\s*case_id"
        kinds |= {call.group(1) for call in re.finditer(said, text)}
    told_otherwise = {"status_changed", "reply_received"}  # worded by `views.timeline` itself
    assert sorted(kinds - told_otherwise - set(views.EVENT_TEXT)) == []


@pytest.mark.parametrize(
    ("path", "button"),
    [("/old-accounts", "Scan my Gmail"), ("/protect", "Add breach")],
)
def test_small_print_never_touches_the_button_above_it(page, path, button):  # noqa: F811
    page.goto(page.base + path)
    gap = page.evaluate(
        """(name) => {
          const all = [...document.querySelectorAll("main button")];
          const b = all.find((e) => e.textContent.trim() === name);
          if (!b) return null;
          let row = b.closest(".button-row") || b.closest("form") || b;
          let next = row.nextElementSibling;
          while (!next && row.parentElement) {
            row = row.parentElement;
            next = row.nextElementSibling;
          }
          if (!next || next.localName !== "p") return null;
          return next.getBoundingClientRect().top - b.getBoundingClientRect().bottom;
        }""",
        button,
    )
    if gap is None:
        pytest.skip("that button isn't followed by small print here")
    assert gap >= 8


def test_a_download_button_works_a_second_time(page):  # noqa: F811
    """A download leaves the page where it is: the one-press guard must let go again."""
    page.goto(page.base + "/help")
    posts = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    page.evaluate(
        """() => {
          const frame = document.createElement("iframe");
          frame.name = "sink"; frame.hidden = true;
          const form = document.createElement("form");
          form.method = "post"; form.action = "/made-up-download"; form.target = "sink";
          form.dataset.download = "";
          form.innerHTML = '<button id="dl" type="submit">Download</button>';
          document.querySelector("main").append(frame, form);
        }"""
    )
    page.click("#dl")
    page.click("#dl")  # at once: dropped
    page.wait_for_timeout(300)
    assert len(posts) == 1
    page.wait_for_timeout(1600)
    page.click("#dl")  # later: a second download
    page.wait_for_timeout(300)
    assert len(posts) == 2


def test_one_by_one_ends_instead_of_reopening_what_was_skipped(page):  # noqa: F811
    page.goto(page.base + "/needs/one")
    total = int(page.inner_text(".page-head p").split(" of ")[1])
    page.goto(page.base + f"/needs/one?at={total}")  # where finishing the last one leads
    assert "end of the list" in page.inner_text("main")
    assert f"{total} you skipped" in page.inner_text("main")
