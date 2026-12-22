from datetime import date

import pytest

from stealth.cases.state import Case, Status, find_case, transition
from stealth.core import clock
from stealth.profiles.store import Profile
from stealth_app import insights as ins
from stealth_app import views
from tests.test_monthly import at, letter, move, new_case, send

TODAY = date(2026, 11, 20)


@pytest.fixture
def history(profile: Profile) -> Profile:
    clock.set_time(at(9, 30, 23, 30))
    for key in ("alpha", "beta", "silent"):
        new_case(profile, key, key.title())
    clock.set_time(at(10, 1, 23))
    for key in ("alpha", "beta", "silent"):
        letter(profile, send(profile, key))
    clock.set_time(at(10, 6, 23))
    letter(profile, find_case(profile.conn, "alpha"), "reply", "in")
    replied = move(profile, "alpha", Status.REPLIED)
    clock.set_time(at(10, 8))
    transition(profile.conn, replied, Status.REMOVED, next_action_on=date(2027, 1, 1))
    clock.set_time(at(11, 4))
    letter(profile, find_case(profile.conn, "beta"), "reply", "in")
    move(profile, "beta", Status.REPLIED)
    clock.set_time(at(11, 5))
    move(profile, "beta", Status.NO_DATA)
    new_case(profile, "queued", "Queued")
    move(profile, "queued", Status.QUEUED)
    clock.set_time(at(11, 20))
    return profile


def test_empty(profile: Profile) -> None:
    assert ins.progress(profile, TODAY) == []
    assert ins.totals(profile, TODAY) == ins.Totals(0, 0, 0, 0, 0, 0, 0)
    assert ins.recent(profile) == []


def test_progress(history: Profile) -> None:
    points = ins.progress(history, TODAY)
    assert len(points) == 51
    assert points[0] == ins.Point(date(2026, 10, 1), 0, 0, 0)
    assert points[1] == ins.Point(date(2026, 10, 2), 3, 0, 0)
    assert points[7] == ins.Point(date(2026, 10, 8), 3, 1, 0)
    assert points[-1] == ins.Point(TODAY, 3, 1, 1)
    assert ins.progress(history, TODAY, 6) == points[::10]


def test_totals(history: Profile) -> None:
    summary = views.summary(views.grouped(views.rows(history)))
    assert ins.totals(history, TODAY) == ins.Totals(
        3, summary.progress, 1, 1, summary.needs, summary.problems, 2
    )


def test_recent(history: Profile) -> None:
    items = ins.recent(history, 100)
    assert len({i.broker_id for i in items}) == 4
    assert [i.at for i in items] == sorted((i.at for i in items), reverse=True)
    assert ins.recent(history, 2) == items[:2]
    assert any(i.text == "Held nothing" and i.tone == "good" for i in items)
    messages = {(i.at, i.broker_id) for i in items if i.message_id}
    assert len(messages) == 5
    assert all((i.at, i.broker_id) not in messages for i in items if i.text.startswith("Now:"))


def test_records(history: Profile) -> None:
    def result(key: str) -> ins.Record:
        return ins.record(history, find_case(history.conn, key))

    assert result("queued").label == "Not enough history yet"
    early = result("alpha")
    assert early.label == "Answers on time"
    assert early.average_days == 5
    assert result("beta").missed == result("beta").answered == 1
    silent = result("silent")
    assert silent.label == "Has missed a deadline"
    assert silent.missed == 1 and silent.average_days is None
    assert "0 of 1 request" in silent.explanation


def test_rounds(profile: Profile) -> None:
    clock.set_time(at(8, 1))
    case: Case = new_case(profile, "alpha", "Alpha")
    letter(profile, case)
    clock.set_time(at(8, 6))
    letter(profile, case, "reply", "in")
    clock.set_time(at(8, 7))
    letter(profile, case, "reply", "in")
    clock.set_time(at(9, 1))
    letter(profile, case)
    clock.set_time(at(10, 1))
    assert ins.record(profile, case).missed == 0
    clock.set_time(at(10, 2))
    result = ins.record(profile, case)
    assert (result.requests, result.answered, result.on_time, result.missed) == (2, 1, 1, 1)
    assert (
        "Answered 1 of 2 requests by the legal deadline, in 5 days on average."
        in result.explanation
    )
    assert ins.totals(profile, TODAY).written == 1


