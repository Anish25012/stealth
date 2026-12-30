"""A tick taken off a letter stays off until the person puts it back, what switching Autopilot on
or off says about the letters that were waiting, and what an empty approve page says."""

import html
import re
from datetime import timedelta

import pytest
import sqlcipher3

pytest.importorskip("fastapi")

from stealth import autopilot, cycle
from stealth.cases import engine
from stealth.cases.state import Status, find_case, transition
from stealth.core import clock
from stealth.templates.render import format_date
from tests.test_busy import NOON, world  # noqa: F401
from tests.test_dashboard import wait_for_job


def words(response):
    return " ".join(re.sub(r"<[^>]+>", " ", html.unescape(response.text)).split())


def ticked(world):  # noqa: F811
    page = world.client.get("/approve").text
    boxes = re.findall(r'name="broker" value="(\w+)"( checked)?>', page)
    return {broker: bool(tick) for broker, tick in boxes}


def hold(world, broker, held=True):  # noqa: F811
    with world.store.open(world.id) as profile:
        engine.hold_back(profile, broker, held)


def after(world, answer):  # noqa: F811
    """The page a form's answer leads to, as words."""
    return words(world.client.get(answer.headers["location"].split("#")[0]))


# The tick ---------------------------------------------------------------------------------------


def test_a_tick_taken_off_is_kept_until_it_is_put_back(world):  # noqa: F811
    assert ticked(world) == {"acme": True, "bolt": True, "crane": True, "delta": True}
    assert world.post("/approve/hold", broker="acme", held="yes").status_code == 204
    assert world.settings().held_back == ["acme"]
    assert ticked(world) == {"acme": False, "bolt": True, "crane": True, "delta": True}
    # Said twice, it is held once.
    assert world.post("/approve/hold", broker="acme", held="yes").status_code == 204
    assert world.settings().held_back == ["acme"]
    assert world.post("/approve/hold", broker="acme", held="no").status_code == 204
    assert world.settings().held_back == []
    assert ticked(world)["acme"] is True


def test_only_a_letter_that_is_waiting_can_be_held(world):  # noqa: F811
    assert world.post("/approve/hold", broker="nobody", held="yes").status_code == 204
    assert world.post("/approve/hold", broker="formco", held="yes").status_code == 204
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])
    assert world.post("/approve/hold", broker="acme", held="yes").status_code == 204
    assert world.settings().held_back == []


def test_a_tick_is_changed_only_from_the_persons_own_page(world):  # noqa: F811
    answer = world.client.post("/approve/hold", data={"broker": "acme", "held": "yes"})
    assert answer.status_code in (400, 403)
    assert world.settings().held_back == []


def test_a_pages_change_that_arrives_late_or_twice_is_dropped(world):  # noqa: F811
    def tick(broker, held, page, n):
        return world.post("/approve/hold", broker=broker, held=held, page=page, n=str(n))

    tick("acme", "yes", "one", 5)
    tick("acme", "no", "one", 3)  # from before, held up on its way
    assert world.settings().held_back == ["acme"]
    tick("bolt", "yes", "one", 1)  # another company's own count
    assert world.settings().held_back == ["acme", "bolt"]
    tick("acme", "no", "one", 6)
    assert world.settings().held_back == ["bolt"]
    # Another window counts for itself: its first change isn't older than this one's sixth.
    tick("acme", "yes", "two", 1)
    assert world.settings().held_back == ["bolt", "acme"]
    tick("acme", "no", "one", 6)  # the same change again, as a page sends it on its way out
    assert world.settings().held_back == ["bolt", "acme"]
    tick("acme", "no", "one", 7)
    assert world.settings().held_back == ["bolt"]


def test_only_pages_long_closed_are_forgotten(world):  # noqa: F811
    ticks = world.client.app.state.dashboard.ticks
    world.post("/approve/hold", broker="acme", held="yes", page="open", n="4")
    for number in range(5000):
        ticks[("someone", f"closed-{number}", "acme")] = 1
    world.post("/approve/hold", broker="acme", held="yes", page="open", n="5")  # still in use
    world.post("/approve/hold", broker="bolt", held="yes", page="new", n="1")
    assert len(ticks) == 5000 and [key for key in ticks if key[1] == "open"]
    world.post("/approve/hold", broker="acme", held="no", page="open", n="3")  # from long before
    assert world.settings().held_back == ["acme", "bolt"]


