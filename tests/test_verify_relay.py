"""Confirmation visits with fake DNS and transport, or loopback TLS only."""

import socket
import ssl
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from stealth.inbox import verify as v
from stealth.inbox.verify import Response

# These prove the feature itself, which this version holds back: see held_back_features_on.
pytestmark = pytest.mark.usefixtures("held_back_features_on")

FETCH = v._fetch
TRACK = "https://click.test/t?secret=abc"
OWN = "https://company.test/verify?secret=abc"
DOM = {"company.test"}
OK = Response(200, "Your request has been confirmed.")
FORM = (
    '<form method=post action="/finish"><input type=hidden name=id value="a&amp;b">'
    "<button>Confirm my request</button></form>"
)


@pytest.fixture
def visit(monkeypatch):
    monkeypatch.setattr(v, "_NO_SITE", tuple(x for x in v._NO_SITE if x != "test"))

    monkeypatch.setattr(v, "RELAYS", v.RELAYS | {"click.test"})

    def run(*answers, urls=(OWN,), resolve=lambda _: ["8.8.8.8"], proven=True, headers=None):
        calls = []

        def fetch(req):
            calls.append(req)
            assert len(calls) <= len(answers)
            return answers[len(calls) - 1]

        result = v.follow(
            urls, DOM, headers, proven=proven, confident=True, fetch=fetch, resolve=resolve
        )
        assert "secret" not in str(result.hops) + result.why
        assert len({r.url for r in calls}) == len(calls)
        return result, calls

    return run


def test_test_suffix_refused_before_dns():
    assert not v.follow([OWN], DOM, proven=True).done


def test_tracker(visit):
    result, calls = visit(
        Response(302, location=OWN), OK, urls=[TRACK, "https://cdn.test/logo.png"]
    )
    assert result.done and result.hops == ("https://click.test", "https://company.test")
    assert [r.url for r in calls] == [TRACK, OWN]


@pytest.mark.parametrize("start", [TRACK, OWN])
@pytest.mark.parametrize(
    "target",
    [
        "https://other.test/",
        "http://company.test/",
        "https://x@company.test/",
        "https://company.test:444/",
    ],
)
def test_bad_redirect(visit, start, target):
    result, calls = visit(Response(301, location=target), urls=[start])
    assert not result.done and len(calls) == 1
    if "other" in target:
        assert "other.test" in result.why


def test_limits(visit):
    result, calls = visit(*(Response(303, location=f"/{i}") for i in range(6)))
    assert len(calls) == 6 and "too many" in result.why
    result, calls = visit(Response(307, location=OWN + "#again"))
    assert len(calls) == 1 and not result.done


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "::1",
        "fc00::1",
        "::ffff:10.0.0.1",
        "100.64.0.1",
        "64:ff9b::a00:1",
        "224.0.0.1",
        "::",
        "240.0.0.1",
    ],
)
def test_private(visit, address):
    result, calls = visit(resolve=lambda _: ["8.8.8.8", address])
    assert not calls and "private" in result.why


@pytest.mark.parametrize(
    "host", ["8.8.8.8", "localhost", "intranet", "a.local", "a.home", "a.internal"]
)
def test_host(visit, host):
    assert not visit(urls=[f"https://{host}/verify"])[0].done


def test_pinning(visit):
    answers = iter(["8.8.8.8", "127.0.0.1"])
    result, calls = visit(OK, resolve=lambda _: [next(answers)])
    assert result.done and calls[0].address == "8.8.8.8" and next(answers) == "127.0.0.1"


def test_sender_and_ambiguity(visit):
    headers = EmailMessage()
    headers["Authentication-Results"] = "mx.test; dkim=fail"
    assert not visit(headers=headers)[0].done
    assert not visit(proven=False)[0].done
    assert not visit(urls=[TRACK, OWN])[0].done


@pytest.mark.parametrize(
    "text",
    [
        '<meta http-equiv=refresh content="0;url=/finish">',
        '<script>location="/finish"</script>',
        *(x + " Confirmed " + FORM for x in ["reCAPTCHA", "hCaptcha", "Turnstile"]),
    ],
)
def test_no_browser_or_robot(visit, text):
    result, calls = visit(Response(200, text))
    assert not result.done and not result.pressed and len(calls) == 1


