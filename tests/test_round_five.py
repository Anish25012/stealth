"""When a formal complaint may go, what "I've confirmed it myself" is about, and what an email on
file shows. Made-up companies, mail servers on this computer."""

import json

import pytest

pytest.importorskip("fastapi")

from stealth import cycle, unsure
from stealth.cases import engine, waiting
from stealth.cases.state import Status, transition
from stealth.inbox import processor, reread, responses, sender
from stealth.inbox.processor import process_inbox
from stealth_app import tasks, views
from tests.helpers import form_on
from tests.test_attack5_state import ACK, ID, VAGUE
from tests.test_bounces import forge
from tests.test_dashboard import app, client, demo, real  # noqa: F401
from tests.test_email_notes import pages, text_of  # noqa: F401
from tests.test_lifecycle import START, at, go_to
from tests.test_more_time import DAY, FORTNIGHT, _start, waiting_until_late
from tests.test_old_pages import send
from tests.test_reply_types import COMPANY
from tests.test_round_three import given, link_on
from tests.test_sender_evidence import DELETED, gmail, in_doubt, second_round, stored  # noqa: F401
from tests.test_sender_evidence import says as gmail_says
from tests.test_sender_evidence import world as mailbox  # noqa: F401
from tests.test_verify_relay import ACME, CLICK, world  # noqa: F401
from tests.test_waiting import CALL, confirmed_myself, link_left, says

# Complaints ---------------------------------------------------------------------------------------


def today(w):
    return views.today_for(w.profile)


def refusal(w):
    return engine.why_no_complaint(w.profile, w.case(), today(w))


def test_a_silent_company_gets_its_complaint_the_day_after_the_deadline(gmail):  # noqa: F811
    due = gmail.case().deadline_on
    go_to(due)
    assert "too soon" in refusal(gmail).message
    go_to(due + DAY)
    assert refusal(gmail) is None and views.can_complain(gmail.case(), today(gmail))
    before = len(gmail.smtp.delivered)
    sent = engine.send_complaint(gmail.profile, gmail.case(), gmail.transport)
    assert sent.status is Status.COMPLAINT_SENT and len(gmail.smtp.delivered) == before + 1
    assert "already" in refusal(gmail).message


def test_a_refusal_gets_its_complaint_before_the_deadline(gmail):  # noqa: F811
    go_to(START + 5 * DAY)
    engine.confirm(gmail.profile, "acme", "refused")
    sent = engine.send_complaint(gmail.profile, gmail.case(), gmail.transport)
    assert sent.status is Status.COMPLAINT_SENT
    assert "refused" in gmail.bodies_to(COMPANY)[-1]


@pytest.mark.parametrize("text", [VAGUE, ID])
def test_the_page_the_route_and_the_engine_say_the_same(
    world,  # noqa: F811
    pages,  # noqa: F811
    text,
):
    """The page was right when it was opened. Then they answer, and the button is pressed."""
    world.profile.save_settings(autopilot=False, auto_complaints=False)
    go_to(world.case().deadline_on + DAY)
    world.cycle()
    action = "/cases/acme/complain"
    form = form_on(pages.get("/cases/acme").text, action)
    says(world, text, (today(world) - _start(world)).days)
    world.cycle()
    assert world.case().status in (Status.NEEDS_YOU, Status.ID_REQUESTED, Status.REPLIED)
    assert refusal(world) is not None
    assert cycle.complaints_awaiting_approval(world.profile) == []
    assert action not in pages.get("/cases/acme").text
    before = len(world.smtp.delivered)
    send(pages, action, form)
    # Even with the question the page would ask now.
    now = responses.question(world.profile, world.case())
    assert send(pages, action, {**form, "about": now}).status_code == 400
    assert len(world.smtp.delivered) == before


# "I've confirmed it myself" -----------------------------------------------------------------------


def outcome_form(pages):  # noqa: F811
    form = form_on(pages.get("/cases/acme").text, "/cases/acme/outcome")
    return {**form, "outcome": "link_confirmed"}


