"""A company's form on somebody else's site: only at the exact address in the records file.

Made-up companies, on this computer: the names are answered by local servers, and anything else
the page asks for is refused by the gate, as on the real internet."""

import re
from dataclasses import replace
from urllib.parse import urlsplit

import jsonschema
import pytest

from stealth.core.errors import StealthError
from stealth.forms import flow
from stealth.forms import window as windows
from stealth.forms.plan import listed_as
from stealth.forms.window import FormWindow
from stealth.registry import forms as records
from stealth.registry.forms import FormRecord
from tests.forms_helpers import THANKS, Server, broker, case_for, prepared, removal, sent
from tests.test_forms_gate import internet  # noqa: F401

pytestmark = pytest.mark.usefixtures("held_back_features_on")

PAGE = "https://forms.portal.example/orbit/remove"
TO = "https://api.sender.example/v1/orbit"
HOSTS = ("www.orbit.example", "forms.portal.example", "api.sender.example", "forms.portai.example")


class Trusting(FormWindow):
    LAUNCH = {**FormWindow.LAUNCH, "args": ["--ignore-certificate-errors"]}  # noqa: RUF012


@pytest.fixture
def rig(profile, internet, tmp_path, monkeypatch):  # noqa: F811
    """Each host's own server, the company's case, and a window that knows of no loopback."""
    monkeypatch.setattr(windows, "ANSWER", 9.0)
    names, ports, _dialled = internet
    servers = {}
    for i, host in enumerate(HOSTS):
        server = Server()
        server.answer = lambda h: h.html(THANKS)  # these forms are sent to their own address
        server.__enter__()
        servers[host] = server
        folder = tmp_path / str(i)
        folder.mkdir()
        names[host], ports[host] = ["8.8.8.8"], server.tls(folder).port
    b = broker(category="other", region="EU", form_url="https://www.orbit.example/privacy")
    case = case_for(profile, b)
    profile.save_settings(forms="show")
    window = Trusting(headless=True)

    def run(record, between=None):
        monkeypatch.setattr(flow, "records", lambda: {"orbit": record} if record else {})
        item = prepared(profile, case, window, {b.id: b})
        if between:
            between(item, window)
        return item, None if item.plan.blockers else sent(profile, item, window)

    yield servers, run, window
    window.close()
    for server in servers.values():
        server.__exit__()


def record(url=PAGE, **more):
    return FormRecord(url, "https://www.orbit.example/privacy", "2026-12-27", **more)


def posts(servers):
    return {host: len(s.posts) for host, s in servers.items() if s.posts}


def test_a_form_at_the_listed_address(rig):
    servers, run, _window = rig
    portal = servers["forms.portal.example"]
    portal.pages["/orbit/remove"] = removal(
        action="/orbit/remove", more="<script src=/look.js></script>"
    )
    portal.pages["/look.js"] = "document.title='Delete my data '"

    def before_sending(_item, window):
        assert window._hosts == {"forms.portal.example"}

    item, out = run(record(), before_sending)
    assert out.sent and posts(servers) == {"forms.portal.example": 1}
    assert item.seen_url == PAGE and ("GET", "/look.js", "") in portal.hits
    assert not servers["www.orbit.example"].hits


def test_an_answer_on_another_page_of_the_same_site(rig):
    servers, run, _window = rig
    portal = servers["forms.portal.example"]
    portal.pages["/orbit/remove"] = removal(action="/orbit/remove")
    portal.answer = lambda h: h.head(303, Location="/thanks")
    portal.pages["/thanks"] = "Thank you, your request has been received"
    assert run(record())[1].sent


@pytest.mark.parametrize(
    "to", ["https://www.orbit.example/thanks", "https://api.sender.example/v1/orbit"]
)
def test_an_answer_that_leads_to_another_site_is_not_followed(rig, to):
    servers, run, _window = rig
    portal = servers["forms.portal.example"]
    portal.pages["/orbit/remove"] = removal(action="/orbit/remove")
    portal.answer = lambda h: h.head(303, Location=to)
    out = run(record())[1]
    assert not out.sent and out.maybe
    assert not servers[urlsplit(to).hostname].hits


def test_a_form_sent_to_a_second_listed_address(rig):
    servers, run, _window = rig
    page = removal(action=TO, more=f"<script src={TO}/more.js></script>")
    servers["forms.portal.example"].pages["/orbit/remove"] = page

    def before_sending(_item, window):
        assert window._hosts == {"forms.portal.example", "api.sender.example"}
        assert not servers["api.sender.example"].hits  # nothing is fetched from it beforehand

    _item, out = run(record(sends_to=TO), before_sending)
    assert out.sent and posts(servers) == {"api.sender.example": 1}