@pytest.mark.parametrize(
    "html",
    [
        FORM * 2,
        FORM.replace("post", "get"),
        FORM.replace("/finish", "https://sub.company.test/finish"),
        FORM.replace("Confirm my request", "Confirm my request and subscribe"),
        FORM.replace("Confirm my request", "Yes, delete everything"),
        *(FORM.replace("a&amp;b", x) for x in ["consent", "opt_in", "terms", "offers", "partners"]),
        FORM.replace("Confirm my request", "Continue"),
        FORM.replace("/finish", "http://company.test/finish"),
        FORM.replace("/finish", "https://evil.test/"),
        FORM.replace("hidden", "text"),
        FORM.replace("hidden", "checkbox checked"),
        FORM.replace("hidden", "email"),
        FORM.replace("<button>", '<button formaction="https://evil.test">'),
    ],
)
def test_uncertain(visit, html):
    result, calls = visit(Response(200, html))
    assert "isn't sure" in result.why and not result.pressed and len(calls) == 1


def test_press(visit):
    result, calls = visit(Response(200, FORM), OK)
    assert result.done and result.pressed and len(calls) == 2
    assert calls[1].method == "POST" and calls[1].body == b"id=a%26b"


def test_never_repeat(visit):
    result, calls = visit(Response(200, FORM), Response(200, FORM))
    assert result.pressed and not result.done and len(calls) == 2


