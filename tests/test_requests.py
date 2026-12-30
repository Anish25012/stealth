from collections.abc import Iterator
from datetime import date

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from stealth.cases.state import Status
from stealth.core.logging_scrub import clear_known_values
from stealth.profiles.store import ProfileStore
from stealth_app import views
from stealth_app.server import create_app
from stealth_app.workspace import DemoWorkspace, RealWorkspace


@pytest.fixture
def client(store: ProfileStore) -> Iterator[TestClient]:
    token = "t" * 43
    app = create_app(token, 50124, workspace=RealWorkspace(store))
    with TestClient(app, base_url="http://127.0.0.1:50124", follow_redirects=False) as browser:
        assert browser.get("/auth", params={"t": token}).status_code == 303
        yield browser
        if app.state.dashboard.demo is not None:
            app.state.dashboard.demo.close()
        clear_known_values()


@pytest.fixture
def demo(client: TestClient) -> DemoWorkspace:
    state = client.app.state.dashboard
    assert client.post("/demo/start", data={"csrf": state.csrf}).status_code == 303
    return state.demo


@pytest.mark.parametrize("url", ["/cases", "/brokers"])
def test_before_setup(client: TestClient, url: str) -> None:
    page = client.get(url)
    assert page.status_code == 200
    assert "<h1>" in page.text
    assert ' style="' not in page.text and "<script>" not in page.text


def test_filters(client: TestClient, demo: DemoWorkspace) -> None:
    deleted = client.get("/cases?show=deleted&group=progress").text
    held = client.get("/cases?show=held").text
    assert "Prompt Data Ltd" in deleted and "Find-a-Neighbour" not in deleted
    assert "Prompt Data Ltd" not in held and "Find-a-Neighbour" in held
    done = client.get("/cases?group=done").text
    assert "<h1>Done</h1>" in done and "Prompt Data Ltd" in done and "Find-a-Neighbour" in done
    page = client.get("/cases").text
    assert "<h1>Requests</h1>" in page and "Showing 10 of 10 requests" in page
    assert ' style="' not in page and "<script>" not in page
    assert (
        client.get("/cases?show=bad&sort=bad").text.split("<tbody>")[1].split("</tbody>")[0]
        == page.split("<tbody>")[1].split("</tbody>")[0]
    )
    with demo.store.open() as profile:
        counts = views.request_counts(profile)
        ids = []
        for key in views.FILTERS:
            selected = views.requests(profile, show=key)
            assert len(selected) == counts[key]
            ids.extend(item.row.case.id for item in selected)
        rows = views.rows(profile)
        expected = {r.case.id for r in rows if r.case.status != Status.SKIPPED}
        assert set(ids) == expected and counts[""] == 10
        # "Needs you" here counts requests waiting on the person. (The sidebar counts to-dos:
        # two letters to approve are one to-do, and optional ones aren't counted.)
        # A refusal is on it and under Failed as well.
        assert counts["needs"] == views.nav_counts(views.grouped(rows))["/needs"] == 7
        refused = next(r.case.id for r in rows if r.case.status == Status.REFUSED)
        assert ids.count(refused) == 2
    assert 'Companies waiting on you <span class="count">7</span>' in page


def test_the_chart_leads_the_dashboard_once_autopilot_is_answered(
    client: TestClient, demo: DemoWorkspace
) -> None:
    state = client.app.state.dashboard
    client.post("/autopilot/choose", data={"csrf": state.csrf, "autopilot": "no"})
    main = client.get("/").text.split("<main", 1)[1]
    first = main.index("<section")
    assert main.index('aria-labelledby="status-h"') - first < 40
    # The chart's heading is about progress. What needs doing is left to Needs you.
    assert "2 of 7 companies done" in main
    assert "need you</h2>" not in main and "in hand" not in main


def test_the_score_says_when_listings_are_not_checked(
    client: TestClient, demo: DemoWorkspace
) -> None:
    page = client.get("/scan").text
    assert "Not complete: listings aren&#39;t checked yet" in page
    assert "Little of you is out there" not in page
    assert "Check a site below" in page and "so far" in page


def test_one_word_for_a_deletion(client: TestClient, demo: DemoWorkspace) -> None:
    page = client.get("/cases").text
    assert '<span class="badge tone-good">Deleted</span>' in page and "Removed" not in page
    assert '<span class="badge tone-held">Held nothing</span>' in page


def test_search_and_order(demo: DemoWorkspace) -> None:
    with demo.store.open() as profile:
        updated = views.requests(profile)
        case = updated[0].row.case
        for value in (case.broker_name, case.broker_domain, case.ref):
            assert value and updated[0] in views.requests(profile, q=f" {value.swapcase()} ")
        assert not views.requests(profile, q="no such company")
        times = [r.updated for r in updated if r.updated is not None]
        assert [r.updated for r in updated] == sorted(times, reverse=True) + [None] * (
            9 - len(times)
        )
        names = [r.row.case.broker_name.lower() for r in views.requests(profile, sort="company")]
        assert names == sorted(names)
        labels = [
            (r.row.info.label.lower(), r.row.case.broker_name.lower())
            for r in views.requests(profile, sort="status")
        ]
        assert labels == sorted(labels)
        dates = [r.row.case.deadline_on or date.max for r in views.requests(profile, sort="due")]
        assert dates == sorted(dates)


def test_directory(client: TestClient, demo: DemoWorkspace) -> None:
    page = client.get("/brokers").text
    assert "<h1>Data brokers</h1>" in page
    assert ' style="' not in page and "<script>" not in page
    entries = page.split("<tbody>")[1].split("</tbody>")[0].split("<tr>")[1:]
    with demo.store.open() as profile:
        brokers = views.brokers(profile)
        assert len(entries) == len(brokers) == 10
        for html, broker in zip(entries, brokers, strict=True):
            assert broker.row.case.broker_name in html and broker.kind in html
            assert broker.risk.level in html and broker.record.label in html
    higher = client.get("/brokers?risk=higher").text
    assert "Find-a-Neighbour" in higher and "People-search site" in higher
    assert "risk-higher" in higher and "risk-medium" not in higher and "risk-lower" not in higher
    assert "Find-a-Neighbour" not in client.get("/brokers?risk=lower").text