def test_the_companys_own_page_that_sends_elsewhere(rig):
    servers, run, _window = rig
    servers["www.orbit.example"].pages["/remove"] = removal(action=TO)
    _item, out = run(record("https://www.orbit.example/remove", sends_to=TO))
    assert out.sent and posts(servers) == {"api.sender.example": 1}


NEAR = {
    "a letter off in the site it is sent to": "https://forms.portai.example/orbit/remove",
    "another page of the same site": "https://forms.portal.example/other/remove",
    "a longer address": PAGE + "/more",
    "a shorter one": "https://forms.portal.example/orbit",
    "a site that only starts the same": PAGE.replace(".example", ".example.evil.example"),
    "one that isn't listed": TO,
    "not private": PAGE.replace("https", "http"),
    "another port": PAGE.replace(".example/", ".example:8443/"),
    "someone's name in front": PAGE.replace("https://", "https://a@"),
    "in capitals": PAGE.replace("remove", "Remove"),
}


@pytest.mark.parametrize("name", NEAR)
def test_a_form_sent_anywhere_else_is_left_alone(rig, name):
    servers, run, _window = rig
    servers["forms.portal.example"].pages["/orbit/remove"] = removal(action=NEAR[name])
    item, _ = run(record())
    assert "outside the company's approved site" in item.plan.blockers[0]
    assert not item.plan.values and not posts(servers)


@pytest.mark.parametrize("to", [NEAR["a letter off in the site it is sent to"], PAGE + "2", TO])
def test_a_listed_address_that_has_moved_is_not_followed(rig, to):
    servers, run, _window = rig
    servers["forms.portal.example"].redirects["/orbit/remove"] = (302, to)
    for server in servers.values():
        server.pages[urlsplit(to).path] = removal()
    with pytest.raises(StealthError, match="left the company's approved site"):
        run(record())
    assert not posts(servers)


def test_nothing_is_fetched_from_a_site_next_to_the_listed_one(rig):
    servers, run, _window = rig
    page = removal(action="/orbit/remove", more="<img src=https://forms.portai.example/a.png>")
    servers["forms.portal.example"].pages["/orbit/remove"] = page
    assert run(record())[1].sent
    assert not servers["forms.portai.example"].hits


def test_a_send_changed_to_another_page_of_the_listed_site_is_stopped(rig):
    servers, run, _window = rig
    page = removal(
        action="/orbit/remove",
        more="<script>f.addEventListener('submit',e=>{e.preventDefault();"
        "fetch('/other/remove',{method:'POST',body:new URLSearchParams(new FormData(f))})})"
        "</script>",
    )
    servers["forms.portal.example"].pages["/orbit/remove"] = page
    _item, out = run(record())
    assert not out.sent and not posts(servers)


def test_with_no_record_the_broker_list_is_used(rig):
    servers, run, _window = rig
    servers["www.orbit.example"].pages["/privacy"] = removal(action="/privacy")
    assert run(None)[1].sent and posts(servers) == {"www.orbit.example": 1}


def test_switched_off_no_record_is_used(rig, monkeypatch):
    servers, run, _window = rig
    monkeypatch.setattr(flow, "OTHER_SITES_ALLOWED", False)
    servers["www.orbit.example"].pages["/privacy"] = removal(action=PAGE)
    item, _ = run(record())
    assert item.plan.blockers and not item.plan.values
    assert not servers["forms.portal.example"].hits


OWN = "https://www.orbit.example/remove"
NOT_OWN = {
    "one label off": record("https://www.orbit.example.evil.example/remove"),
    "a letter off": record("https://www.orbif.example/remove"),
    "only ends the same": record("https://notorbit.example/remove"),
    "on another site": record(),
    "sent elsewhere": record(OWN, sends_to=TO),
    "the company has moved": record(OWN, moved_to="orbit.example"),
    "not private": record(OWN.replace("https", "http")),
    "another port": record(OWN.replace(".example/", ".example:8443/")),
}


@pytest.mark.parametrize("name", NOT_OWN)
def test_a_record_that_is_not_all_on_the_companys_own_site_needs_the_other_switch(
    monkeypatch, name
):
    b = broker()
    monkeypatch.setattr(flow, "records", lambda: {b.id: NOT_OWN[name]})
    assert flow.recorded(b) == NOT_OWN[name]
    monkeypatch.setattr(flow, "OTHER_SITES_ALLOWED", False)
    assert flow.recorded(b) is None


