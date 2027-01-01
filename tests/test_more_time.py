""" "I've confirmed it myself" gives the company 14 days before any formal complaint: only then
did it have a request it could act on. Made-up companies, no network."""

from dataclasses import replace
from datetime import date, timedelta
from html import unescape

import pytest

from stealth import cycle, rebuild
from stealth.cases import engine, waiting
from stealth.cases.state import Status, find_case, transition
from stealth.core import clock
from stealth.db import connection, events
from stealth.inbox import responses
from stealth.templates.render import format_date
from stealth_app import views
from tests.helpers import form_on
from tests.test_dashboard import app, client, demo, real  # noqa: F401
from tests.test_email_notes import pages, text_of  # noqa: F401
from tests.test_lifecycle import go_to
from tests.test_rebuild import BROKERS, FakeGmail, _at, letter, reply
from tests.test_verify_relay import ACME, CLICK, read, world  # noqa: F401
from tests.test_waiting import (  # noqa: F401
    GOT_IT,
    confirmed_myself,
    formco,
    link_left,
    says,
    to_do,
)

DAY = timedelta(days=1)
FORTNIGHT = timedelta(days=14)


def waiting_until_late(world, days=1):  # noqa: F811
    """A "click to confirm" email, still waiting `days` after the deadline."""
    link_left(world)
    due = world.case().deadline_on
    go_to(due + timedelta(days=days))
    world.cycle()
    return due


def complaints(world):  # noqa: F811
    return [e for e in _history(world) if e["payload"].get("after") == "complaint_sent"]


def _history(world):  # noqa: F811
    return events.for_case(world.profile.conn, world.case().id)


def _today(world):  # noqa: F811
    return views.today_for(world.profile)


@pytest.mark.parametrize("autopilot", [True, False])
def test_no_complaint_goes_until_14_days_after_the_person_confirmed(world, autopilot):  # noqa: F811
    world.profile.save_settings(autopilot=autopilot, auto_complaints=True)
    due = waiting_until_late(world)
    pressed = due + DAY
    after = confirmed_myself(world)
    assert (after.status, after.deadline_on) == (Status.SENT, due)
    assert after.reply_by == after.next_action_on == pressed + FORTNIGHT
    for day in (0, 1, 13, 14):
        go_to(pressed + timedelta(days=day))
        assert world.cycle().complaints == []
        assert cycle.complaints_awaiting_approval(world.profile) == []
    assert complaints(world) == []
    go_to(pressed + timedelta(days=15))
    assert world.cycle().complaints == ["acme Ltd"]


def test_when_complaints_wait_for_the_person_it_stops_being_due(world, pages):  # noqa: F811
    world.profile.save_settings(autopilot=False, auto_complaints=False)
    due = world.case().deadline_on
    go_to(due + DAY)
    assert world.cycle().complaints_waiting == ["acme Ltd"]
    assert "missed its deadline" in to_do(world)["acme Ltd"].text
    says(world, CLICK.format(ACME), (due + DAY - _start(world)).days)
    confirmed_myself(world)
    assert "acme Ltd" not in to_do(world)
    assert world.cycle().complaints_waiting == []
    page = pages.get("/cases/acme").text
    assert (
        "Send formal complaint" not in page
        and 'tone-problem">Late<' not in pages.get("/cases").text
    )
    with pytest.raises(engine.ComplaintNotDueError, match="too soon"):
        engine.send_complaint(world.profile, world.case(), None)
    go_to(due + DAY + FORTNIGHT + DAY)
    assert world.cycle().complaints_waiting == ["acme Ltd"]
    assert "missed its deadline" in to_do(world)["acme Ltd"].text


def _start(world):  # noqa: F811
    return world.case().last_request_on


def test_a_later_deadline_stands(world, pages):  # noqa: F811
    link_left(world)
    due = world.case().deadline_on
    after = confirmed_myself(world)
    assert after.reply_by == after.deadline_on == due and not after.has_more_time
    assert f"They must reply by {format_date(due)}." in text_of(pages.get("/cases/acme"))
    go_to(due + DAY)
    assert cycle.complaints_awaiting_approval(world.profile) == [world.case()]


