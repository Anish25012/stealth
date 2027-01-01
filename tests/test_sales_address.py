"""A sales address beside the words "data protection officer" is not the privacy contact (the
desktop review's finding A17). A made-up company website, no network."""

import pytest

from stealth.cases.state import Status
from stealth.custom import autosend
from stealth.custom import store as custom
from stealth.custom.blocklist import FixedBlocklist
from stealth.custom.policy_fetch import look_up
from stealth.devmail.servers import LocalImap, LocalSmtp
from tests.test_lifecycle import START, go_to
from tests.test_reply_types import Site, bounce, make_world

SALES = "sales@acme.example"
PAGE = (
    "<h1>Privacy</h1><p>Sales enquiries: sales@acme.example. Our data protection officer accepts "
    "correspondence by post.</p>"
)


def pages(text):
    return {
        "https://acme.example/": '<title>Acme</title><a href="/privacy">Privacy policy</a>',
        "https://acme.example/privacy": text,
    }


def test_after_a_bounce_the_letter_doesnt_go_to_sales(profile):
    """Autopilot is on and the company's privacy address bounced. Its privacy page gives only an
    address for sales, next to a sentence that its data protection officer takes post. A whole
    check, with the test mail servers: no letter may go to sales@."""
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        world = make_world(profile, smtp, imap, site=Site(pages(PAGE)))
        bounce(world)
        report = world.cycle()
        body = "".join(world.bodies_to(SALES))
        print({x: x in body for x in ("Test Person", "1 Example Road", "7700 900123")})
        assert [d.recipients for d in smtp.delivered if SALES in d.recipients] == []
        assert report.addresses.held == ["acme Ltd"] and world.case().status is Status.BOUNCED


def test_a_company_the_person_adds_isnt_written_to_at_sales(profile):
    found = custom.save_lookup(profile, look_up("acme.example", fetch=Site(pages(PAGE))))
    result = autosend.judge(found, parents={}, blocklist=FixedBlocklist())
    print(result)
    assert not result.send


@pytest.mark.parametrize("other", ["privacy@acme.example", "dpo@acme.example"])
def test_control_a_real_privacy_address_on_the_page_wins(profile, other):
    text = PAGE + f"<p>Privacy: {other}</p>"
    found = custom.save_lookup(profile, look_up("acme.example", fetch=Site(pages(text))))
    result = autosend.judge(found, parents={}, blocklist=FixedBlocklist())
    assert result.send and result.address == other