@pytest.mark.parametrize(
    ("domain", "host", "own"),
    [
        ("orbit.wixsite.com", "orbit.wixsite.com", True),
        ("orbit.wixsite.com", "other.wixsite.com", False),
        ("wixsite.com", "orbit.wixsite.com", False),
        ("orbit.wixsite.com", "x.orbit.wixsite.com", False),
        ("orbit.example", "x.orbit.example", True),
    ],
)
def test_a_record_on_a_host_anybody_can_use(monkeypatch, domain, host, own):
    b = replace(broker(), domain=domain)
    there = record(f"https://{host}/remove")
    monkeypatch.setattr(flow, "records", lambda: {b.id: there})
    monkeypatch.setattr(flow, "OTHER_SITES_ALLOWED", False)
    assert flow.recorded(b) == (there if own else None)


@pytest.mark.parametrize("there", [record(OWN), record(), record(OWN, sends_to=TO)])
def test_with_form_filling_off_no_record_is_used(monkeypatch, there):
    b = broker()
    monkeypatch.setattr(flow, "records", lambda: {b.id: there})
    monkeypatch.setattr(flow, "AVAILABLE", False)
    assert flow.recorded(b) is None  # even with the other switch on


@pytest.mark.parametrize("others", [False, True])
@pytest.mark.parametrize("to", ["/submit", TO])
def test_a_record_on_the_companys_own_site_only_changes_the_first_page(
    rig, monkeypatch, others, to
):
    servers, run, window = rig
    monkeypatch.setattr(flow, "OTHER_SITES_ALLOWED", others)
    servers["www.orbit.example"].pages["/remove"] = removal(action=to)
    item, out = run(record(OWN))
    assert item.seen_url == OWN and window.listed == ()
    assert "/privacy" not in [path for _, path, _ in servers["www.orbit.example"].hits]
    if to == TO:
        assert "outside the company's approved site" in item.plan.blockers[0]
        assert not posts(servers) and not servers["api.sender.example"].hits
    else:
        assert out.sent and posts(servers) == {"www.orbit.example": 1}


def test_a_recorded_page_that_leads_off_the_companys_site_is_not_followed(rig, monkeypatch):
    servers, run, _window = rig
    monkeypatch.setattr(flow, "OTHER_SITES_ALLOWED", False)
    servers["www.orbit.example"].redirects["/remove"] = (302, PAGE)
    with pytest.raises(StealthError, match="left the company's approved site"):
        run(record(OWN))
    assert not servers["forms.portal.example"].hits and not posts(servers)


def test_the_comparison_is_exact():
    listed = (PAGE,)
    assert listed_as(PAGE, listed) and listed_as(PAGE + "?a=1#b", listed)
    for url in [*NEAR.values(), PAGE + "\\", PAGE + "\n", " " + PAGE, PAGE + "%20"]:
        assert not listed_as(url, listed)


# The records file ------------------------------------------------------------------------------

ADDRESS = r"^https://([a-z0-9-]+\.)+[a-z]{2,}/[A-Za-z0-9._~/-]*$"  # no "?", "#", port or name
SCHEMA = {
    "type": "object",
    "propertyNames": {"pattern": "^[a-z0-9-]+$"},
    "additionalProperties": {
        "type": "object",
        "required": ["url", "linked_from", "seen"],
        "additionalProperties": False,
        "properties": {
            "url": {"type": "string", "pattern": ADDRESS},
            "linked_from": {"type": "string", "pattern": ADDRESS},
            "sends_to": {"type": "string", "pattern": ADDRESS},
            "moved_to": {"type": "string", "pattern": r"^([a-z0-9-]+\.)+[a-z]{2,}$"},
            "seen": {"type": "string", "pattern": r"^20\d\d-\d\d-\d\d$"},
        },
    },
}
# Checked by eye: the company's own old address leads there (the finder's record of 27 December).
MOVED = {"gravy-analytics": "unacast.com", "towerdata": "atdata.com"}


def on(url, domains):
    host = urlsplit(url).hostname
    return any(host == d or host.endswith("." + d) for d in domains)


def test_the_records_file():
    jsonschema.validate(records.document(), SCHEMA)
    known = {b.id: b for b in _brokers()}
    assert len(records.records()) == 53
    for company, r in records.records().items():
        assert company in known and known[company].tier == "core", company
        own = {*known[company].all_domains, *filter(None, [MOVED.get(company)])}
        assert on(r.linked_from, own), company
        assert r.moved_to == MOVED.get(company, ""), company
        assert not r.sends_to or not on(r.sends_to, own), company  # only what has to be listed
        assert re.fullmatch(ADDRESS, r.url)


def test_left_out_of_the_records():
    """A company that asks for its form to be done by hand, sales and contact forms, a form on a
    host anybody can use, and those with no link to the form on the company's own site."""
    for company in (
        "ukphonebook",
        "databaseusa",
        "searchbug",
        "truepeoplesearch-net",
        "affinity-solutions",
        "intelius",
    ):
        assert company not in records.records()


def _brokers():
    from stealth.registry.loader import load_registry

    return load_registry().values()
