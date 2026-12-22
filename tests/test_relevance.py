from dataclasses import replace

import pytest

from stealth import relevance
from stealth.cases import engine
from stealth.cases.state import Status, get_case
from stealth.scan import results
from stealth.scan.assisted import Capture
from tests.helpers import form_broker

SITE = replace(
    form_broker(), region="US", domain="example.test", form_url="https://example.test/remove"
)


@pytest.mark.parametrize("changes", [{"region": "UK"}, {"region": "GLOBAL"}, {"category": "other"}])
def test_only_us_people_search(profile, changes):
    case = engine.queue_one(profile, SITE, actor="you", reason="test")
    assert relevance.unlikely(profile, case, SITE)
    assert "US-only" in relevance.reason(profile, case, SITE)
    other = replace(SITE, **changes)
    assert not relevance.unlikely(profile, case, other)
    assert not relevance.reason(profile, case, other)
    assert get_case(profile.conn, case.id) == case


def test_country_listing_and_status(profile):
    case = engine.queue_one(profile, SITE, actor="you", reason="test")
    assert not relevance.unlikely(profile, replace(case, status=Status.SENT), SITE)
    assert not relevance.unlikely(
        profile, replace(case, custom_url="https://example.test/me"), SITE
    )
    profile.save_person(replace(profile.person(), country="US"))
    assert not relevance.unlikely(profile, case, SITE)


@pytest.mark.parametrize("outcome", [results.LISTED, results.NOT_LISTED])
def test_scan_even_without_listing_url(profile, outcome):
    case = engine.queue_one(profile, SITE, actor="you", reason="test")
    result = results.record(profile, Capture("https://example.test/me", "", b"image", ""), SITE.id)
    assert relevance.unlikely(profile, case, SITE)
    results.decide(profile, result.id, outcome, {})
    assert relevance.unlikely(profile, case, SITE) == (outcome != results.LISTED)
