"""The update check's report: what the released version and the new one did differently can't be
missed, and stops a release that must change nothing. Made-up days, no Stealth involved."""

import copy
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "packaging/upgrade_check/compare.py"
TODAY, NAME = "2026-12-20", "Made-up Person"
LOUD = "THE TWO VERSIONS DID NOT DO THE SAME"


@pytest.fixture(scope="module")
def compare():
    spec = importlib.util.spec_from_file_location("upgrade_compare", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def case(broker, ref):
    return {
        "broker": broker, "contact": f"privacy@{broker}.test", "status": "sent", "round": 1,
        "complaint_on": None, "deadline_on": "2027-01-20", "next_action_on": "2027-01-20",
        "ref": ref, "events": [],
    }  # fmt: skip


def message(broker, ref, kind="request"):
    return {
        "broker": broker, "direction": "out", "kind": kind, "subject": f"My data [Ref {ref}]",
        "occurred_at": f"{TODAY}T09:00:00+00:00",
    }  # fmt: skip


def email(broker, ref):
    return {
        "person": NAME, "to": f"privacy@{broker}.test", "envelope_to": [f"privacy@{broker}.test"],
        "subject": f"My data [Ref {ref}]", "body": "Please delete my data.",
    }  # fmt: skip


@pytest.fixture
def days():
    """Two versions that spent the same day alike: each wrote to `alpha`."""
    settings = {
        "last_auto_run": TODAY, "last_auto_result": "1 letter sent.", "forms": "off",
    }  # fmt: skip
    before = {
        "name": NAME, "schema_as_left": 20, "schema_now": 20, "chain_ok": True, "messages": [],
        "settings": settings, "events_total": 0, "needs_you": [],
        "cases": [
            {**case("alpha", "STL-0000000A"), "status": "queued"}, case("relay", "STL-0000000B"),
        ],
    }  # fmt: skip
    # The link through another site is only looked for in a case that is waiting.
    before["cases"][1]["status"] = "replied"
    after = copy.deepcopy(before)
    after["cases"][0]["status"] = "sent"
    after["messages"] = [message("alpha", "STL-0000000A")]
    mail = [email("alpha", "STL-0000000A")]
    return {
        "seed.json": {
            "today": TODAY, "made_with": "1.0.0",
            "people": [{
                "id": "p1", "name": NAME, "roles": {"d1_relay": "relay"}, "first_day": "x",
                "months": 3, "address": "me@example.org",
            }],
        },
        "before.json": {"read_with": "1.0.0", "people": [before]},
        "restored.json": {"read_with": "1.0.0", "people": [copy.deepcopy(before)]},
        "after-old.json": {"read_with": "1.0.0", "people": [after]},
        "after-new.json": {"read_with": "1.0.1", "people": [copy.deepcopy(after)]},
        "old/sent.json": mail,
        "new/sent.json": copy.deepcopy(mail),
        "new/first.json": {"p1": 1},
    }  # fmt: skip


def run(compare, tmp_path, capsys, days, *, same):
    for name, data in days.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
    code = compare.main(tmp_path, ["1.0.0", "1.0.1"], same=same)
    said = capsys.readouterr().out
    return code, said


def new_day(days):
    return days["after-new.json"]["people"][0]


def another_email(days):
    new_day(days)["messages"].append(message("relay", "STL-0000000B", "chase"))
    days["new/sent.json"].append(email("relay", "STL-0000000B"))
    days["new/first.json"]["p1"] = 2


def one_email_fewer(days):
    new_day(days)["messages"].clear()
    days["new/sent.json"].clear()
    days["new/first.json"]["p1"] = 0


def other_words(days):
    days["new/sent.json"][0]["body"] = "Please delete nothing."


def another_status(days):
    new_day(days)["cases"][1]["status"] = "removed"


def another_deadline(days):
    new_day(days)["cases"][0]["deadline_on"] = "2027-02-20"


CHANGES = {
    another_email: f"{NAME}: only 1.0.1 sent relay an email (chase)",
    one_email_fewer: f"{NAME}: only 1.0.0 sent alpha an email (request)",
    other_words: f"{NAME}: what was sent to privacy@alpha.test isn't worded the same",
    another_status: f"{NAME}: relay was left with status replied or removed (1.0.0 or 1.0.1)",
    another_deadline: f"{NAME}: alpha was left with deadline_on 2027-01-20 or 2027-02-20",
}


def failures(said):
    return [line for line in said.splitlines() if line.startswith("  FAIL ")]


@pytest.mark.parametrize("change", list(CHANGES), ids=lambda change: change.__name__)
def test_a_difference_is_loud_and_fails_only_when_asked(compare, tmp_path, capsys, days, change):
    change(days)
    usual, said = run(compare, tmp_path, capsys, days, same=False)
    # Listed at the very end, after everything the new version sent.
    end = said[said.index(LOUD) :]
    assert f"!! {CHANGES[change]}" in end and "Every email" not in end
    strict, more = run(compare, tmp_path, capsys, days, same=True)
    assert strict == 1 and "in a release that must change nothing" in more
    assert failures(said) == failures(more)  # nothing else is judged another way
    assert "in a release that must change nothing" not in said
    assert usual == (1 if "FAILED:" in said else 0)


def test_the_same_day_twice_says_so(compare, tmp_path, capsys, days):
    # A request made that day has a reference of its own each time: no difference.
    days["new/sent.json"][0]["subject"] = "My data [Ref STL-FFFFFFFF]"
    for same in (False, True):
        _code, said = run(compare, tmp_path, capsys, days, same=same)
        assert LOUD not in said and "left every company the same" in said
        assert "in a release that must change nothing" not in said


def test_the_workflow_can_ask_for_it():
    script = (ROOT / "packaging/upgrade_check/run.ps1").read_text(encoding="utf-8")
    assert "$env:MUST_BE_THE_SAME -eq 'yes'" in script and "'--same'" in script