def waits(world):  # noqa: F811
    return [e.message_id for e in waiting.replies(world.profile.conn, world.case())]


def test_the_press_is_about_the_email_the_page_showed(world, pages):  # noqa: F811
    """Two links wait behind a newer question. One page answers for one of them, once."""
    link_left(world, 1, ACME + "&step=one")
    link_left(world, 2, ACME + "&step=two")
    says(world, CALL, 3)
    one, two, call = waits(world)
    page = pages.get("/cases/acme").text
    old = outcome_form(pages)
    assert old["link"] == str(two)
    said = text_of(pages.get("/cases/acme"))
    assert "Their earlier email" in said and "step=two" in page and "step=one" not in page
    assert "with the link they sent in their earlier email" in said
    assert "changed=1" not in send(pages, "/cases/acme/outcome", old).headers["location"]
    assert waits(world) == [one, call]
    assert "changed=1" in send(pages, "/cases/acme/outcome", old).headers["location"]
    assert waits(world) == [one, call]
    send(pages, "/cases/acme/outcome", outcome_form(pages))
    assert waits(world) == [call] and given(world) == [True, False]


@pytest.mark.parametrize("link", ["", "x", "999999"])
def test_a_page_that_names_no_link_email_confirms_none(world, pages, link):  # noqa: F811
    link_left(world)
    form = {**outcome_form(pages), "link": link}
    assert "changed=1" in send(pages, "/cases/acme/outcome", form).headers["location"]
    assert given(world) == [] and world.case().status is Status.REPLIED


def test_the_link_emails_own_words_are_shown_once_when_it_is_the_newest(world, pages):  # noqa: F811
    link_left(world)
    said = text_of(pages.get("/cases/acme"))
    assert "Their earlier email" not in said and "in their earlier email" not in said
    assert (
        "changed=1"
        not in send(pages, "/cases/acme/outcome", outcome_form(pages)).headers["location"]
    )
    assert world.case().status is Status.SENT


def test_two_links_that_differ_after_the_hash_are_two_links(world):  # noqa: F811
    link_left(world, 1, "https://acme.example/verify#/confirm/one")
    link_left(world, 2, "https://acme.example/verify#/confirm/two")
    one, _two = waits(world)
    assert confirmed_myself(world).status is Status.REPLIED and waits(world) == [one]


def test_one_that_comes_after_the_press_is_a_new_link_too(world):  # noqa: F811
    link_left(world, 1, "https://acme.example/verify#/confirm/one")
    confirmed_myself(world)
    link_left(world, 2, "https://acme.example/verify#/confirm/two")
    assert world.case().status is Status.REPLIED and len(waits(world)) == 1
    confirmed_myself(world)
    link_again = "https://acme.example/verify#/confirm/two"
    assert says(world, CLICK.format(link_again) + "\n\nA reminder.", 3).repeated == ["acme Ltd"]
    assert world.case().status is Status.SENT


def test_the_person_can_always_get_out(world, pages):  # noqa: F811
    """The company goes on sending links once the 14 days are used up. Each is dealt with, and
    with nothing left to read and the deadline passed, the complaint is offered."""
    world.profile.save_settings(autopilot=False, auto_complaints=False)
    due = waiting_until_late(world)
    until = confirmed_myself(world).reply_by
    for number in range(1, 4):
        day = until + number * DAY
        link_on(world, day, f"{ACME}&step={number}")
        world.cycle()
        assert world.case().status in (Status.REPLIED, Status.NEEDS_YOU)
        assert "/cases/acme/complain" not in pages.get("/cases/acme").text
        send(pages, "/cases/acme/outcome", outcome_form(pages))
        assert world.case().status is Status.SENT and waits(world) == []
        assert world.case().reply_by == until == due + DAY + FORTNIGHT
        assert "/cases/acme/complain" in pages.get("/cases/acme").text
    sent = engine.send_complaint(world.profile, world.case(), world.transport)
    assert sent.status is Status.COMPLAINT_SENT and given(world).count(True) == 1


