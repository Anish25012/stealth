"""Rebuild from Gmail: cases recreated from sent letters, with their dates and replies."""

from dataclasses import replace
from datetime import UTC, date, datetime
from email.message import EmailMessage
from email.utils import format_datetime

import pytest

from stealth import rebuild
from stealth.cases.state import Status, all_cases, find_case
from stealth.core import clock
from stealth.mail.base import IncomingMail
from tests.helpers import email_broker, registry

OWN = "test.person@example.org"
BROKERS = registry(email_broker("acme"), email_broker("beta"), email_broker("gamma"))


def _at(year, month, day, hour=10):
    return datetime(year, month, day, hour, tzinfo=UTC)


def _mail(sender, to, subject, when, body, *, msgid, reply_to=None):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = format_datetime(when)
    message["Message-ID"] = msgid
    if reply_to:
        message["In-Reply-To"] = reply_to
        message["References"] = reply_to
    message.set_content(body)
    return message.as_bytes()


def letter(to, ref, when, *, kind="Erasure request and objection under UK GDPR", n=1):
    subject = f"{kind} [Ref {ref}]"
    msgid = f"<{ref}-{n}@example.org>"
    raw = _mail(OWN, to, subject, when, "Please erase my data.", msgid=msgid)
    return IncomingMail(raw, thread_id=f"t-{ref}", sent=True)


def reply(sender, ref, when, text, *, n=1, threaded=True):
    to_id = f"<{ref}-1@example.org>" if threaded else None
    raw = _mail(
        sender, OWN, "Re: your request", when, text, msgid=f"<r{n}-{ref}@co>", reply_to=to_id
    )
    return IncomingMail(raw, thread_id=f"t-{ref}")


class FakeGmail:
    """Answers the rebuild's three questions from fixed lists, recording what was asked."""

    def __init__(self, sent, replies=()):
        self.sent = list(sent)
        self.replies = list(replies)
        self.asked_since = None
        self.domains = []

    def sent_letters(self):
        return self.sent

    def thread(self, thread_id):
        return [m for m in self.sent + self.replies if m.thread_id == thread_id]

    def replies_since(self, since, domains):
        self.asked_since, self.domains = since, domains
        return self.replies


@pytest.fixture(autouse=True)
def _today():
    clock.set_time(_at(2026, 12, 6))


def test_letters_become_cases_with_their_original_dates(profile):
    gmail = FakeGmail([letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1))])
    report = rebuild.rebuild(profile, gmail, BROKERS)
    case = find_case(profile.conn, "acme")
    assert case.ref == "STL-0000AAAA"
    assert case.last_request_on == date(2026, 10, 1)
    assert case.deadline_on == date(2026, 11, 1)  # one month from the original letter
    assert case.status is Status.SENT
    assert case.round == 1
    assert [c.company for c in report.cases] == ["acme Ltd"]
    sent = profile.conn.execute("SELECT occurred_at FROM message WHERE direction = 'out'")
    assert [r[0][:10] for r in sent] == ["2026-10-01"]


def test_an_email_that_only_says_its_from_you_is_no_letter_of_yours(profile):
    """Its "From" line can be forged. Gmail's own mark on what the person sent can't be."""
    forged = [
        replace(letter("privacy@beta.example", "STL-DEADBEEF", _at(2026, 9, 1)), sent=False),
        replace(letter("anything@acme.example", "STL-DEADBEE0", _at(2026, 12, 5)), sent=False),
    ]
    real = letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1))
    rebuild.rebuild(profile, FakeGmail([real, *forged]), BROKERS)
    (case,) = all_cases(profile.conn)
    assert (case.ref, case.contact) == ("STL-0000AAAA", "privacy@acme.example")
    assert case.deadline_on == date(2026, 11, 1)


def test_replies_are_read_again_and_settle_cases(profile):
    gmail = FakeGmail(
        [
            letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1)),
            letter("privacy@beta.example", "STL-0000BBBB", _at(2026, 10, 2)),
        ],
        [
            reply(
                "dpo@acme.example",
                "STL-0000AAAA",
                _at(2026, 10, 5),
                "Your data has been removed from our systems.",
            ),
            reply(
                "dpo@beta.example",
                "STL-0000BBBB",
                _at(2026, 10, 6),
                "We do not hold any personal data about you.",
            ),
        ],
    )
    report = rebuild.rebuild(profile, gmail, BROKERS)
    assert find_case(profile.conn, "acme").status is Status.REMOVED
    beta = find_case(profile.conn, "beta")
    assert beta.status is Status.NO_DATA
    # The repeat request counts from the original letter, not from today.
    assert beta.next_action_on == date(2026, 12, 31)
    assert report.replies_read == 2
    assert gmail.asked_since == date(2026, 9, 30)
    assert "acme.example" in gmail.domains