@pytest.mark.parametrize(
    ("category", "level"),
    [
        ("people-search", "Higher"),
        ("public-records", "Higher"),
        ("marketing-list", "Medium"),
        ("social-scraper", "Medium"),
        ("location-tracking", "Medium"),
        ("data-aggregator", "Lower"),
        ("other", "Lower"),
        (None, "Not rated"),
        ("unknown", "Not rated"),
    ],
)
def test_risk(category: str | None, level: str) -> None:
    rating = ins.risk(category)
    assert rating.level == level and rating.reason


def test_chart(history: Profile) -> None:
    points = ins.progress(history, TODAY)
    for short in ([], points[:1]):
        empty = ins.chart(short)
        assert empty.deleted_area == empty.held_area == empty.written_line == ""
        assert empty.y_ticks == empty.x_labels == []
    chart = ins.chart(points)
    assert chart.last == points[-1]
    assert chart.y_ticks[0][0] == 0 and chart.y_ticks[-1][0] == chart.y_max == 4
    assert [label for label, _ in chart.x_labels][::4] == ["1 Oct", "20 Nov"]
    for path in (chart.written_line, chart.deleted_area, chart.held_area):
        if path != chart.written_line:
            assert path.endswith("Z")
        coords = [float(v) for v in path.split() if v not in ("M", "L", "Z")]
        xs = coords[: 2 * len(points) : 2]
        assert xs == sorted(set(xs))
        assert all(0 <= y <= chart.height for y in coords[1::2])


def test_read_only(history: Profile) -> None:
    conn = history.conn

    def snapshot() -> tuple[int, int, int, int]:
        return (
            conn.execute("SELECT COUNT(*) FROM event").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM message").fetchone()[0],
            conn.execute("PRAGMA data_version").fetchone()[0],
            conn.total_changes,
        )

    case = find_case(conn, "alpha")
    before = snapshot()
    ins.chart(ins.progress(history, TODAY))
    ins.totals(history, TODAY)
    ins.recent(history)
    ins.record(history, case)
    ins.risk(case.category)
    assert snapshot() == before


def test_a_bounced_letter_is_not_a_missed_deadline(history: Profile) -> None:
    assert ins.record(history, find_case(history.conn, "silent")).missed == 1
    bounced = move(history, "silent", Status.BOUNCED)
    record = ins.record(history, bounced)
    assert record.missed == 0 and record.label == "Not enough history yet"


def test_month_by_month(history: Profile) -> None:
    months = ins.by_month(history)
    assert [m.key for m in months] == ["2026-10", "2026-11"]
    assert [m.short for m in months] == ["Oct 26", "Nov 26"]
    assert [(m.letters, m.replies, m.settled) for m in months] == [(3, 1, 1), (0, 1, 1)]
    assert months[-1].so_far and not months[0].so_far


def test_bars(history: Profile) -> None:
    months = ins.by_month(history)
    chart = ins.bars(months)
    assert len(chart.bars) == 6 and [label for label, _x in chart.labels] == [
        m.short for m in months
    ]
    tallest = max(chart.bars, key=lambda b: b.height)
    assert (tallest.series, tallest.value) == ("letters", 3)
    assert all(b.height == 0 for b in chart.bars if b.value == 0)
    assert all(b.x >= 0 and b.x + b.width <= chart.width for b in chart.bars)
    assert all(round(b.y + b.height, 1) == chart.baseline for b in chart.bars)
    assert "October 2026: 3 letters sent, 1 replies, 1 settled" in chart.summary


def test_no_bars_before_anything_happens(profile: Profile) -> None:
    chart = ins.bars(ins.by_month(profile))
    assert chart.bars == [] and chart.summary == ""