def test_the_regulator_is_told_of_the_later_date_once(world):  # noqa: F811
    due = waiting_until_late(world)
    until = confirmed_myself(world).reply_by
    link_on(world, due + 10 * DAY, ACME + "&step=two")
    confirmed_myself(world)
    go_to(until + DAY)
    engine.send_complaint(world.profile, world.case(), world.transport)
    go_to(until + 40 * DAY)
    world.cycle()
    draft = engine.draft_ico_complaint(world.profile, "acme").read_text("utf-8")
    from stealth.templates.render import format_date

    assert f"gave it until {format_date(until)} to act on it" in " ".join(draft.split())


# Replies kept by earlier versions -----------------------------------------------------------------


def asked(w):
    return waiting.unsure_bounce(w.profile.conn, w.case()) is not None


def all_kept_by_0_5_2(w):
    """The replies, and the emails that asked whether our letter arrived."""
    for row in w.profile.conn.execute(
        "SELECT id, classification FROM message WHERE direction = 'in'"
    ).fetchall():
        data = json.loads(row["classification"] or "{}")
        for later in ("latest", "named", "closed"):
            data.pop(later, None)
        w.profile.conn.execute(
            "UPDATE message SET classification = ? WHERE id = ?", (json.dumps(data), row["id"])
        )


def settled_by_0_5_2(gmail, lost=False):  # noqa: F811
    """Closed by that version on a reference from last time, which this one wouldn't take."""
    day = second_round(gmail)
    forge(gmail)
    gmail.cycle()
    gmail_says(gmail, ACK, result="pass", quote_only=True, day=day + DAY)
    gmail.cycle()
    all_kept_by_0_5_2(gmail)
    if lost:
        for row in gmail.profile.conn.execute("SELECT path FROM message WHERE kind = 'reply'"):
            (gmail.profile.folder / row["path"]).unlink()
    return day


@pytest.mark.parametrize("lost", [False, True])
def test_a_question_an_earlier_version_closed_is_never_asked_again(gmail, lost):  # noqa: F811
    day = settled_by_0_5_2(gmail, lost)
    assert not asked(gmail)  # as soon as the new version opens it, before any check
    for _ in range(2):
        gmail.cycle()
        assert not asked(gmail)
    data = stored(gmail)[-1][1]
    assert data["closed"] and not data["latest"] and not data["named"]
    if not lost:
        reread.reread(gmail.profile, live=True)
        assert not asked(gmail)
    # But it shows nothing more: another email that says so is another question.
    go_to(day + 3 * DAY)
    forge(gmail, number=2)
    gmail.cycle()
    assert asked(gmail)


def test_a_question_that_is_open_stays_open(gmail):  # noqa: F811
    """A reply that failed its checks closed nothing then, and closes nothing now."""
    forge(gmail)
    gmail.cycle()
    gmail_says(gmail, ACK, result="fail")
    gmail.cycle()
    transition(gmail.profile.conn, gmail.case(), Status.SENT, reason="test")
    all_kept_by_0_5_2(gmail)
    assert asked(gmail)
    gmail.cycle()
    assert asked(gmail)


def test_what_an_old_reply_answers_goes_by_the_letters_of_its_day(gmail):  # noqa: F811
    """The reply to the first letter named the newest letter there was."""
    second_round(gmail)
    all_kept_by_0_5_2(gmail)
    reread.check_old_replies(gmail.profile)
    ((_id, data),) = stored(gmail)
    assert data["named"] and data["latest"]


def test_an_old_reply_whose_file_is_gone_shows_nothing(gmail):  # noqa: F811
    gmail_says(gmail, VAGUE, result="pass")
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    all_kept_by_0_5_2(gmail)
    row = gmail.profile.conn.execute("SELECT path FROM message WHERE kind = 'reply'").fetchone()
    (gmail.profile.folder / row["path"]).unlink()
    reread.check_old_replies(gmail.profile)
    ((_id, data),) = stored(gmail)
    assert (data["named"], data["latest"], data["closed"]) == (False, False, False)
    assert data["sender"] == sender.CONFIRMED  # what was known is kept


