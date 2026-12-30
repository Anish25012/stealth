"""Pages say what is true: numbers with one name agree, times read naturally, and what was done,
or not done, is said. Made-up people only; the browser tests skip without a browser.
"""

import io
import re
import zipfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from stealth import autopilot
from stealth.cases import engine
from stealth.cases.state import Status, all_cases, find_case
from stealth.custom import store as custom
from stealth.custom.policy_fetch import Lookup
from stealth.protect import incidents
from stealth_app import dashboard, insights, tasks, views
from tests.test_busy import (
    _forget_scrub_values,  # noqa: F401 - a fixture
    browser,  # noqa: F401 - a fixture
    live,  # noqa: F401 - a fixture
    open_delete,
    world,  # noqa: F401 - a fixture
)
from tests.test_dashboard import app, client, demo, post, real  # noqa: F401
from tests.test_email_notes import text_of
from tests.test_motion import page  # noqa: F401


def number_beside(shown: str, name: str) -> int:
    return int(re.search(rf'{name} <span class="count">(\d+)<', shown).group(1))


# Numbers ----------------------------------------------------------------------------------------


def test_in_progress_is_one_number_wherever_it_is_shown(client, demo):  # noqa: F811
    with demo.store.open() as profile:
        today = views.today_for(profile)
        sent = next(c for c in all_cases(profile.conn) if c.status is Status.SENT)
        with profile.conn:  # a complaint has gone: in progress, and under Escalated too
            profile.conn.execute(
                "UPDATE cases SET status = 'complaint_sent', complaint_on = ? WHERE id = ?",
                (today.isoformat(), sent.id),
            )
        rows = views.rows(profile)
        listed = views.requests(profile, show="progress")
        assert sent.id in {r.row.case.id for r in listed}
        assert sent.id in {r.row.case.id for r in views.requests(profile, show="escalated")}
        number = len(listed)
        assert number == views.request_counts(profile)["progress"]
        assert number == insights.totals(profile, today).in_progress
        assert number == views.summary(views.grouped(rows)).progress
    assert number_beside(client.get("/cases").text, "In progress") == number
    strip = client.get("/").text.split('data-stat="progress"')[1]
    assert re.search(r'class="strip-number">(\d+)<', strip).group(1) == str(number)
    said = f"{number} request{'' if number == 1 else 's'} in progress"
    assert said in client.get("/reports").text


def test_companies_waiting_and_things_to_do_have_different_names(client, demo):  # noqa: F811
    shown = client.get("/cases").text
    with demo.store.open() as profile:
        companies = sum(views.needs_you(row) for row in views.rows(profile))
        to_do = tasks.count(tasks.for_profile(profile))
    assert companies != to_do  # two letters are two companies, and one thing to do
    assert number_beside(shown, "Companies waiting on you") == companies
    assert f'aria-label="{to_do} waiting">{to_do}<' in shown
    assert "Needs you in the sidebar counts things to do" in text_of(client.get("/cases"))


@pytest.mark.parametrize(
    ("minutes", "said"),
    [
        (1, "1 minute"),
        (59, "59 minutes"),
        (60, "1 hour"),
        (102, "1 hour 40 minutes"),
        (118, "2 hours"),
        (297, "5 hours"),
    ],
)
def test_a_long_time_is_said_in_hours(minutes, said):
    assert views.duration(minutes) == said


def test_needs_you_says_the_time_it_takes(client, demo, monkeypatch):  # noqa: F811
    real_list = tasks.for_profile
    monkeypatch.setattr(
        tasks,
        "for_profile",
        lambda *a, **k: [replace(t, minutes=99) for t in real_list(*a, **k)],
    )
    shown = text_of(client.get("/needs"))
    assert re.search(r"about \d+ hours?( \d+ minutes)? in all", shown)
    assert "about a minute" not in shown.lower()


# What a page leads to ----------------------------------------------------------------------------


def test_the_place_named_is_the_addresss_own_and_never_the_address(client, demo):  # noqa: F811
    with demo.store.open() as profile:
        person = profile.person()
        extra = ["one@icloud.com", "two@example.org"]
        profile.save_person(replace(person, emails=[*person.emails, *extra]))
        for address in profile.person().emails:
            place = tasks._place_of(profile, address)
            assert "@" not in place and place.startswith("/details#")
            shown = client.get("/details").text
            spot = shown.split(f'id="{place.split("#")[1]}"')
            assert len(spot) == 2  # there, and once
            title = shown.rindex("<li", 0, shown.index(address))
            assert title <= len(spot[0]) + 4