def test_a_change_that_couldnt_be_saved_can_be_sent_again(world, monkeypatch):  # noqa: F811
    def busy(*_args, **_kwargs):
        raise sqlcipher3.OperationalError("database is locked")

    with monkeypatch.context() as patched:
        patched.setattr(engine, "hold_back", busy)
        answer = world.post("/approve/hold", broker="acme", held="yes", page="one", n="1")
        assert answer.status_code == 409
    assert world.settings().held_back == []
    answer = world.post("/approve/hold", broker="acme", held="yes", page="one", n="1")
    assert answer.status_code == 204
    assert world.settings().held_back == ["acme"]


def test_nothing_approves_a_letter_the_person_unticked(world):  # noqa: F811
    hold(world, "acme")
    with world.store.open(world.id) as profile:
        approved = engine.approve(profile, ["acme", "bolt"])
        assert [case.broker_id for case in approved] == ["bolt"]
        assert profile.settings().held_back == ["acme"]
        # The command line's live send, which is the person's OK for every letter that waits.
        transport, _mailbox = world.ws.mail(profile)
        engine.send_requests(
            profile, world.ws.brokers(), transport, sleep=lambda _s: None, hold_for_approval=False
        )
    assert sorted(world.sent_to()) == ["bolt", "crane", "delta"]
    assert world.statuses()["acme"] is Status.DRAFT
    assert world.settings().held_back == ["acme"]


def test_a_page_opened_before_the_tick_came_off_cant_send_that_letter(world):  # noqa: F811
    """Two windows on the letters: one unticks acme, the other still shows it ticked."""
    hold(world, "acme")
    _job, page = wait_for_job(world.client, world.post("/approve", broker=["acme", "bolt"]))
    assert world.sent_to() == ["bolt"]
    assert world.statuses()["acme"] is Status.DRAFT and world.settings().held_back == ["acme"]
    said = "The letter to acme Ltd wasn't sent, because it was unticked. To send it, tick it and"
    assert said in words(page)
    assert "Sending 1 approved letter" in words(page)
    answer = world.post("/approve", broker="acme")  # that letter alone: nothing to send
    assert answer.headers["location"] == "/approve?gone=acme"
    assert said in after(world, answer)
    assert world.sent_to() == ["bolt"] and ticked(world)["acme"] is False


def test_only_the_tick_itself_lets_an_unticked_letter_go(world):  # noqa: F811
    """A page that showed acme unticked, where it was ticked again and then unticked in another
    window, sends nothing to acme: the button says what was ticked there, which may be old."""
    hold(world, "acme")
    assert 'name="held"' not in world.client.get("/approve").text
    world.post("/approve/hold", broker="acme", held="no", page="one", n="1")  # ticked here
    world.post("/approve/hold", broker="acme", held="yes", page="two", n="1")  # unticked there
    wait_for_job(world.client, world.post("/approve", broker=["acme", "bolt"], held="acme"))
    assert world.sent_to() == ["bolt"]
    assert world.statuses()["acme"] is Status.DRAFT and world.settings().held_back == ["acme"]
    world.post("/approve/hold", broker="acme", held="no", page="two", n="2")
    wait_for_job(world.client, world.post("/approve", broker="acme"))
    assert sorted(world.sent_to()) == ["acme", "bolt"]
    assert world.settings().held_back == []


def test_a_tick_taken_off_as_letters_are_let_go_still_counts(world):  # noqa: F811
    """The command line approves every letter that waits. One unticked in the app after it has
    started, and before its turn, is left."""

    def one_by_one():
        yield from ("acme", "bolt", "crane")
        hold(world, "delta")  # in the app, between two letters
        yield "delta"

    with world.store.open(world.id) as profile:
        approved = engine.approve(profile, one_by_one(), actor="stealth")
    assert [case.broker_id for case in approved] == ["acme", "bolt", "crane"]
    assert world.statuses()["delta"] is Status.DRAFT


def test_autopilot_goes_by_the_ticks_as_they_are_when_it_chooses(world, monkeypatch):  # noqa: F811
    """With room for one letter, and the first one unticked just as the check starts, the next
    one goes: the unticked letter doesn't take the day's place and leave it empty."""
    world.save(autopilot=True, daily_send_limit=1)
    real = cycle.jurisdiction_of

    def and_meanwhile(profile):  # after the check has read the settings, before it chooses
        hold(world, "acme")
        return real(profile)

    monkeypatch.setattr(cycle, "jurisdiction_of", and_meanwhile)
    with world.store.open(world.id) as profile:
        batch = cycle._autopilot_batch(profile, world.ws.brokers(), lambda _case: False)
    assert [case.broker_id for case in batch] == ["bolt"]
    assert world.statuses()["acme"] is Status.DRAFT
    assert world.statuses()["bolt"] is Status.QUEUED


