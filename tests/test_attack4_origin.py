"""Attack on what follows by itself from an email that isn't, or may not be, an answer to the
newest letter: to somebody else, from a sender nobody vouches for, or about an older letter.
Made-up companies, mail servers on this computer."""

from datetime import timedelta

import pytest

from stealth import unsure
from stealth.cases import waiting
from stealth.cases.state import Status
from stealth.devmail.servers import bounce_of, reply_to
from stealth.inbox.processor import process_inbox
from stealth_app import tasks
from tests.helpers import checked_by_gmail
from tests.test_bounces import forge
from tests.test_lifecycle import START, at, go_to
from tests.test_reply_types import COMPANY, Site
from tests.test_sender_evidence import (  # noqa: F401
    DELETED,
    LATER,
    REFUSED,
    gmail,
    in_doubt,
    says,
    stored,
    world,
)

ELSEWHERE = "somebody@else.example"
ACK = "Thank you. We have received your request and will respond within one month."


@pytest.mark.parametrize("quote_only", [False, True])
@pytest.mark.parametrize(("to", "result"), [(ELSEWHERE, "pass"), (None, None), (ELSEWHERE, None)])
def test_did_this_email_go_is_not_answered_by_it(in_doubt, to, result, quote_only):  # noqa: F811
    """To somebody else, or unconfirmed by Gmail. If it carries the letter's own Message-ID, it
    does show that the letter went: only somebody it reached could know that."""
    says(in_doubt, "Can you call us?", to=to, result=result, quote_only=quote_only)
    process_inbox(in_doubt.profile, in_doubt.mailbox, in_doubt.brokers)
    assert len(unsure.every(in_doubt.profile)) == (1 if quote_only else 0)


@pytest.mark.parametrize(("to", "result"), [(ELSEWHERE, "pass"), (None, None), (ELSEWHERE, None)])
def test_it_arrived_after_all_does_not_follow_from_it(gmail, to, result):  # noqa: F811
    gmail.site = Site({})
    gmail.imap.add(bounce_of(gmail.sent_to(COMPANY).data, COMPANY, day=at(START)))
    gmail.cycle()
    assert gmail.case().status is Status.BOUNCED
    says(gmail, "Can you call us?", to=to, result=result, quote_only=True)
    process_inbox(gmail.profile, gmail.mailbox, gmail.brokers)
    assert gmail.case().status is Status.BOUNCED


@pytest.mark.parametrize(("to", "result"), [(ELSEWHERE, "pass"), (None, None), (ELSEWHERE, None)])
def test_the_bounce_question_stands_and_no_complaint_goes(gmail, to, result):  # noqa: F811
    """The person is asked whether the letter arrived. An unproven "we got it" takes the question
    away, and a month later a formal complaint goes."""
    forge(gmail)
    gmail.cycle()
    assert waiting.unsure_bounce(gmail.profile.conn, gmail.case()) is not None
    says(gmail, ACK, to=to, result=result, quote_only=True)
    gmail.cycle()
    go_to(START + timedelta(days=45))
    assert gmail.cycle().complaints == [], "a complaint went"
    assert any(t.key.startswith("arrived-") for t in tasks.for_profile(gmail.profile))


@pytest.mark.parametrize("box", ["gmail", "world"])
@pytest.mark.parametrize("text", [DELETED, REFUSED])
def test_an_answer_on_the_old_letters_thread_counts_by_when_it_was_written(request, box, text):
    """Threaded to the first round's letter alone and quoting it, while the second round's letter
    waits for an answer. Companies answer on old threads, and what they say now is about now; it
    only doesn't show that the newest letter arrived."""
    w = request.getfixturevalue(box)
    checks = "pass" if box == "gmail" else None
    first = w.sent_to(COMPANY).data
    says(w, DELETED, result=checks)
    w.cycle()
    assert w.case().status is Status.REMOVED
    day = START + timedelta(days=120)
    go_to(day)
    w.cycle()
    w.cycle()
    assert w.case().status is Status.SENT and w.case().round == 2
    go_to(day + timedelta(days=1))
    raw = reply_to(first, COMPANY, text, day=at(day + timedelta(days=1)))
    w.imap.add(checked_by_gmail(raw, "acme.example", checks) if checks else raw)
    report = w.cycle()
    assert stored(w)[-1][1]["latest"] is False
    if text == DELETED:
        assert w.case().status is Status.REMOVED and report.complaints == []
    else:
        assert w.case().status in (Status.REFUSED, Status.COMPLAINT_SENT)


@pytest.mark.parametrize(
    "to", ["Sam <TEST.PERSON@EXAMPLE.ORG>", "test.person@example.org, dpo@acme.example"]
)
def test_an_honest_reply_counts(gmail, to):  # noqa: F811
    says(gmail, DELETED, to=to, result="pass")
    gmail.cycle()
    assert gmail.case().status is Status.REMOVED


@pytest.mark.parametrize(
    "to", ["undisclosed-recipients:;", "test.person+stealth@example.org", ELSEWHERE]
)
@pytest.mark.parametrize("text", [DELETED, "Please send your passport to verify your identity."])
def test_one_that_does_not_count_is_shown(gmail, to, text):  # noqa: F811
    says(gmail, text, to=to, result="pass")
    gmail.cycle()
    assert gmail.case().status is Status.REPLIED
    assert any(t.company == "acme Ltd" for t in tasks.for_profile(gmail.profile))
    assert LATER