def test_the_person_is_told_the_new_date_everywhere(world, pages):  # noqa: F811
    due = waiting_until_late(world)
    page = pages.get("/cases/acme").text
    data = {**form_on(page, "/cases/acme/outcome"), "outcome": "link_confirmed"}
    pages.post("/cases/acme/outcome", data=data, headers={"origin": "http://127.0.0.1:50127"})
    until = format_date(due + DAY + FORTNIGHT)
    page = text_of(pages.get("/cases/acme"))
    assert f"They must reply by {until}, 14 days after you confirmed your request." in page
    assert f"They have until {until} to reply." in page  # the history
    assert format_date(due) not in page
    listed = unescape(pages.get("/cases?show=progress").text)
    assert f"Reply due {until}" in listed


def test_a_second_press_for_the_same_email_adds_nothing(world):  # noqa: F811
    """A copy of it came to be waiting again: in a mailbox where Stealth opens nothing, say."""
    due = waiting_until_late(world)
    first = confirmed_myself(world).reply_by
    go_to(due + 5 * DAY)
    letter_ = world.sent_to("privacy@acme.example").data
    copy = _reply_to(letter_, CLICK.format(ACME) + "\n\nA reminder.", due + 5 * DAY)
    world.imap.add(copy)
    read(world)
    assert responses.link_to_confirm(world.profile, world.case()) is not None
    again = confirmed_myself(world)
    assert again.reply_by == first == due + DAY + FORTNIGHT
    said = [e["payload"] for e in _history(world) if e["type"] == waiting.LINK_CONFIRMED]
    assert [("until" in payload) for payload in said] == [True, False]


def _reply_to(sent, text, day):
    from stealth.devmail.servers import reply_to
    from tests.test_lifecycle import at

    return reply_to(sent, "privacy@acme.example", text, day=at(day))


def test_another_email_with_a_link_of_its_own_gives_no_second_14_days(world):  # noqa: F811
    due = waiting_until_late(world)
    until = confirmed_myself(world).reply_by
    link_left(world, (due + 10 * DAY - _start(world)).days, ACME + "&step=two")
    after = confirmed_myself(world)
    assert after.status is Status.SENT and after.reply_by == until == due + DAY + FORTNIGHT


def test_a_refusal_in_that_time_waits_for_it_too(world, pages):  # noqa: F811
    due = waiting_until_late(world)
    pressed = due + DAY
    confirmed_myself(world)
    says(world, "We refuse your request.", (pressed + DAY - _start(world)).days)
    if world.case().status is not Status.REFUSED:
        engine.confirm(world.profile, "acme", "refused")
    assert world.cycle().complaints == [] and "acme Ltd" not in to_do(world)
    page = text_of(pages.get("/cases/acme"))
    assert f"A formal complaint can go after {format_date(pressed + FORTNIGHT)}" in page
    go_to(pressed + FORTNIGHT + DAY)
    assert world.cycle().complaints == ["acme Ltd"]


def test_the_step_after_a_complaint_isnt_delayed(world):  # noqa: F811
    """The complaint had gone when the email with the link came."""
    world.profile.save_settings(auto_complaints=True)
    due = world.case().deadline_on
    go_to(due + DAY)
    assert world.cycle().complaints == ["acme Ltd"]
    ready = world.case().next_action_on
    says(world, CLICK.format(ACME), (ready - 2 * DAY - _start(world)).days)
    if world.case().status is Status.COMPLAINT_SENT:
        pytest.fail("the email should wait for the person")
    after = confirmed_myself(world)
    assert after.status is Status.COMPLAINT_SENT
    assert (after.more_time_until, after.next_action_on) == (None, ready)
    go_to(ready)
    assert world.cycle().ico_ready == ["acme Ltd"]