def test_a_new_letter_to_a_company_starts_ticked(world):  # noqa: F811
    """However the letter that was unticked went or was dropped, the tick isn't carried over."""
    for broker in ("acme", "bolt"):
        hold(world, broker)
    with world.store.open(world.id) as profile:
        conn = profile.conn
        engine.skip(profile, "acme")
        assert profile.settings().held_back == ["acme", "bolt"]  # about a letter that is no more
        transition(conn, find_case(conn, "acme"), Status.DRAFT)  # written to after all
        assert profile.settings().held_back == ["bolt"]
        # As a rebuild from the mailbox moves a draft on, and Autopilot going off moves it back.
        transition(conn, find_case(conn, "bolt"), Status.QUEUED)
        transition(conn, find_case(conn, "bolt"), Status.DRAFT)
        assert profile.settings().held_back == []
    assert ticked(world) == {"acme": True, "bolt": True, "crane": True, "delta": True}


def test_autopilot_leaves_an_unticked_letter_alone(world):  # noqa: F811
    hold(world, "acme")
    world.save(autopilot=True)
    world.check()
    world.finish()
    assert sorted(world.sent_to()) == ["bolt", "crane", "delta"]
    assert world.statuses()["acme"] is Status.DRAFT
    assert ticked(world) == {"acme": False}  # still there, for the person
    page = words(world.client.get("/approve"))
    assert "Stealth has written 1 letter." in page and "No letters are waiting" not in page
    world.post("/approve/hold", broker="acme", held="no")  # ticked again: Autopilot's from now on
    clock.set_time(NOON + timedelta(days=1))
    world.check()
    world.finish()
    assert sorted(world.sent_to()) == ["acme", "bolt", "crane", "delta"]
    assert world.settings().held_back == []


# Switching Autopilot on ---------------------------------------------------------------------------


def test_switching_on_says_how_many_letters_go_and_from_when(world):  # noqa: F811
    hold(world, "acme")
    answer = world.post("/settings/autopilot", autopilot="yes", autopilot_from="2026-12-01")
    assert "autopilot=on" in answer.headers["location"]
    assert (
        "Autopilot is on. 3 letters that were waiting for your OK now go by themselves, from "
        "1 December 2026, within your daily limit. 1 letter still waits for your OK."
    ) in after(world, answer)
    # Saved again while it is on: nothing has changed, so nothing is said.
    again = world.post("/settings/autopilot", autopilot="yes", autopilot_from="2026-12-01")
    assert "autopilot=on" not in again.headers["location"]
    assert "now go by themselves" not in after(world, again)


def test_switching_on_with_no_start_date_names_the_next_check(world):  # noqa: F811
    with world.store.open(world.id) as profile:
        for broker in ("bolt", "crane", "delta"):
            engine.skip(profile, broker)
    answer = world.post("/autopilot/choose", autopilot="yes")
    assert answer.headers["location"] == "/?autopilot=on"
    today = format_date(clock.now().astimezone().date())
    assert (
        "Autopilot is on. 1 letter that was waiting for your OK now goes by itself, from the next "
        f"daily check, on {today}, or sooner if you press Check now, within your daily limit."
    ) in after(world, answer)
    world.save(autopilot=False, last_auto_run=clock.now().isoformat())  # today's check has run
    answer = world.post("/autopilot/choose", autopilot="yes")
    tomorrow = format_date(clock.now().astimezone().date() + timedelta(days=1))
    assert f"from the next daily check, on {tomorrow}, or sooner" in after(world, answer)
    world.save(autopilot=False, auto_run=False)  # Stealth doesn't check by itself
    answer = world.post("/autopilot/choose", autopilot="yes")
    assert "now goes by itself, the next time you press Check now, within" in after(world, answer)


def test_a_start_date_still_to_come_is_never_said_to_be_sooner(world):  # noqa: F811
    world.save(last_auto_run=clock.now().isoformat())  # today's check has run: the next is tomorrow
    tomorrow = clock.now().astimezone().date() + timedelta(days=1)
    answer = world.post("/settings/autopilot", autopilot="yes", autopilot_from=tomorrow.isoformat())
    said = after(world, answer)
    assert f"now go by themselves, from {format_date(tomorrow)}, within your daily" in said
    assert "sooner" not in said
    world.save(autopilot=False, auto_run=False)
    answer = world.post("/settings/autopilot", autopilot="yes", autopilot_from=tomorrow.isoformat())
    assert (
        f"the next time you press Check now, on or after {format_date(tomorrow)}, within"
    ) in after(world, answer)


