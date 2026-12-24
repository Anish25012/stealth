from dataclasses import replace
from datetime import datetime

import pytest

from stealth import addresses, autopilot
from stealth.cases import engine
from stealth.cases.state import Status, get_case, transition
from stealth.custom import store
from stealth.custom.blocklist import FixedBlocklist
from stealth.custom.policy_fetch import look_up
from stealth.db import events
from tests.helpers import email_broker, registry
from tests.test_reply_types import Site

PAGE = "https://example.test/privacy"
NEW = "dpo@example.test"
BROKER = replace(email_broker(), domain="example.test", email="privacy@example.test")


@pytest.fixture
def bounced(profile):
    case = engine.queue_one(profile, BROKER, actor="you", reason="test")
    sent = engine.mark_sent(profile, case, engine.jurisdiction_of(profile), actor="you")
    return transition(profile.conn, sent, Status.BOUNCED)


def test_source_and_read_time(profile, bounced):
    site = Site({PAGE: NEW})
    assert addresses.source_of(profile, bounced) is None
    addresses.readdress(
        profile, bounced, registry(BROKER), addresses.Lookups(site, FixedBlocklist())
    )
    case = get_case(profile.conn, bounced.id)
    assert case.status is Status.QUEUED
    assert addresses.source_of(profile, case) == (NEW, PAGE)
    assert addresses.source_of(profile, replace(case, contact=BROKER.email)) is None
    for kind in (addresses.SEARCH_EVENT, autopilot.EVENT):
        data = next(
            e["payload"] for e in events.for_case(profile.conn, case.id) if e["type"] == kind
        )
        assert data["source"] == PAGE and data["address"] == NEW
        assert datetime.fromisoformat(data["fetched_at"])


@pytest.mark.parametrize(
    "body", ["", "dpo [at] example [dot] test", "dpo&#64;example.test", BROKER.email]
)
def test_no_guess_or_saved_candidate(profile, bounced, body):
    site = Site({PAGE: NEW})
    store.save_lookup(profile, look_up(BROKER.domain, fetch=site))
    site.asked.clear()
    site.pages[PAGE] = body
    addresses.readdress(
        profile, bounced, registry(BROKER), addresses.Lookups(site, FixedBlocklist())
    )
    assert PAGE in site.asked
    assert get_case(profile.conn, bounced.id) == bounced
    assert addresses.source_of(profile, bounced) is None