def contexts(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "company.test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(h) for h in ["company.test", "click.test"]]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    path = tmp_path / "server.pem"
    path.write_bytes(
        pem
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(path)
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.load_verify_locations(cadata=pem.decode("ascii"))
    return server, client


@pytest.mark.parametrize(
    "allow,landing,encoding",
    [
        (False, OWN, "identity"),
        (True, OWN, "identity"),
        (True, "https://other.test/", "identity"),
        (True, OWN, "gzip"),
    ],
)
def test_loopback_tls(visit, tmp_path, monkeypatch, allow, landing, encoding):
    server, client = contexts(tmp_path)
    requests = []
    names = []
    server.set_servername_callback(lambda sock, name, ctx: names.append(name))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.headers)
            first = self.headers["Host"] == "click.test"
            self.send_response(302 if first else 200)
            if first:
                self.send_header("Location", landing)
                self.send_header("Set-Cookie", "a=b")
            else:
                self.send_header("Content-Encoding", encoding)
                self.send_header("Content-Type", "text/html; charset=utf-7")
            self.end_headers()
            self.wfile.write(b"Your request has been confirmed. +/invalid")

    with HTTPServer(("127.0.0.1", 0), Handler) as a, HTTPServer(("127.0.0.1", 0), Handler) as b:
        servers = [a, b]
        ports = iter(s.server_port for s in servers)
        connect = socket.socket.connect

        def local(sock, address):
            assert address == ("127.0.0.1", 443)
            return connect(sock, ("127.0.0.1", next(ports)))

        monkeypatch.setattr(socket.socket, "connect", local)
        monkeypatch.setattr(v.tls, "context", lambda: client)
        if allow:
            monkeypatch.setattr(v, "_public", lambda ip: ip == "127.0.0.1")
        threads = []
        for s in servers:
            s.socket = server.wrap_socket(s.socket, server_side=True)
            thread = Thread(target=s.serve_forever, args=(0.02,), daemon=True)
            threads.append(thread)
            thread.start()
        try:
            result = v.follow(
                [TRACK],
                DOM,
                proven=True,
                confident=True,
                fetch=FETCH,
                resolve=lambda _: ["127.0.0.1"],
            )
        finally:
            for s in servers:
                s.shutdown()
            for thread in threads:
                thread.join()
    assert result.done == (allow and landing == OWN and encoding == "identity")
    assert names == (
        ["click.test", "company.test"]
        if allow and landing == OWN
        else ["click.test"]
        if allow
        else []
    )
    assert [h["Host"] for h in requests] == names
    for h in requests:
        assert not {"cookie", "referer", "authorization"}.intersection(k.lower() for k in h)
        assert h["Accept-Encoding"] == "identity"
        assert h["User-Agent"] == v.USER_AGENT and h["Accept"] == "text/html"


@pytest.mark.parametrize("done", [True, False])
def test_event_has_origins_only(visit, monkeypatch, done):
    from types import SimpleNamespace

    from stealth.inbox import classifier, processor

    payloads = []
    answers = iter(
        [Response(302, location=OWN), Response(200, FORM), OK if done else Response(403)]
    )
    monkeypatch.setattr(v, "_resolve", lambda host: ["8.8.8.8"])
    monkeypatch.setattr(v, "_fetch", lambda req: next(answers))

    def record(*args, **kwargs):
        assert "secret" not in repr(args) + repr(kwargs)
        payloads.append(kwargs)

    monkeypatch.setattr(processor.autopilot, "record", record)
    monkeypatch.setattr(processor.events, "append", record)
    reading = classifier.Classification(classifier.VERIFY_LINK, True, urls=(TRACK,))
    case = SimpleNamespace(status=processor.Status.SENT, id=123, broker_name="Company")
    assert (
        processor._verified(
            SimpleNamespace(conn=None),
            case,
            reading,
            True,
            EmailMessage(),
            DOM,
            None,
            processor.InboxReport(),
        )
        == done
    )
    assert payloads[0]["hops"] == (
        "https://click.test",
        "https://company.test",
        "https://company.test",
    )
    assert payloads[0]["pressed"] is True


def test_submit_never_replayed(visit):
    result, calls = visit(Response(200, FORM), Response(307, location="/again"))
    assert result.pressed and not result.done and len(calls) == 2


def test_hidden_marketing(visit):
    result, calls = visit(Response(200, FORM.replace("name=id", "name=marketing")))
    assert not result.pressed and len(calls) == 1


def test_never_press_after_confirmation(visit):
    result, calls = visit(Response(200, "Your request has been confirmed." + FORM))
    assert result.done and not result.pressed and len(calls) == 1


def test_button_is_not_proof(visit):
    html = FORM.replace("Confirm my request", "Complete my request")
    result, calls = visit(Response(200, html), Response(200, "Pending"))
    assert not result.done and result.pressed and len(calls) == 2


def test_limit_per_hop(visit):
    result, calls = visit(Response(302, "x" * (v.MAX_BYTES + 1), OWN), urls=[TRACK])
    assert not result.done and len(calls) == 1 and "too large" in result.why


def test_overall_deadline(visit, monkeypatch):
    from types import SimpleNamespace

    now = 0
    monkeypatch.setattr(v, "time", SimpleNamespace(monotonic=lambda: now))

    def slow(host):
        nonlocal now
        now += 16
        return ["8.8.8.8"]

    result, calls = visit(Response(302, location=OWN), urls=[TRACK], resolve=slow)
    assert not result.done and len(calls) == 1 and "too long" in result.why


def test_unknown_before_dns(visit):
    result, calls = visit(urls=["https://sendgrid.net.other.test/t"], resolve=pytest.fail)
    assert not calls
    assert result.why == (
        "the link goes through sendgrid.net.other.test, which Stealth doesn't know"
    )


@pytest.mark.parametrize("relay", ["a.sendgrid.net", "eu.awstrack.me", "custom.test"])
def test_allowed_relay(visit, relay):
    answers = iter([Response(302, location=OWN), OK])
    assert v.follow(
        [f"https://{relay}/t"],
        DOM,
        proven=True,
        confident=True,
        relays=["custom.test"],
        resolve=lambda _: ["8.8.8.8"],
        fetch=lambda _: next(answers),
    ).done


@pytest.mark.parametrize("domain", ["github.io", "tenant.pages.dev", "xn--bcher-kva.de"])
def test_exact_only(domain):
    assert v.safe_url(f"https://{domain}/confirm", {domain})
    assert not v.safe_url(f"https://child.{domain}/confirm", {domain})
    assert not v.safe_url("https://xn--bcher-kva.company.com/", {"company.com"})


def test_vouch_is_only_enough_for_direct_get(visit):
    headers = EmailMessage()
    headers["Authentication-Results"] = "mx; dkim=pass header.d=company.test"
    assert visit(OK, headers=headers, proven=False)[0].done
    assert not visit(urls=[TRACK], headers=headers, proven=False)[1]
    result, calls = visit(Response(200, FORM), headers=headers, proven=False)
    assert not result.pressed and len(calls) == 1


@pytest.mark.parametrize(
    "text",
    [
        "Thank you for visiting",
        "Click here when your request is confirmed",
        "Your request is confirmed. Invalid link.",
        "Your request is complete but pending",
        "Confirmed",
        "Success",
        "Your request has not been verified",
    ],
)
def test_negative_even_after_post(visit, text):
    result, calls = visit(Response(200, FORM), Response(200, text))
    assert result.pressed and not result.done and len(calls) == 2


@pytest.mark.parametrize(
    "marker",
    [
        "grecaptcha",
        "hcaptcha.com",
        "cf-chl",
        "challenges.cloudflare.com",
        "arkoselabs",
        "geetest",
        "datadome",
        "captcha-delivery.com",
        "perimeterx",
        "press and hold",
        "aws-waf-token",
        "_abck challenge",
        "verify you are human",
        "unusual traffic",
        "security check",
    ],
)
def test_robot_veto(visit, marker):
    for body in (FORM, OK.text):
        result, calls = visit(Response(200, marker + " " + body))
        assert not result.done and not result.pressed and len(calls) == 1


def test_post_timeout(visit):
    methods = []

    def fetch(req):
        methods.append(req.method)
        if req.method == "POST":
            raise TimeoutError
        return Response(200, FORM)

    result = v.follow([OWN], DOM, proven=True, fetch=fetch, resolve=lambda _: ["8.8.8.8"])
    assert methods == ["GET", "POST"]
    assert result.pressed and "may or may not have gone" in result.why