@pytest.mark.parametrize("lost", [False, True])
def test_a_reference_is_unique_only_if_every_letter_can_be_read(gmail, lost):  # noqa: F811
    """The newest letter went to another address than the one before, or nobody can say."""
    conn = gmail.profile.conn
    (first,) = [r["rfc_message_id"] for r in conn.execute(
        "SELECT rfc_message_id FROM message WHERE direction = 'out'")]  # fmt: skip
    raw = gmail.sent_to(COMPANY).data.replace(COMPANY.encode(), b"new@acme.example")
    raw = raw.replace(first.encode(), b"<newer@example.org>")
    engine.file_copy(gmail.profile, gmail.case(), "request", raw, at(START + DAY))
    letters = ["<newer@example.org>", first]
    if lost:
        row = conn.execute(
            "SELECT path FROM message WHERE rfc_message_id = '<newer@example.org>'"
        ).fetchone()
        (gmail.profile.folder / row["path"]).unlink()
    assert processor._first_to_its_address(gmail.profile, letters) is not lost


@pytest.mark.parametrize(("result", "after"), [("fail", Status.REPLIED), ("pass", Status.SENT)])
def test_reading_again_treats_an_acknowledgement_as_new_mail(gmail, result, after):  # noqa: F811
    gmail_says(gmail, ACK, result=result)
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    assert gmail.case().status is after
    if after is Status.SENT:  # as an older version would have left it
        transition(gmail.profile.conn, gmail.case(), Status.REPLIED, reason="reply received")
    reread.reread(gmail.profile, live=True)
    assert gmail.case().status is after


# Copies -------------------------------------------------------------------------------------------


def test_the_real_reply_is_read_though_a_forwarded_copy_came_first(gmail):  # noqa: F811
    gmail_says(gmail, DELETED, to="somebody@else.example", result="pass")
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    assert gmail.case().status is Status.REPLIED
    gmail_says(gmail, DELETED, result="pass")
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    assert gmail.case().status is Status.REMOVED and len(stored(gmail)) == 2


def test_the_reply_on_our_thread_is_read_though_a_bare_copy_came_first(gmail):  # noqa: F811
    day = second_round(gmail)
    forge(gmail)
    gmail.cycle()
    gmail_says(gmail, ACK, result="pass", quote_only=True, day=day + DAY)
    gmail.cycle()
    assert asked(gmail)
    gmail_says(gmail, ACK, result="pass", day=day + DAY)
    gmail.cycle()
    assert not asked(gmail)


def test_a_true_copy_is_read_once(gmail):  # noqa: F811
    """From another mailbox: only the headers added on the way differ."""
    gmail_says(gmail, VAGUE, result="pass")
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    row = gmail.profile.conn.execute("SELECT path FROM message WHERE kind = 'reply'").fetchone()
    raw = (gmail.profile.folder / row["path"]).read_bytes()
    gmail.imap.add(b"Received: from another.example by here.example; now\r\n" + raw)
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    assert len(stored(gmail)) == 1


# "Did this email go?" -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "there"),
    [
        ("Message-ID: {}", True),
        ("Message-ID:\r\n {}\r\n", True),
        ("Original-Message-ID: {bare}\r\n", True),
        ("Message-ID: <x{bare}>", False),
        ("Message-ID: <x.{bare}>", False),
        ("Message-ID: <{bare}.example>", False),
        ("Message-ID: <{bare}x>", False),
        ("nothing", False),
    ],
)
def test_only_the_whole_message_id_shows_that_a_letter_went(text, there):
    ours = "<123.456@example.org>"
    raw = text.format(ours, bare=ours.strip("<>")).encode()
    assert unsure._carries(raw, ours) is there


def test_the_answer_about_an_email_that_is_named_counts(in_doubt):  # noqa: F811
    (email,) = unsure.every(in_doubt.profile)
    assert unsure.asked_about(in_doubt.profile, in_doubt.case(), "") is None
    assert unsure.asked_about(in_doubt.profile, in_doubt.case(), email.mark) == email
    assert any(t.key.startswith("unsure-") for t in tasks.for_profile(in_doubt.profile))
