"""Attack on the 14 days after "I've confirmed it myself". Made-up companies, no network."""

from datetime import timedelta

import pytest

from stealth.cases import engine
from stealth.cases.state import Status
from stealth.inbox import reread
from stealth.templates.render import format_date
from tests.test_dashboard import app, client, demo, real  # noqa: F401
from tests.test_email_notes import pages  # noqa: F401
from tests.test_lifecycle import go_to
from tests.test_more_time import FORTNIGHT, _start, complaints, waiting_until_late
from tests.test_verify_relay import ACME, CLICK, world  # noqa: F401
from tests.test_waiting import GOT_IT, confirmed_myself, link_left, says

DAY = timedelta(days=1)
REFUSAL = "We are refusing your request because it is manifestly unfounded."


def inside(world, until):  # noqa: F811
    world.profile.save_settings(autopilot=True, auto_complaints=True)
    for day in range(14, -1, -1):
        go_to(until - timedelta(days=day))
        assert world.cycle().complaints == []
    assert complaints(world) == []


@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("text", [REFUSAL, GOT_IT, "Can you call us?"])
def test_no_complaint_inside_it_whatever_arrives(world, text, early):  # noqa: F811
    if early:
        link_left(world, day=2)
    else:
        waiting_until_late(world)
    until = confirmed_myself(world).more_time_until
    says(world, text, (until - FORTNIGHT + DAY - _start(world)).days)
    reread.reread(world.profile, live=True)
    inside(world, until)
    assert world.case().status is not Status.COMPLAINT_SENT


def test_the_old_complaint_button_sends_nothing_inside_it(world, pages):  # noqa: F811
    from tests.helpers import form_on

    world.profile.save_settings(autopilot=False, auto_complaints=False)
    due = world.case().deadline_on
    go_to(due + DAY)
    world.cycle()
    old = form_on(pages.get("/cases/acme").text, "/cases/acme/complain")
    says(world, CLICK.format(ACME), (due + DAY - _start(world)).days)
    confirmed_myself(world)
    sent = pages.post("/cases/acme/complain", data=old, headers={"origin": str(pages.base_url)})
    if "/jobs/" in sent.headers["location"]:  # else it is sent back to the company's page
        pages.app.state.dashboard.jobs.wait(sent.headers["location"].rsplit("/", 1)[-1])
    assert complaints(world) == []


def test_it_ends(world):  # noqa: F811
    waiting_until_late(world)
    until = confirmed_myself(world).more_time_until
    world.profile.save_settings(autopilot=True)
    go_to(until + DAY)
    assert world.cycle().complaints == ["acme Ltd"]


def test_the_ico_draft_gives_the_date_the_company_was_given(world):  # noqa: F811
    """The company had until the later date, and complaints were held for it; the letter to the
    regulator says "by" the earlier one and doesn't mention the other."""
    waiting_until_late(world)
    until = confirmed_myself(world).more_time_until
    world.profile.save_settings(autopilot=True)
    go_to(until + DAY)
    world.cycle()
    go_to(world.case().next_action_on)
    assert world.cycle().ico_ready == ["acme Ltd"]
    text = engine.draft_ico_complaint(world.profile, "acme").read_text("utf-8")
    assert format_date(until) in " ".join(text.split())