def test_an_email_dated_in_the_future_is_left_out(profile):
    """It would come after everything else, and settle the case on a day that hasn't come."""
    sent = letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1))
    said = "Your data has been removed from our systems."
    late = reply("dpo@acme.example", "STL-0000AAAA", _at(2027, 3, 1), said)
    rebuild.rebuild(profile, FakeGmail([sent], [late]), BROKERS)
    assert find_case(profile.conn, "acme").status is Status.SENT


def test_one_bad_email_doesnt_stop_the_rest(profile, monkeypatch):
    sent = [
        letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1)),
        letter("privacy@beta.example", "STL-0000BBBB", _at(2026, 10, 1)),
    ]
    said = "Your data has been removed from our systems."
    replies = [
        reply("dpo@acme.example", "STL-0000AAAA", _at(2026, 10, 5), said),
        reply("dpo@beta.example", "STL-0000BBBB", _at(2026, 10, 6), said),
    ]
    real = rebuild.processor.handle

    def handle(profile, matcher, raw, *args, **more):
        if b"dpo@acme.example" in raw:
            raise RuntimeError
        real(profile, matcher, raw, *args, **more)

    monkeypatch.setattr(rebuild.processor, "handle", handle)
    report = rebuild.rebuild(profile, FakeGmail(sent, replies), BROKERS)
    assert find_case(profile.conn, "acme").status is Status.SENT
    assert find_case(profile.conn, "beta").status is Status.REMOVED
    assert report.replies_unmatched == 1


def test_a_complaint_after_a_missed_deadline_is_put_back(profile):
    gmail = FakeGmail(
        [
            letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 9, 1)),
            letter(
                "privacy@acme.example",
                "STL-0000AAAA",
                _at(2026, 10, 3),
                kind="Formal data protection complaint",
                n=2,
            ),
        ]
    )
    rebuild.rebuild(profile, gmail, BROKERS)
    case = find_case(profile.conn, "acme")
    assert case.status is Status.COMPLAINT_SENT
    assert case.complaint_on == date(2026, 10, 3)
    assert case.next_action_on == date(2026, 11, 2)  # ready for the ICO 30 days on


def test_a_repeat_request_after_removal_is_a_second_round(profile):
    gmail = FakeGmail(
        [
            letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 6, 1)),
            letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 9, 1), n=2),
        ],
        [
            reply(
                "dpo@acme.example",
                "STL-0000AAAA",
                _at(2026, 6, 3),
                "Your data has been removed from our systems.",
            )
        ],
    )
    rebuild.rebuild(profile, gmail, BROKERS)
    case = find_case(profile.conn, "acme")
    assert case.round == 2
    assert case.status is Status.SENT
    assert case.last_request_on == date(2026, 9, 1)


def test_unknown_companies_and_test_letters_are_listed_not_guessed(profile):
    gmail = FakeGmail(
        [
            letter("privacy@someone-i-added.example", "STL-0000CCCC", _at(2026, 10, 1)),
            letter(OWN, "STL-0000DDDD", _at(2026, 10, 1)),
        ]
    )
    report = rebuild.rebuild(profile, gmail, BROKERS)
    assert all_cases(profile.conn) == []
    assert [p.ref for p in report.unmatched] == ["STL-0000CCCC"]
    assert report.to_self == 1


def test_the_dry_run_changes_nothing_and_says_the_same(profile):
    sent = [letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1))]
    replies = [
        reply(
            "dpo@acme.example",
            "STL-0000AAAA",
            _at(2026, 10, 5),
            "Your data has been removed from our systems.",
        )
    ]
    preview = rebuild.preview(profile, FakeGmail(sent, replies), BROKERS)
    assert all_cases(profile.conn) == []
    assert profile.conn.execute("SELECT count(*) FROM message").fetchone()[0] == 0
    real = rebuild.rebuild(profile, FakeGmail(sent, replies), BROKERS)
    assert [(c.company, c.status, c.deadline) for c in preview.cases] == [
        (c.company, c.status, c.deadline) for c in real.cases
    ]


def test_a_letter_set_up_but_never_sent_takes_the_old_reference(profile):
    from stealth.cases import engine

    engine.open_cases(profile, BROKERS, hold=True)  # what setup does: drafts, nothing sent
    gmail = FakeGmail([letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1))])
    rebuild.rebuild(profile, gmail, BROKERS)
    acme = find_case(profile.conn, "acme")
    assert acme.ref == "STL-0000AAAA"
    assert acme.status is Status.SENT
    assert find_case(profile.conn, "beta").status is Status.DRAFT  # untouched