def test_add_a_company_says_what_happens_next(client, demo):  # noqa: F811
    seen = "Nothing is sent until you've seen the letter."
    with demo.store.open() as profile:
        profile.save_settings(autopilot=False)
    off = text_of(client.get("/companies/add"))
    assert seen in off and "Autopilot is on" not in off
    with demo.store.open() as profile:
        profile.save_settings(autopilot=True, autopilot_from=None)
        assert autopilot.sends_letters(profile.settings(), views.today_for(profile))
    on = text_of(client.get("/companies/add"))
    assert seen not in on and "the letter goes straight away" in on
    with demo.store.open() as profile:  # on, but not started
        later = views.today_for(profile) + timedelta(days=30)
        profile.save_settings(autopilot_from=later.isoformat())
    assert seen in text_of(client.get("/companies/add"))


@pytest.mark.parametrize(
    ("path", "back"), [("/old-accounts", "/protect"), ("/sent-automatically", "/settings")]
)
def test_every_page_below_another_has_a_way_back(client, demo, path, back):  # noqa: F811
    assert f'<a class="back" href="{back}">' in client.get(path).text


# What was done is said --------------------------------------------------------------------------


def test_a_deleted_log_is_said_to_be_deleted(client, demo):  # noqa: F811
    with demo.store.open() as profile:
        today = views.today_for(profile)
        log = incidents.start(profile, "card-used", today, today)
    shown = client.get(f"/recovery/{log}")
    assert 'data-done="The log was deleted."' in shown.text
    post(client, f"/recovery/{log}/delete", confirm="yes")
    gone = client.get(f"/recovery/{log}")
    assert gone.status_code == 200 and "This log was deleted" in gone.text
    assert 'href="/recovery"' in gone.text.split("<main", 1)[1]
    assert 'role="alert"' not in gone.text and "Go back and try again" not in gone.text
    assert client.get(f"/recovery/{log + 50}").status_code == 400  # one that never was
    # The database gives the number out again: that log is there.
    where = post(client, "/recovery/start", situation="card-used", started=today.isoformat())
    assert where.headers["location"] == f"/recovery/{log}"
    assert "This log was deleted" not in client.get(f"/recovery/{log}").text


def test_a_new_address_is_said_to_be_added(client, demo):  # noqa: F811
    done = post(client, "/details/add", kind="email", value="older@example.org")
    assert done.headers["location"] == "/details/follow-up?note=added"
    assert "Added. Letters not yet sent will use it." in text_of(
        client.get(done.headers["location"])
    )
    assert "Added." not in text_of(client.get("/details/follow-up"))


def test_activity_says_when_it_stops_short(client, demo, monkeypatch):  # noqa: F811
    older = "Anything older isn't listed here."
    assert older not in text_of(client.get("/activity"))
    with demo.store.open() as profile:
        n = len(insights.recent(profile, 10_000))
    monkeypatch.setattr(dashboard, "ACTIVITY_SHOWN", n)
    shown = text_of(client.get("/activity"))
    assert older not in shown and "Everything Stealth" in shown
    monkeypatch.setattr(dashboard, "ACTIVITY_SHOWN", n - 1)
    shown = text_of(client.get("/activity"))
    assert older in shown and f"The newest {n - 1} things" in shown and "Everything" not in shown


def test_switching_off_says_what_still_goes_and_it_does(world):  # noqa: F811
    """Autopilot off, with nothing being sent: emails the person approved still go."""
    world.save(autopilot=True)
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
    answer = world.post("/settings/autopilot")
    shown = text_of(world.client.get(answer.headers["location"].split("#")[0]))
    assert (
        "Autopilot is off. 3 letters are back to waiting for your OK. 1 email you approved "
        "yourself is still waiting, to go from the next check, within your daily limit." in shown
    )
    world.check()
    world.finish()
    with world.store.open(world.id) as profile:
        assert not autopilot.is_on(profile.settings())
        assert find_case(profile.conn, "acme").status is Status.SENT
    assert world.sent_to() == ["acme"]


def test_switching_off_with_nothing_waiting_adds_nothing(world):  # noqa: F811
    world.save(autopilot=True)
    with world.store.open(world.id) as profile:
        for case in engine.drafts_waiting(profile):
            engine.skip(profile, case.broker_id)
    assert "autopilot=" not in world.post("/settings/autopilot").headers["location"]


# Words ------------------------------------------------------------------------------------------


def test_a_moment_is_said_by_the_clock_here():
    moment = datetime(2026, 7, 21, 9, 0, tzinfo=UTC)
    here = moment.astimezone()
    assert views.local_time(moment) == f"21 July 2026, {here:%H:%M}" or here.day != 21
    assert dashboard.TEMPLATES.filters["when"](moment) == views.local_time(moment)
    assert "UTC" not in views.local_time(moment)


def test_no_page_for_a_person_has_these_words():
    for name in dashboard.TEMPLATES.list_templates():
        if name.endswith(".html") and name != "styleguide.html":
            source = dashboard.TEMPLATES.loader.get_source(dashboard.TEMPLATES, name)[0]
            for word in ("SHA-256", "tamper-evident", " UTC"):
                assert word not in source, (name, word)


