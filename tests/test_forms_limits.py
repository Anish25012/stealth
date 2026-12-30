"""Forms sent by themselves keep to Autopilot's limits. Sending by itself is locked off in this
version (`flow.AUTO_ALLOWED`); these tests unlock it, and use a window with no browser."""

from datetime import timedelta

import pytest

from stealth import cycle
from stealth.cases import engine
from stealth.core import clock
from stealth.core.errors import StealthError
from stealth.core.watch import Stopped, Watch
from stealth.db import events
from stealth.forms import flow
from tests.forms_helpers import FakeWindow, broker, case_for, fake_window

pytestmark = pytest.mark.usefixtures("held_back_features_on")


@pytest.fixture(autouse=True)
def _unlocked(monkeypatch):
    monkeypatch.setattr(flow, "AUTO_ALLOWED", True)
    FakeWindow.sent, FakeWindow.opened = [], []


class NoMail:
    wants_bcc = False

    def fetch_since(self, _day):
        return []

    def send(self, *_args, **_kw):
        raise AssertionError("a letter was sent")


@pytest.mark.parametrize("why", ["autopilot off", "start date to come", "optional company", None])
def test_automatic_forms_keep_autopilots_limits(profile, why):
    tier = "extended" if why == "optional company" else "core"
    b = broker(tier=tier)
    case_for(profile, b, tier)
    later = (clock.now().date() + timedelta(days=30)).isoformat()
    profile.save_settings(
        forms="auto",
        autopilot=why != "autopilot off",
        autopilot_from=later if why == "start date to come" else None,
    )
    report = cycle.run_cycle(
        profile,
        {b.id: b},
        NoMail(),
        NoMail(),
        sleep=lambda _: None,
        hold_for_approval=True,
        make_window=FakeWindow,
    )
    assert bool(FakeWindow.sent) is (why is None) is bool(report.forms.sent)


def several(profile, *keys):
    brokers = {k: broker(k) for k in keys}
    for b in brokers.values():
        case_for(profile, b)
    profile.save_settings(forms="auto", autopilot=True)
    return brokers


def test_forms_count_towards_the_daily_limit(profile):
    brokers = several(profile, "aaa", "bbb", "ccc", "ddd")
    j = engine.jurisdiction_of(profile)
    for _ in range(2):  # the daily check, then "Check now" the same day
        flow.run(profile, brokers, FakeWindow, limit=2 - engine.sent_today(profile, j))
    assert len(FakeWindow.sent) == 2 == engine.sent_today(profile, j)
    clock.set_time(clock.now() + timedelta(days=1))
    assert engine.sent_today(profile, j) == 0


def test_a_form_with_a_robot_check_does_not_starve_the_rest(profile):
    brokers = several(profile, "aaa", "bbb", "zzz")

    class Mixed(FakeWindow):
        def open(self, url):
            super().open(url)
            self.robot = "zzz" not in url

    for _day in range(2):
        flow.run(profile, brokers, Mixed, limit=2)
    visits = [u.split("/")[2][:3] for u in FakeWindow.opened]
    assert visits == ["aaa", "bbb", "zzz"] and len(FakeWindow.sent) == 1


@pytest.mark.parametrize("error", [StealthError("The page went."), RuntimeError("anything")])
def test_one_bad_form_does_not_stop_the_rest(profile, error):
    brokers = several(profile, "aaa", "zzz")

    class First(FakeWindow):
        def open(self, url):
            super().open(url)
            if "aaa" in url:
                raise error

    report = flow.run(profile, brokers, First, limit=5)
    assert (report.blocked, report.sent) == (["aaa"], ["zzz"])


def test_the_person_can_still_send_one_they_checked_when_auto_is_on(profile):
    brokers = several(profile, "aaa")
    (case,) = flow.waiting(profile, brokers)
    with fake_window() as window:
        item = flow.prepare(profile, case, window, brokers)
        assert flow.send(profile, item, window, actor="you").sent


def test_a_stored_auto_reads_as_show_while_it_is_locked(profile, monkeypatch):
    brokers = several(profile, "aaa")
    monkeypatch.setattr(flow, "AUTO_ALLOWED", False)
    assert flow.mode(profile.settings()) == "show"
    (case,) = flow.waiting(profile, brokers)
    with fake_window() as window:
        item = flow.prepare(profile, case, window, brokers)
        assert not flow.send(profile, item, window, actor="stealth").sent
        assert not FakeWindow.sent


class Gap(Watch):
    """The person has a turn at the safe point before the second form."""

    def __init__(self, do):
        super().__init__()
        self.do, self.steps = do, 0

    def pause(self, seconds=None):
        self.steps += 1
        if self.steps == 2:
            self.do()


def test_what_changes_between_two_forms_counts(profile):
    brokers = several(profile, "aaa", "bbb", "ccc")
    later = (clock.now().date() + timedelta(days=30)).isoformat()
    flow.run(
        profile,
        brokers,
        FakeWindow,
        limit=3,
        watch=Gap(lambda: profile.save_settings(autopilot_from=later)),
    )
    assert len(FakeWindow.sent) == 1


def test_something_sent_between_two_forms_takes_a_place(profile):
    brokers = several(profile, "aaa", "bbb", "ccc")

    def another():
        events.append(profile.conn, "form_attempt")

    flow.run(profile, brokers, FakeWindow, limit=2, watch=Gap(another))
    assert len(FakeWindow.sent) == 1


class OffWhileFilling(Watch):
    """Autopilot is switched off after a form has been opened and before it goes."""

    def __init__(self, stuck):
        super().__init__()
        self.stuck, self.asked = stuck, 0

    def carry_on(self):
        self.asked += 1
        if self.asked == 2 and self.stuck:
            raise Stopped("let go of")
        return self.asked == 1


@pytest.mark.parametrize("stuck", [False, True])
def test_a_check_that_is_stopped_sends_nothing_more(profile, stuck):
    brokers = several(profile, "aaa", "bbb")
    closed = []

    class Closes(FakeWindow):
        def close(self):
            closed.append(self.url)
            super().close()

    watch = OffWhileFilling(stuck)
    if stuck:  # never taken for one company's bad page, which the check carries on after
        with pytest.raises(Stopped):
            flow.run(profile, brokers, Closes, limit=5, watch=watch)
    else:
        flow.run(profile, brokers, Closes, limit=5, watch=watch)
    assert len(FakeWindow.opened) == len(closed) == 1 and not FakeWindow.sent
    assert len(flow._due(profile, brokers, None)) == 2  # both are still to do
