"""Reading a company's website: only public sites, every redirect checked, a bounded effort."""

import socket

import pytest

from stealth.core.errors import StealthError
from stealth.custom import policy_fetch
from stealth.custom.policy_fetch import Page, _Reply, look_up, public_address

PUBLIC = "93.184.216.34"


def resolves(monkeypatch, table):
    def getaddrinfo(host, port, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (table[host], port))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def no_connections(monkeypatch):
    made = []

    def connect(address, *args, **kwargs):
        made.append(address)
        raise OSError("refused by the test")

    monkeypatch.setattr(socket, "create_connection", connect)
    return made


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "192.168.1.1",
        "169.254.169.254",
        "::1",
        "::ffff:127.0.0.1",
        "0.0.0.0",
    ],
)
def test_a_site_that_is_really_this_computer_or_the_home_network_is_never_contacted(
    monkeypatch, address
):
    resolves(monkeypatch, {"intranet.test": address})
    made = no_connections(monkeypatch)
    with pytest.raises(StealthError, match="isn't a public website"):
        policy_fetch.http_get("https://intranet.test/privacy")
    assert made == []  # refused before anything was sent


def test_private_and_public_addresses_are_told_apart():
    assert public_address(PUBLIC) and public_address("2606:2800:220:1:248:1893:25c8:1946")
    for private in ("127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.0.10", "fe80::1", "fd00::1"):
        assert not public_address(private)


def answers(monkeypatch, replies):
    """Fake the one-request step; record which host and address each request went to."""
    sent = []

    def send(host, address, target, context):
        sent.append((host, address, target))
        return replies[(host, target)]

    monkeypatch.setattr(policy_fetch, "_send", send)
    return sent


def test_a_redirect_to_this_computer_is_refused_before_it_is_followed(monkeypatch):
    resolves(monkeypatch, {"company.test": PUBLIC, "inside.test": "127.0.0.1"})
    sent = answers(
        monkeypatch,
        {("company.test", "/privacy"): _Reply(302, "https://inside.test/admin/restart", "")},
    )
    with pytest.raises(StealthError, match="isn't a public website"):
        policy_fetch.http_get("https://company.test/privacy")
    assert sent == [("company.test", PUBLIC, "/privacy")]  # nothing went to inside.test


def test_a_redirect_to_plain_http_is_refused(monkeypatch):
    resolves(monkeypatch, {"company.test": PUBLIC})
    sent = answers(
        monkeypatch, {("company.test", "/"): _Reply(301, "http://company.test:8080/x", "")}
    )
    with pytest.raises(StealthError, match="only reads websites over HTTPS"):
        policy_fetch.http_get("https://company.test/")
    assert len(sent) == 1


def test_an_ordinary_redirect_is_followed_and_the_last_address_reported(monkeypatch):
    resolves(monkeypatch, {"company.test": PUBLIC, "www.company.test": PUBLIC})
    sent = answers(
        monkeypatch,
        {
            ("company.test", "/privacy"): _Reply(301, "https://www.company.test/privacy/?a=1", ""),
            ("www.company.test", "/privacy/?a=1"): _Reply(200, None, "<p>Our policy</p>"),
        },
    )
    page = policy_fetch.http_get("https://company.test/privacy")
    assert page == Page("https://www.company.test/privacy/?a=1", 200, "<p>Our policy</p>")
    assert [host for host, _address, _target in sent] == ["company.test", "www.company.test"]


def test_redirects_that_never_end_are_given_up_on(monkeypatch):
    resolves(monkeypatch, {"company.test": PUBLIC})
    sent = answers(monkeypatch, {("company.test", "/"): _Reply(302, "/", "")})
    with pytest.raises(StealthError, match="round in circles"):
        policy_fetch.http_get("https://company.test/")
    assert len(sent) == policy_fetch.MAX_REDIRECTS + 1


def test_a_missing_page_is_reported_not_raised(monkeypatch):
    resolves(monkeypatch, {"company.test": PUBLIC})
    answers(monkeypatch, {("company.test", "/gone"): _Reply(404, None, "<p>secret</p>")})
    assert policy_fetch.http_get("https://company.test/gone") == Page(
        "https://company.test/gone", 404, ""
    )


def test_a_site_full_of_dead_links_cannot_keep_stealth_busy():
    links = "".join(f'<a href="/privacy-{n}">Privacy policy {n}</a>' for n in range(2000))
    asked = []

    def fetch(url):
        asked.append(url)
        if url == "https://busy.test/":
            return Page(url, 200, f"<title>Busy</title>{links}")
        return Page(url, 404, "")

    look_up("busy.test", fetch)
    assert len(asked) <= policy_fetch.MAX_ATTEMPTS + 1  # the pages, and robots.txt