def test_an_old_address_doesnt_say_how_autopilot_was(world):  # noqa: F811
    on = world.post("/settings/autopilot", autopilot="yes").headers["location"].split("#")[0]
    assert "Autopilot is on. 4 letters" in words(world.client.get(on))
    off = world.post("/settings/autopilot").headers["location"].split("#")[0]
    assert "Autopilot is off. 4 letters are back" in words(world.client.get(off))
    assert "now go by themselves" not in words(world.client.get(on))  # opened again, now it's off
    world.post("/settings/autopilot", autopilot="yes")
    assert "back to waiting" not in words(world.client.get(off))


def test_switching_on_with_nothing_for_autopilot_says_nothing(world):  # noqa: F811
    for broker in ("acme", "bolt", "crane", "delta"):
        hold(world, broker)
    answer = world.post("/autopilot/choose", autopilot="yes")
    assert answer.headers["location"] == "/"
    assert world.settings().autopilot is True
    assert ticked(world) == {"acme": False, "bolt": False, "crane": False, "delta": False}


# Switching Autopilot off --------------------------------------------------------------------------


def test_switching_off_says_how_many_letters_wait_for_an_ok_again(world):  # noqa: F811
    world.save(autopilot=True)
    assert "No letters are waiting" in words(world.client.get("/approve"))
    answer = world.post("/settings/autopilot")
    assert "Autopilot is off. 4 letters are back to waiting for your OK." in after(world, answer)
    assert ticked(world) == {"acme": True, "bolt": True, "crane": True, "delta": True}


def test_switching_off_counts_what_autopilot_had_lined_up_and_what_was_approved(world):  # noqa: F811
    world.save(autopilot=True)
    hold(world, "delta")  # waiting for the person all along: not "back"
    with world.store.open(world.id) as profile:
        engine.approve(profile, ["acme"])  # the person's own OK: it still goes
        engine.approve(profile, ["bolt"], actor=autopilot.ACTOR, reason="Autopilot")
    answer = world.post("/settings/autopilot")
    assert (
        "Autopilot is off. 2 letters are back to waiting for your OK. 1 email you approved "
        "yourself is still waiting, to go from the next check, within your daily limit."
    ) in after(world, answer)
    statuses = world.statuses()
    assert statuses["acme"] is Status.QUEUED and statuses["bolt"] is Status.DRAFT
    world.check()
    world.finish()
    assert world.sent_to() == ["acme"]


def test_switching_off_with_one_letter_and_from_the_dashboard(world):  # noqa: F811
    with world.store.open(world.id) as profile:
        for broker in ("bolt", "crane", "delta"):
            engine.skip(profile, broker)
    world.save(autopilot=True, autopilot_explained=False)
    answer = world.post("/autopilot/choose", autopilot="no")
    assert answer.headers["location"] == "/?autopilot=off"
    assert "Autopilot is off. 1 letter is back to waiting for your OK." in after(world, answer)


def test_switching_off_when_it_was_off_says_nothing(world):  # noqa: F811
    answer = world.post("/settings/autopilot")
    assert "autopilot=" not in answer.headers["location"]
    assert "back to waiting" not in after(world, answer)


# The empty approve page ---------------------------------------------------------------------------


def test_an_empty_approve_page_on_autopilot_doesnt_promise_letters(world):  # noqa: F811
    world.save(autopilot=True, autopilot_from="2026-11-10")
    page = words(world.client.get("/approve?start=1"))
    assert "No letters are waiting. Autopilot sends first letters to the companies on your" in page
    assert (
        "Autopilot sends your first 4 letters by itself, from 10 November 2026, within your daily "
        "limit. They don't need your OK."
    ) in page
    assert "Only a letter that needs your OK appears here. Autopilot sends the others" in page
    assert "they'll appear here first" not in page
    assert "will write your first letters" not in page


def test_an_empty_approve_page_with_autopilot_off_is_as_it_was(world):  # noqa: F811
    with world.store.open(world.id) as profile:
        for broker in ("acme", "bolt", "crane", "delta"):
            engine.skip(profile, broker)
    page = words(world.client.get("/approve"))
    assert "Nothing is ever sent without your OK." in page
    assert "When Stealth has new letters ready, they'll appear here first." in page
