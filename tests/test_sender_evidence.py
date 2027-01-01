"""What an email has to show before Stealth acts on it by itself, and what quoting a reference is
worth. Made-up companies, no network."""

import contextlib
import json
from datetime import timedelta

import pytest

from stealth import followups, unsure
from stealth.cases import waiting
from stealth.cases.state import Status
from stealth.core.errors import MayHaveGoneError
from stealth.devmail.servers import LocalImap, LocalSmtp, bounce_of, reply_to
from stealth.inbox import sender
from stealth.inbox.processor import process_inbox
from stealth_app import tasks
from tests.helpers import checked_by_gmail, read_with_gmail
from tests.test_bounces import NEW, classic, forge
from tests.test_followups import VERIFY_IDENTITY
from tests.test_lifecycle import START, at, go_to
from tests.test_reply_types import COMPANY, Site, make_world, privacy_page

DELETED = "We have deleted all of your personal data."
REFUSED = "We are refusing your request because it is manifestly unfounded."
LATER = START + timedelta(days=5)


@pytest.fixture
def world(profile):
    """An ordinary mailbox, whose provider's checks can't be relied on."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        yield make_world(profile, smtp, imap, site=Site(privacy_page(NEW)))


@pytest.fixture
def gmail(world):
    read_with_gmail(world.profile)
    return world


def stored(world):
    rows = world.profile.conn.execute(
        "SELECT id, classification FROM message WHERE kind = 'reply' ORDER BY id"
    ).fetchall()
    return [(row["id"], json.loads(row["classification"])) for row in rows]


def as_kept_by_0_5_0(world):
    """What version 0.5.0 kept with a reply: that it answers our letter, and no more."""
    for number, data in stored(world):
        for later in ("sender", "addressed", "earlier", "tied", "latest"):
            data.pop(later, None)
        world.profile.conn.execute(
            "UPDATE message SET classification = ? WHERE id = ?", (json.dumps(data), number)
        )


def says(world, text, *, to=None, result=None, day=LATER, quote_only=False, subject=None):
    """A reply on our letter's thread, or only quoting its reference."""
    raw = reply_to(world.sent_to(world.case().contact).data, COMPANY, text, day=at(day))
    head, _, body = raw.partition(b"\r\n\r\n") if b"\r\n\r\n" in raw else raw.partition(b"\n\n")
    lines = head.replace(b"\r\n", b"\n").split(b"\n")
    if to:
        lines = [b"To: " + to.encode() if x.lower().startswith(b"to:") else x for x in lines]
    if quote_only:
        lines = [x for x in lines if not x.lower().startswith((b"in-reply-to:", b"references:"))]
    raw = b"\r\n".join(lines) + b"\r\n\r\n" + body
    world.imap.add(checked_by_gmail(raw, "acme.example", result) if result else raw)
    go_to(day)


# A reply kept before Stealth kept who sent it (C1) -------------------------------------------


def test_missing_evidence_is_no_evidence():
    old = sender.Origin.of({"kind": "id_requested", "proven": True, "trusted": True})
    assert not old.counts and not old.addressed and old.warning


@pytest.mark.parametrize(
    ("to", "result", "sent"),
    [
        (None, "pass", ["acme Ltd"]),  # as new mail would be
        (None, None, []),  # Gmail says nothing about it
        (None, "fail", []),
        ("somebody@else.example", "pass", []),
    ],
)
def test_an_old_reply_is_checked_like_a_new_one_before_it_is_answered(gmail, to, result, sent):
    says(gmail, VERIFY_IDENTITY, to=to, result=result)
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    as_kept_by_0_5_0(gmail)
    gmail.profile.conn.execute("UPDATE cases SET status = 'id_requested'")
    assert followups.due(gmail.profile) == []  # not on what is missing
    assert gmail.cycle().followups == sent
    ((_id, data),) = stored(gmail)
    assert data["sender"]  # and it's looked at once


def test_an_old_reply_whose_file_is_gone_is_the_persons(gmail):
    says(gmail, VERIFY_IDENTITY, result="pass")
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    as_kept_by_0_5_0(gmail)
    row = gmail.profile.conn.execute("SELECT path FROM message WHERE kind = 'reply'").fetchone()
    (gmail.profile.folder / row["path"]).unlink()
    assert gmail.cycle().followups == [] and gmail.cycle().followups == []
    ((_id, data),) = stored(gmail)
    assert data["sender"] == sender.UNCONFIRMED


# An ordinary mailbox (C2) ----------------------------------------------------------------------


