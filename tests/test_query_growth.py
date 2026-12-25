"""No page may ask the database more questions because the person has more companies.

Slow, so it only runs when asked for: it makes two made-up profiles, of 50 and 150 companies,
which takes one to two minutes. The counts are the same on any machine, however busy.

    STEALTH_SLOW_TESTS=1 pytest tests/test_query_growth.py          (Git Bash, macOS, Linux)
    $env:STEALTH_SLOW_TESTS=1; pytest tests/test_query_growth.py    (PowerShell)
"""

import os
from datetime import date

import pytest
from tools import big_profile, page_timer

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("STEALTH_SLOW_TESTS"), reason="slow: set STEALTH_SLOW_TESTS=1 to run it"
    ),
    pytest.mark.timeout(900),
]

SMALL, BIG = 50, 150
TODAY = date(2026, 12, 24)


@pytest.fixture(scope="module")
def counts(tmp_path_factory):
    found = {}
    for size in (SMALL, BIG):
        home = tmp_path_factory.mktemp("companies") / str(size)
        big_profile.build(home, companies_wanted=size, today=TODAY)
        found[size] = page_timer.count_queries(home)
    return found


def test_no_page_asks_more_when_there_are_more_companies(counts):
    small, big = counts[SMALL], counts[BIG]
    assert small.keys() == big.keys()
    grew = [
        f"{page}: {small[page].queries} queries with {SMALL} companies, "
        f"{big[page].queries} with {BIG}"
        for page in small
        if big[page].queries > small[page].queries
    ]
    assert not grew, "\n" + "\n".join(grew)


def test_opening_a_profile_costs_the_same_whatever_its_size(counts):
    small, big = counts[SMALL], counts[BIG]
    for page in small:
        assert big[page].openings == small[page].openings == 1, page
        assert big[page].opening_queries == small[page].opening_queries, page
