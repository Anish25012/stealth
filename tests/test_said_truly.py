"""What Stealth says about a reply is so, and what it tells the person to do can be done."""

import json
from contextlib import nullcontext

import pytest
from typer.testing import CliRunner

from stealth.cases.state import Status, transition
from stealth.cycle import CycleReport
from stealth.devmail.servers import reply_to
from stealth.inbox.processor import InboxReport
from stealth_app import dashboard, tasks, views
from stealth_app.scheduler import summary_line
from stealth_cli import main
from tests.helpers import checked_by_gmail
from tests.test_email_notes import pages, text_of  # noqa: F401
from tests.test_lifecycle import START, at, go_to
from tests.test_verify_relay import read, world  # noqa: F401
from tests.test_waiting import CALL, DELETED, says, to_do

OPT_OUT = "You have been unsubscribed from our marketing emails."
NO_MORE = "You will no longer receive marketing from us."
OFF_THE_LIST = "We have removed you from our mailing list."
# Marketing again, with a word more, so it isn't said to be all there is in the reply.
AND_MORE = f"{OPT_OUT} Your account stays open."
REFUSED = "We are refusing your request because it is manifestly unfounded."
MORE_DETAILS = "Please provide more information so that we can locate your data."


def check(world, text):  # noqa: F811
    """A whole check, with this reply in the mailbox."""
    go_to(START)
    letter = world.sent_to("privacy@acme.example").data
    raw = reply_to(letter, "privacy@acme.example", text, day=at(START))
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    return world.cycle()


def in_one_line(report):
    return " ".join(dashboard._cycle_summary(report)), summary_line(report, 0)


# An opt-out isn't a deletion ------------------------------------------------------------------


@pytest.mark.parametrize("kept_by", ["this version", "0.5.0"])
@pytest.mark.parametrize("text", [OPT_OUT, NO_MORE, OFF_THE_LIST, AND_MORE])
def test_an_opt_out_is_never_called_a_deletion(world, pages, text, kept_by):  # noqa: F811
    world.profile.save_settings(autopilot=False)
    says(world, text, 1)
    conn = world.profile.conn
    if kept_by == "0.5.0":  # which didn't keep what kind of "removed" it was
        row = conn.execute("SELECT id, classification FROM message WHERE direction = 'in'")
        ((number, reading),) = row.fetchall()
        reading = {k: v for k, v in json.loads(reading).items() if k != "marketing_only"}
        conn.execute(
            "UPDATE message SET classification = ? WHERE id = ?", (json.dumps(reading), number)
        )
        conn.commit()
    task = to_do(world)["acme Ltd"]
    assert (task.group, task.button, task.post) == (tasks.DECISION, "Read the reply", {})
    only = "only " if kept_by == "this version" and text != AND_MORE else ""
    assert task.text.startswith(f"acme Ltd {only}says it has stopped marketing emails.")
    page = pages.get("/cases/acme")
    for shown in (" ".join(task.why), text_of(page)):
        assert "reading: they've stopped marketing emails." in shown
        assert "reading: they've deleted your data" not in shown
    assert "They haven't confirmed erasure." in text_of(page)
    assert " checked" not in page.text  # nothing is chosen for them


def test_a_deletion_is_still_one_click(world):  # noqa: F811
    world.profile.save_settings(autopilot=False)
    says(world, f"{DELETED} We keep a record of your request.", 1)
    task = to_do(world)["acme Ltd"]
    assert (task.group, task.button) == (tasks.QUICK, "Yes, that's right")
    assert task.text == "acme Ltd says it has deleted your data. Check that's right."


# A refusal isn't a missed deadline ------------------------------------------------------------


def test_a_refusal_is_said_to_be_one(world, pages):  # noqa: F811
    world.profile.save_settings(autopilot=False)
    says(world, REFUSED, 3)
    case = world.case()
    assert case.status is Status.REFUSED
    (row,) = [r for r in views.rows(world.profile) if r.case.id == case.id]
    assert (row.info.label, row.info.group) == ("Refused", "you")
    assert to_do(world)["acme Ltd"].text == "acme Ltd has refused. Decide whether to complain."
    page = text_of(pages.get("/cases/acme"))
    assert "Deadline passed" not in page and "Take it further" in page


# A reply that Autopilot answered --------------------------------------------------------------


def test_a_reply_autopilot_answered_isnt_said_to_be_waiting(world):  # noqa: F811
    report = check(world, MORE_DETAILS)
    assert report.followups == ["acme Ltd"] == report.inbox.replies
    assert "acme Ltd" not in to_do(world)
    now, tray = in_one_line(report)
    assert "Replies from" not in now and "to read" not in tray
    assert "Autopilot answered or chased: acme Ltd." in now
    assert "1 follow-up sent by Autopilot" in tray


def test_a_reply_nobody_answered_is_said_to_be_waiting(world):  # noqa: F811
    now, tray = in_one_line(check(world, CALL))
    assert "Replies from: acme Ltd. They're under Needs you." in now
    assert "1 new reply to read" in tray


def test_only_the_replies_still_waiting_are_named():
    inbox = InboxReport(replies=["acme Ltd", "beta Ltd"])
    now, tray = in_one_line(CycleReport(inbox=inbox, followups=["acme Ltd"]))
    assert "Replies from: beta Ltd. They're under Needs you." in now
    assert "1 new reply to read" in tray


# `stealth inbox`, for a reply that nothing was waiting for ------------------------------------


@pytest.mark.parametrize("settled", [True, False])
def test_the_command_line_says_to_confirm_only_what_can_be_confirmed(
    world,  # noqa: F811
    monkeypatch,
    settled,
):
    if settled:
        transition(world.profile.conn, world.case(), Status.REMOVED, reason="test")
    world.reply("acme", CALL)
    monkeypatch.setattr(main, "_profile", lambda *_a, **_k: nullcontext(world.profile))
    monkeypatch.setattr(main, "open_mail", lambda _p: (world.transport, world.mailbox))
    monkeypatch.setattr(main, "_brokers", lambda: world.brokers)
    said = " ".join(CliRunner().invoke(main.app, ["inbox"]).output.split())
    assert "Reply from acme Ltd: read it" in said
    assert ("then run `stealth confirm`" in said) is not settled
    assert ("in your mailbox. There's nothing to confirm." in said) is settled
    done = CliRunner().invoke(main.app, ["confirm", "acme", "removed"])
    assert (done.exit_code == 0) is not settled
