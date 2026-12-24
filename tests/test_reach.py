from dataclasses import replace
from unittest.mock import Mock

import pytest

from stealth import addresses, autopilot, cycle, reach
from stealth.cases import engine
from stealth.cases.state import Status, get_case, transition
from stealth.core.errors import StealthError
from stealth.custom.blocklist import FixedBlocklist
from stealth.custom.policy_fetch import Page
from stealth.db import events
from tests.helpers import form_broker, registry
from tests.test_reply_types import Site

HOME = "https://example.test/"
PAGE = HOME + "privacy"
EMAIL = "privacy@example.test"
FORM = replace(
    form_broker(),
    domain="example.test",
    form_url=HOME + "remove",
    category="other",
    region="GLOBAL",
)
BROKERS = registry(FORM)


@pytest.fixture
def waiting(profile):
    profile.save_settings(autopilot=True)
    return engine.queue_one(profile, FORM, actor="you", reason="test")


def test_preview_then_normal_send(profile, waiting):
    site = Site({PAGE: EMAIL})
    before = events.for_case(profile.conn, waiting.id)
    assert cycle.preview_cycle(profile, BROKERS).would_look_up == [FORM.name]
    assert events.for_case(profile.conn, waiting.id) == before
    transport = Mock(wants_bcc=False)
    mailbox = Mock()
    mailbox.fetch_since.return_value = []
    report = cycle.run_cycle(
        profile,
        BROKERS,
        transport,
        mailbox,
        hold_for_approval=True,
        lookups=addresses.Lookups(site, FixedBlocklist()),
    )
    assert report.reach.switched == report.send.sent == [FORM.name]
    case = get_case(profile.conn, waiting.id)
    assert case.method == "email" and case.status is Status.SENT and case.round == 1
    assert addresses.source_of(profile, case) == (EMAIL, PAGE)
    assert FORM.method == "form" and FORM.email is None
    message = transport.send.call_args.args[0]
    assert str(message["To"]) == EMAIL
    assert profile.person().addresses[0] not in message.get_body().get_content()
    assert autopilot.sent_automatically(profile)[0].what == "email_first"


def test_once_even_if_form_returns(profile, waiting):
    lookups = addresses.Lookups(Site({PAGE: EMAIL}), FixedBlocklist())
    reach.run(profile, BROKERS, lookups)
    queued = get_case(profile.conn, waiting.id)
    assert queued.status is Status.QUEUED
    transition(profile.conn, queued, Status.AWAITING_FORM, method="form")
    assert not reach.due(profile)


@pytest.mark.parametrize(
    "pages",
    [
        {},
        {HOME: EMAIL},
        {PAGE: "sales@example.test"},
        {PAGE: "privacy@other.test"},
        {PAGE: "privacy [at] example.test"},
        {HOME + "robots.txt": "User-agent: *\nDisallow: /", PAGE: EMAIL},
    ],
)
def test_held_once(profile, waiting, pages):
    site = Site(pages)
    lookups = addresses.Lookups(site, FixedBlocklist())
    assert reach.run(profile, BROKERS, lookups).held == [FORM.name]
    assert get_case(profile.conn, waiting.id) == waiting
    assert events.for_case(profile.conn, waiting.id)[-1]["payload"]["reason"]
    site.asked.clear()
    assert reach.run(profile, BROKERS, lookups) == reach.Report()
    assert not site.asked


def test_off_start_date_and_exclusions(profile, waiting):
    site = Site({PAGE: EMAIL})
    lookups = addresses.Lookups(site, FixedBlocklist())
    profile.save_settings(autopilot=False)
    reach.run(profile, BROKERS, lookups)
    profile.save_settings(autopilot=True, autopilot_from="2999-01-01")
    reach.run(profile, BROKERS, lookups)
    profile.save_settings(autopilot_from=None)
    profile.conn.execute("UPDATE cases SET category='people-search'")
    reach.run(profile, BROKERS, lookups)
    profile.conn.execute("UPDATE cases SET category='other', method='email'")
    reach.run(profile, BROKERS, lookups)
    assert not site.asked


@pytest.mark.parametrize("failure", ["redirect", "offline", "blocked"])
def test_untrusted_or_unreadable(profile, waiting, failure):
    def fetch(url):
        if failure == "offline":
            raise StealthError("Website unavailable.")
        return Page("https://other.test/privacy" if failure == "redirect" else url, 200, EMAIL)

    lists = FixedBlocklist({"example.test"} if failure == "blocked" else set())
    assert reach.run(profile, BROKERS, addresses.Lookups(fetch, lists)).held == [FORM.name]
    assert get_case(profile.conn, waiting.id) == waiting


def test_redirect_to_disallowed_page(profile, waiting):
    def fetch(url):
        if url.endswith("/robots.txt"):
            return Page(url, 200, "User-agent: *\nDisallow: /privacy")
        return Page(PAGE, 200, EMAIL)

    report = reach.run(profile, BROKERS, addresses.Lookups(fetch, FixedBlocklist()))
    assert report.held == [FORM.name]
    assert get_case(profile.conn, waiting.id) == waiting


def test_limit_keeps_letter_queued(profile, waiting):
    profile.save_settings(daily_send_limit=0)
    reach.run(profile, BROKERS, addresses.Lookups(Site({PAGE: EMAIL}), FixedBlocklist()))
    transport = Mock()
    report = engine.send_requests(profile, BROKERS, transport, sleep=Mock())
    assert report.held_back == 1
    transport.send.assert_not_called()
    assert get_case(profile.conn, waiting.id).status is Status.QUEUED


def test_an_optional_company_is_left_for_the_person(profile):
    """Letters to optional (extended) companies stay the person's: Autopilot neither looks up
    an address for one nor writes to it, in a preview or in a real check."""
    from stealth.registry.loader import Selection

    profile.save_settings(autopilot=True)
    case = engine._create_for(profile, Selection(FORM, "extended"), hold=True)
    assert (case.tier, case.status) == ("extended", Status.AWAITING_FORM)
    site = Site({PAGE: EMAIL})
    assert cycle.preview_cycle(profile, BROKERS).would_look_up == []
    transport = Mock(wants_bcc=False)
    mailbox = Mock()
    mailbox.fetch_since.return_value = []
    report = cycle.run_cycle(
        profile,
        BROKERS,
        transport,
        mailbox,
        hold_for_approval=True,
        lookups=addresses.Lookups(site, FixedBlocklist()),
    )
    assert not site.asked
    assert report.reach.switched == [] and report.send.sent == []
    transport.send.assert_not_called()
    after = get_case(profile.conn, case.id)
    assert (after.status, after.method, after.contact) == (Status.AWAITING_FORM, "form", None)
    assert not any(e["type"] == reach.EVENT for e in events.for_case(profile.conn, case.id))