def test_a_company_already_written_to_here_is_left_alone(profile):
    first = FakeGmail([letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1))])
    rebuild.rebuild(profile, first, BROKERS)
    again = rebuild.rebuild(profile, first, BROKERS)
    assert again.cases == []
    assert again.already == ["acme Ltd"]
    assert len(all_cases(profile.conn)) == 1


def test_autopilot_is_paused_after_a_real_rebuild(profile):
    profile.save_settings(autopilot=True)
    rebuild.rebuild(
        profile,
        FakeGmail([letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1))]),
        BROKERS,
    )
    assert profile.settings().autopilot is False


def test_a_reply_matched_only_by_its_sender_waits_for_you(profile):
    gmail = FakeGmail(
        [letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1))],
        [
            reply(
                "dpo@acme.example",
                "STL-0000AAAA",
                _at(2026, 10, 5),
                "Your data has been removed from our systems.",
                threaded=False,
            )
        ],
    )
    rebuild.rebuild(profile, gmail, BROKERS)
    # Anyone can put a company's domain in From: unproven, so a person reads it.
    assert find_case(profile.conn, "acme").status is Status.REPLIED


def test_subjects_tell_letters_apart():
    assert rebuild._kind("Erasure request and objection under UK GDPR [Ref STL-1]") == "request"
    assert rebuild._kind("Formal data protection complaint [Ref STL-1]") == "complaint"
    assert rebuild._kind("Follow-up: overdue CCPA request [Ref STL-1]") == "complaint"
    assert rebuild._kind("Re: Erasure request [Ref STL-1]") == "response"


def test_mail_from_a_company_before_the_first_letter_is_ignored(profile):
    gmail = FakeGmail(
        [letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 10, 1))],
        [
            reply(
                "news@acme.example",
                "STL-0000AAAA",
                _at(2026, 9, 30),
                "Our autumn offers",
                threaded=False,
            )
        ],
    )
    rebuild.rebuild(profile, gmail, BROKERS)
    assert find_case(profile.conn, "acme").status is Status.SENT
    incoming = profile.conn.execute("SELECT count(*) FROM message WHERE direction = 'in'")
    assert incoming.fetchone()[0] == 0


def test_two_first_letters_to_one_company_make_one_case_with_the_later_deadline(profile):
    # The old profile was set up twice, so the company got a second first letter, new reference.
    gmail = FakeGmail(
        [
            letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 11, 8)),
            letter("privacy@acme.example", "STL-0000BBBB", _at(2026, 11, 24)),
        ],
        # They answer quoting the first reference, not threaded: it's still proven.
        [
            IncomingMail(
                _mail(
                    "dpo@acme.example",
                    OWN,
                    "Your request STL-0000AAAA",
                    _at(2026, 11, 30),
                    "We do not hold any personal data about you.",
                    msgid="<r-quoted@co>",
                )
            )
        ],
    )
    report = rebuild.rebuild(profile, gmail, BROKERS)
    assert report.already == [] and report.skipped_steps == []
    [case] = all_cases(profile.conn)
    assert case.ref == "STL-0000BBBB"  # the reference the company saw last
    assert case.status is Status.NO_DATA  # the quoted older reference proved the reply
    assert case.last_request_on == date(2026, 11, 24)
    [outcome] = report.cases
    assert outcome.requests == 2


def test_a_second_first_letter_while_waiting_moves_the_deadline_later(profile):
    gmail = FakeGmail(
        [
            letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 11, 8)),
            letter("privacy@acme.example", "STL-0000BBBB", _at(2026, 11, 24)),
        ]
    )
    rebuild.rebuild(profile, gmail, BROKERS)
    case = find_case(profile.conn, "acme")
    assert case.status is Status.SENT
    assert case.deadline_on == date(2026, 12, 24)  # from the newer letter: never complain early
    assert case.round == 1  # the same request, asked twice


def test_a_second_first_letter_after_a_no_data_reply_is_a_new_round(profile):
    gmail = FakeGmail(
        [
            letter("privacy@acme.example", "STL-0000AAAA", _at(2026, 11, 8)),
            letter("privacy@acme.example", "STL-0000BBBB", _at(2026, 11, 24)),
        ],
        [
            reply(
                "dpo@acme.example",
                "STL-0000AAAA",
                _at(2026, 11, 10),
                "We do not hold any personal data about you.",
            )
        ],
    )
    rebuild.rebuild(profile, gmail, BROKERS)
    case = find_case(profile.conn, "acme")
    assert case.status is Status.SENT and case.round == 2
    assert case.deadline_on == date(2026, 12, 24)
