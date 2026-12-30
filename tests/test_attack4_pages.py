"""Attack on answers from old pages. Made-up companies, mail servers on this computer."""

from datetime import timedelta

import pytest

pytest.importorskip("fastapi")

from stealth.cases import engine
from stealth.cases.state import Status
from tests.helpers import form_on
from tests.test_dashboard import app, client, demo, real  # noqa: F401
from tests.test_email_notes import pages  # noqa: F401
from tests.test_lifecycle import go_to
from tests.test_old_pages import ID, VAGUE, reads, send, world  # noqa: F401

ACK = "Thank you. We have received your request and will respond within one month."
DAY = timedelta(days=1)


@pytest.mark.parametrize("state", ["sent", "replied", "refused", "id_requested", "extended"])
def test_an_acknowledgement_in_between_does_not_refuse_the_answer(world, pages, state):  # noqa: F811
    """Nothing the page asks has changed: the acknowledgement is only filed."""
    if state != "sent":
        reads(world, ID if state == "id_requested" else VAGUE)
    if state not in ("sent", "replied") and world.case().status.value != state:
        engine.confirm(world.profile, "acme", state)
    action = "/cases/acme/outcome"
    old = form_on(pages.get("/cases/acme").text, action)
    was = world.case().status
    reads(world, ACK, day=4)
    assert world.case().status is was  # filed, and nothing to read
    sent = send(pages, action, {**old, "outcome": "removed"})
    assert "changed" not in sent.headers["location"]
    assert world.case().status is Status.REMOVED


def test_an_old_complaint_page_does_not_complain_to_a_company_that_has_replied(
    world,  # noqa: F811
    pages,  # noqa: F811
):
    """The page said they hadn't answered. They have since, and the page as it is now offers no
    complaint: only the reply to read."""
    go_to(world.case().deadline_on + DAY)
    world.cycle()
    action = "/cases/acme/complain"
    old = form_on(pages.get("/cases/acme").text, action)
    days = (world.case().deadline_on + 2 * DAY - world.case().last_request_on).days
    reads(world, VAGUE, day=days)
    assert world.case().status in (Status.REPLIED, Status.NEEDS_YOU)
    assert f'action="{action}"' not in pages.get("/cases/acme").text
    before = len(world.smtp.delivered)
    sent = send(pages, action, old)
    if "/jobs/" in sent.headers["location"]:
        pages.app.state.dashboard.jobs.wait(sent.headers["location"].rsplit("/", 1)[-1])
    letters = [d.data.decode() for d in world.smtp.delivered[before:]]
    assert letters == [] and world.case().status is not Status.COMPLAINT_SENT