@pytest.mark.parametrize("quote_only", [False, True])
@pytest.mark.parametrize("text", [DELETED, REFUSED, VERIFY_IDENTITY])
def test_nothing_follows_from_an_email_to_somebody_else(world, text, quote_only):
    says(world, text, to="somebody@else.example", quote_only=quote_only)
    report = world.cycle()
    assert world.case().status is Status.REPLIED
    assert not (report.followups or report.complaints or report.inbox.resolved)
    assert len(world.bodies_to(COMPANY)) == 1
    ((_id, data),) = stored(world)
    assert sender.Origin.of(data).warning == "This email wasn't addressed to you."


def test_one_to_the_person_still_counts_there(world):
    says(world, DELETED, quote_only=True)
    world.cycle()
    assert world.case().status is Status.REMOVED


# What quoting a reference is worth (C3) -----------------------------------------------------------


def test_a_bounce_that_failed_its_checks_is_put_to_the_person(gmail):
    letter = gmail.sent_to(COMPANY).data.decode().replace("\r\n", "\n")
    raw = classic(COMPANY, letter).replace("\n", "\r\n").encode()
    gmail.imap.add(checked_by_gmail(raw, "mx.example.test", "fail"))
    report = gmail.cycle()
    assert report.inbox.bounces == [] and report.inbox.doubtful == ["acme Ltd"]
    assert gmail.case().status is Status.SENT and gmail.bodies_to(NEW) == []


@pytest.fixture
def in_doubt(profile, monkeypatch):
    """The first letter may or may not have gone."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = make_world(profile, smtp, imap, site=Site({}), write=False)
        read_with_gmail(profile)
        real = w.transport.send

        def drops(message, *args, **kwargs):
            real(message, *args, **kwargs)
            raise MayHaveGoneError("dropped")

        monkeypatch.setattr(w.transport, "send", drops)
        with contextlib.suppress(MayHaveGoneError):
            w.cycle()
        monkeypatch.setattr(w.transport, "send", real)
        go_to(LATER)
        assert len(unsure.every(profile)) == 1
        yield w


@pytest.mark.parametrize("quote_only", [False, True])
@pytest.mark.parametrize(("result", "went"), [("pass", True), ("fail", False)])
def test_an_email_that_failed_its_checks_does_not_show_that_ours_went(
    in_doubt, quote_only, result, went
):
    says(in_doubt, "Can you call us?", result=result, quote_only=quote_only)
    process_inbox(in_doubt.profile, in_doubt.mailbox, in_doubt.brokers)
    assert (unsure.every(in_doubt.profile) == []) is went


def second_round(world):
    """They answered the first letter, and the second is out."""
    says(world, DELETED, result="pass")
    world.cycle()
    assert world.case().status is Status.REMOVED
    day = START + timedelta(days=120)
    go_to(day)
    world.cycle()
    world.cycle()
    assert world.case().status is Status.SENT and world.case().round == 2
    return day


@pytest.mark.parametrize(("quote_only", "arrived"), [(True, False), (False, True)])
def test_a_reference_from_last_time_does_not_show_that_this_letter_arrived(
    gmail, quote_only, arrived
):
    """The same reference is in every letter to a company, so somebody who only has an old one can
    quote it. Only an answer on the new letter's own thread shows that the new one arrived."""
    day = second_round(gmail)
    forge(gmail)
    gmail.cycle()
    assert waiting.unsure_bounce(gmail.profile.conn, gmail.case()) is not None
    text = "Thank you. We have received your request and will respond within one month."
    says(gmail, text, result="pass", quote_only=quote_only, day=day + timedelta(days=1))
    gmail.cycle()
    asked = [t for t in tasks.for_profile(gmail.profile) if t.key.startswith("arrived-")]
    assert bool(asked) is not arrived


@pytest.mark.parametrize(("quote_only", "arrived"), [(True, False), (False, True)])
def test_nor_brings_back_a_case_whose_new_letter_bounced(gmail, quote_only, arrived):
    gmail.site = Site({})
    day = second_round(gmail)
    gmail.imap.add(bounce_of(gmail.sent_to(COMPANY).data, COMPANY, day=at(day)))
    gmail.cycle()
    assert gmail.case().status is Status.BOUNCED
    says(
        gmail, "Can you call us?", result="pass", quote_only=quote_only, day=day + timedelta(days=1)
    )
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    assert (gmail.case().status is Status.REPLIED) is arrived
    if not arrived:  # shown to the person all the same
        assert any(t.company == "acme Ltd" for t in tasks.for_profile(gmail.profile))
