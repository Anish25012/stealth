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
    for private in (
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.0.10",
        "fe80::1",
        "fd00::1",
        "fec0::1",  # old site-local
        "fe80::1%eth0",
        "64:ff9b::7f00:1",  # NAT64 form of 127.0.0.1
        "2002:7f00:1::",  # 6to4 form of 127.0.0.1
    ):
        assert not public_address(private)


def answers(monkeypatch, replies):
    """Fake the one-request step; record which host and address each request went to."""
    sent = []

    def send(host, port, addresses, target):
        sent.append((host, addresses[0], target))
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


def test_a_redirect_with_a_nonsense_port_is_refused_plainly(monkeypatch):
    resolves(monkeypatch, {"company.test": PUBLIC})
    answers(monkeypatch, {("company.test", "/"): _Reply(302, "https://company.test:99999/x", "")})
    with pytest.raises(StealthError):  # never a bare ValueError: callers expect a StealthError
        policy_fetch.http_get("https://company.test/")


class FakeSocket:
    """Just enough of a TLS socket for one canned answer."""

    def __init__(self, answer):
        self.answer, self.sent = answer, b""

    def sendall(self, data):
        self.sent += data

    def makefile(self, *_args, **_kwargs):
        import io

        return io.BytesIO(self.answer)

    def close(self):
        pass


def wire(monkeypatch, answer, reachable=None):
    """Run the real request step over fake sockets. Returns what was dialled and wrapped."""
    from stealth.core import tls

    seen = {"dialled": [], "contexts": [], "names": []}
    sock = FakeSocket(answer)

    def connect(address, timeout=None):
        seen["dialled"].append(address)
        if reachable is not None and address[0] not in reachable:
            raise OSError("no route")
        return object()

    def wrap(self, raw, server_hostname=None, **_kwargs):
        seen["contexts"].append(self)
        seen["names"].append(server_hostname)
        return sock

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(type(tls.context()), "wrap_socket", wrap)
    seen["socket"] = sock
    return seen


def test_the_real_request_dials_the_checked_address_and_checks_the_sites_certificate(monkeypatch):
    resolves(monkeypatch, {"company.test": PUBLIC})
    seen = wire(monkeypatch, b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
    page = policy_fetch.http_get("https://company.test/privacy?x=1")
    assert page == Page("https://company.test/privacy?x=1", 200, "ok")
    assert seen["dialled"] == [(PUBLIC, 443)]  # the address that was checked, not the name
    assert seen["names"] == ["company.test"]  # the certificate must be the site's own
    assert type(seen["contexts"][0]).__module__.startswith("truststore")
    assert seen["socket"].sent.startswith(b"GET /privacy?x=1 HTTP/1.1\r\nHost: company.test\r\n")


def test_a_second_public_address_is_tried_when_the_first_does_not_answer(monkeypatch):
    other = "93.184.216.35"

    def getaddrinfo(host, port, **_kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (other, port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    seen = wire(monkeypatch, b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok", {other})
    assert policy_fetch.http_get("https://company.test/").text == "ok"
    assert seen["dialled"] == [(PUBLIC, 443), (other, 443)]


def test_an_error_page_is_reported_without_waiting_for_its_body(monkeypatch):
    resolves(monkeypatch, {"company.test": PUBLIC})
    # Says 1000 bytes follow and sends none: reading the body would fail or hang.
    wire(monkeypatch, b"HTTP/1.1 404 Not Found\r\nContent-Length: 1000\r\n\r\n")
    assert policy_fetch.http_get("https://company.test/gone") == Page(
        "https://company.test/gone", 404, ""
    )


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