def test_a_repeat_request_isnt_delayed_and_starts_afresh(world):  # noqa: F811
    waiting_until_late(world)
    confirmed_myself(world)
    settled = engine.confirm(world.profile, "acme", "removed")
    assert settled.next_action_on < _today(world) + timedelta(days=90)
    go_to(settled.next_action_on)
    assert "acme Ltd" in world.cycle().resends
    world.cycle()
    now = world.case()
    assert (now.status, now.round, now.more_time_until) == (Status.SENT, 2, None)
    assert now.reply_by == now.deadline_on


def test_an_extension_never_shortens_it(world):  # noqa: F811
    due = waiting_until_late(world, days=70)
    until = confirmed_myself(world).reply_by
    after = engine.confirm(world.profile, "acme", "extended")
    assert due < after.deadline_on < until == after.reply_by
    go_to(until)
    assert cycle.complaints_awaiting_approval(world.profile) == []


def test_a_chase_in_that_time_gives_the_new_date(world):  # noqa: F811
    due = waiting_until_late(world)
    confirmed_myself(world)
    case = transition(world.profile.conn, world.case(), Status.REPLIED, reason="test")
    body = responses.response_message(world.profile, case, "chase").get_content()
    assert f"please reply by {format_date(due + DAY + FORTNIGHT)}" in " ".join(body.split())
    assert "has not changed" not in body


def test_a_web_form_company_gets_it_too(formco):  # noqa: F811
    """Its clock started when the form was sent, on the day its link was used."""
    case = find_case(formco.profile.conn, "formco")
    assert case.more_time_until == case.last_request_on + FORTNIGHT < case.deadline_on


def test_the_history_alone_gives_the_date(world):  # noqa: F811
    waiting_until_late(world)
    until = confirmed_myself(world).more_time_until
    (said,) = [e for e in _history(world) if e["type"] == waiting.LINK_CONFIRMED]
    assert date.fromisoformat(said["payload"]["until"]) == until
    assert events.verify_chain(world.profile.conn)


def test_after_a_rebuild_the_email_waits_again_and_no_complaint_goes(profile):
    """The person's press isn't in Gmail, so a rebuilt case asks again, and complains about
    nothing until they have answered and 14 days have passed."""
    ask = CLICK.format("https://acme.example/verify?secret=abc")
    gmail = FakeGmail(
        [letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1))],
        [reply("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 3), ask)],
    )
    rebuild.rebuild(profile, gmail, BROKERS)
    clock.set_time(_at(2026, 12, 6))
    case = find_case(profile.conn, "acme")
    assert case.status is Status.REPLIED and case.deadline_on < date(2026, 12, 6)
    profile.save_settings(auto_complaints=True)
    assert cycle.complaints_awaiting_approval(profile) == []
    after = engine.confirm(profile, "acme", "link_confirmed")
    assert (after.status, after.reply_by) == (Status.SENT, date(2026, 12, 20))
    clock.set_time(_at(2026, 12, 20))
    assert cycle.complaints_awaiting_approval(profile) == []
    clock.set_time(_at(2026, 12, 21))
    assert [c.broker_id for c in cycle.complaints_awaiting_approval(profile)] == ["acme"]


def test_a_profile_from_0_5_2_is_brought_up_to_date(store, monkeypatch):
    migrations = connection.available_migrations()
    with monkeypatch.context() as patch:
        patch.setattr(
            connection, "available_migrations", lambda: [m for m in migrations if m[0] < 17]
        )
        store.create()
        with store.open() as old:
            old.conn.execute(
                "INSERT INTO cases (broker_id, broker_name, broker_domain, category, method, "
                "contact, tier, template, ref, status, round, deadline_on, created_at) VALUES "
                "('acme', 'acme Ltd', 'acme.example', 'other', 'email', 'privacy@acme.example', "
                "'core', 'erasure', 'STL-0000AAAA', 'sent', 1, '2026-02-15', '2026-01-15')"
            )
    with store.open() as profile:
        case = find_case(profile.conn, "acme")
        assert case.more_time_until is None and case.reply_by == date(2026, 2, 15)
        assert not replace(case, more_time_until=date(2026, 2, 1)).has_more_time