def test_the_evidence_pack_reads_in_the_persons_own_time(client, demo):  # noqa: F811
    with demo.store.open() as profile:
        case = next(c for c in all_cases(profile.conn) if c.last_request_on)
        pack = zipfile.ZipFile(io.BytesIO(views.evidence_pack(profile, case)))
    text = pack.read("README.txt").decode()
    assert "Timeline (times in United Kingdom):" in text
    assert "UTC" not in text and "SHA-256" not in text and "+00:00" not in text


# In a browser -----------------------------------------------------------------------------------


def test_enter_never_deletes_and_never_closes_the_sheet(live):  # noqa: F811
    sheet = open_delete(live)
    assert "Pressing Enter here does nothing." in sheet.inner_text()
    sheet.locator("[name=confirm]").press("Enter")
    live.wait_for_timeout(300)
    assert sheet.is_visible() and live.posts == []
    assert sheet.locator("[name=confirm]").input_value() == "DELETE"
    sheet.get_by_role("button", name="Delete for good").click()
    live.locator(".toast", has_text="Deleted. Nothing about them is left").wait_for()
    assert len(live.posts) == 1


def test_skip_asks_once_with_a_way_back(live):  # noqa: F811
    live.goto(live.base + "/cases/acme")
    live.locator("[data-open=skip-sheet]").click()
    sheet = live.locator("dialog[open]")
    assert "Stealth will send them nothing from now on" in sheet.inner_text()
    sheet.get_by_role("button", name="Keep them").click()
    live.wait_for_function("() => !document.querySelector('dialog[open]')")
    assert live.posts == [] and live.world.statuses()["acme"] is not Status.SKIPPED
    live.locator("[data-open=skip-sheet]").click()
    with live.expect_navigation():
        sheet.get_by_role("button", name="Skip them").click()
    assert live.world.statuses()["acme"] is Status.SKIPPED
    live.locator(".toast", has_text="Skipped.").wait_for()


def test_a_tick_nobody_saved_looks_unsaved(live):  # noqa: F811
    with live.world.store.open(live.world.id) as profile:
        today = views.today_for(profile)
        log = incidents.start(profile, "card-used", today, today)
    live.goto(f"{live.base}/recovery/{log}")
    form = live.locator("form.play-form").first
    line = form.locator(".unsaved")
    assert line.inner_text() == ""
    form.locator("[name=done]").check()
    assert line.inner_text() == "Not saved yet"
    form.locator("[name=done]").uncheck()
    assert line.inner_text() == ""
    form.locator("[name=done]").check()
    with live.expect_navigation():
        form.locator("button[type=submit]").click()
    assert live.locator("form.play-form .unsaved").all_inner_texts().count("Not saved yet") == 0
    assert live.locator("form.play-form [name=done]").first.is_checked()


def test_the_link_to_connect_an_address_puts_the_keyboard_there(live):  # noqa: F811
    live.world.post("/details/add", kind="email", value="older@icloud.com")
    live.goto(live.base + "/needs")
    live.evaluate(
        "() => { const a = Object.assign(document.createElement('a'), {href: '/details#email-2'});"
        " document.querySelector('main').append(a); a.click(); }"
    )
    live.wait_for_function("() => document.activeElement?.id === 'email-2'")
    assert "Send from this address too" in live.evaluate("document.activeElement.textContent")
    title = live.locator(".row-title", has_text="older@icloud.com")
    assert title.bounding_box()["y"] > 56  # the address it is about can be seen as well


def test_saying_no_to_a_company_says_so(live):  # noqa: F811
    with live.world.store.open(live.world.id) as profile:
        company = custom.save_lookup(profile, Lookup("shopwise.example", "Shopwise"))
    live.goto(f"{live.base}/companies/add/{company.id}")
    with live.expect_navigation():
        live.get_by_role("button", name="Don't add them").click()
    live.locator(".toast", has_text="Not added. Stealth won't write to").wait_for()


@pytest.mark.parametrize("width", [1024, 683, 520])  # 683: 1024 at 150% scaling
def test_a_month_keeps_its_words_on_a_line(page, width):  # noqa: F811
    """A long status goes under a company's news, and doesn't squeeze it to one word a line."""
    page.set_viewport_size({"width": width, "height": 640})
    page.goto(page.base + "/reports/monthly/2026-11")
    rows = page.locator(".row:has(.month-events)")
    assert rows.count()
    page.evaluate(
        "document.querySelectorAll('.row:has(.month-events) .badge')"
        ".forEach((badge) => (badge.textContent = 'They asked for ID or details'))"
    )
    for i in range(rows.count()):
        assert rows.nth(i).locator(".row-main").bounding_box()["width"] > 200
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
