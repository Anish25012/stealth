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

from stealth.cases import engine
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp, reply_to
from stealth.inbox import verify as v
from stealth.inbox.processor import process_inbox
from stealth.inbox.verify import Response
from tests.helpers import checked_by_gmail, email_broker, form_broker, read_with_gmail, registry
from tests.test_lifecycle import START, World, at, go_to

# These prove the feature itself, which this version holds back: see held_back_features_on.
pytestmark = pytest.mark.usefixtures("held_back_features_on")

FETCH = v._fetch
TRACK = "https://click.test/t?secret=abc"
OWN = "https://company.test/verify?secret=abc"
DOM = {"company.test"}
OK = Response(200, "Your request has been confirmed.")
BARE = (  # a button, and not a word on the page about what it confirms
    '<form method=post action="/finish"><input type=hidden name=id value="a&amp;b">'
    "<button>Confirm my request</button></form>"
)
FORM = "<h1>Confirm your removal request</h1>" + BARE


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
    # Another button, at another address: nothing but the rule stops it being pressed as well.
    second = Response(200, FORM.replace("/finish", "/finish-again"))
    result, calls = visit(Response(200, FORM), second, OK)
    assert result.pressed and not result.done and len(calls) == 2


def test_a_page_is_never_visited_twice(visit):
    there = Response(302, location="/verify/2")
    result, calls = visit(there, Response(302, location=OWN), OK)
    assert not result.done and len(calls) == 2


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


@pytest.fixture
def world(profile, monkeypatch):
    """An inbox on Gmail, and a web to visit: `world.answers` in order, `world.asked` for."""
    monkeypatch.setattr(v, "_NO_SITE", tuple(x for x in v._NO_SITE if x != "example"))
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(email_broker("acme"), form_broker("formco")))
        read_with_gmail(profile)
        profile.save_settings(autopilot=True, auto_complaints=False)
        w.answers, w.asked = [], []

        def fetch(request):
            w.asked.append((request.method, request.url))
            return w.answers.pop(0)

        monkeypatch.setattr(v, "_resolve", lambda _host: ["8.8.8.8"])
        monkeypatch.setattr(v, "_fetch", fetch)
        w.cycle()
        yield w


CLICK = "To confirm your removal request, please click the link below:\n\n{}\n\nThanks."
HUBSPOT = "https://d2x4q04.na1.hubspotlinks.com/Ctc/GH+113/d2x4Q04/7Qm2"
ACME = "https://acme.example/verify?secret=abc"
FORMCO = "https://formco.example/verify?secret=abc"


def add_reply(world, link):
    letter = world.sent_to("privacy@acme.example").data
    raw = reply_to(letter, "privacy@acme.example", CLICK.format(link), day=at(START))
    world.imap.add(checked_by_gmail(raw, "acme.example"))


def read(world):
    return process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)


@pytest.mark.parametrize("done", [True, False])
def test_event_has_origins_only(world, done):
    add_reply(world, HUBSPOT)
    landed = Response(302, location=ACME)
    world.answers = [landed, Response(200, FORM), OK if done else Response(403)]
    assert read(world).verified == (["acme Ltd"] if done else [])
    rows = events.for_case(world.profile.conn, world.case().id)
    (payload,) = [e["payload"] for e in rows if "hops" in e["payload"]]
    assert payload["hops"] == [
        "https://d2x4q04.na1.hubspotlinks.com",
        "https://acme.example",
        "https://acme.example",
    ]
    assert payload["pressed"] is True
    assert not any(x in repr(rows) for x in ("secret", "7Qm2", "GH+113", "/verify", "/finish"))


def test_a_web_form_companys_link_through_hubspot_is_followed(world):
    """192.com takes requests by web form only, so its email answers no letter of ours."""
    engine.form_done(world.profile, "formco")
    message = EmailMessage()
    message["From"], message["To"] = "noreply@formco.example", "test.person@example.org"
    message["Subject"], message["Message-ID"] = "Confirm your removal", "<1@formco.example>"
    message["Date"] = at(START)
    message.set_content(CLICK.format(HUBSPOT))
    world.imap.add(checked_by_gmail(message.as_bytes(), "formco.example"))
    world.answers = [Response(307, location="/events/x"), Response(302, location=FORMCO), OK]
    assert read(world).verified == ["formco Ltd"]
    assert [method for method, _url in world.asked] == ["GET"] * 3


@pytest.mark.parametrize("second", [HUBSPOT, HUBSPOT + "-another"])
def test_a_reminder_never_presses_the_button_again(world, second):
    """A tracking service gives each email a link of its own, so where it leads counts too."""
    landed = Response(302, location=ACME)
    world.answers = [landed, Response(200, FORM), OK, landed, Response(200, FORM), OK]
    add_reply(world, HUBSPOT)
    assert read(world).verified == ["acme Ltd"]
    add_reply(world, second)
    report = read(world)
    assert (report.verified, report.repeated, report.replies) == ([], ["acme Ltd"], [])
    assert [method for method, _url in world.asked].count("POST") == 1
    assert [url for _method, url in world.asked].count(ACME) == 1


def test_submit_never_replayed(visit):
    result, calls = visit(Response(200, FORM), Response(307, location="/again"))
    assert result.pressed and not result.done and len(calls) == 2


def test_hidden_marketing(visit):
    result, calls = visit(Response(200, FORM.replace("name=id", "name=marketing")))
    assert not result.pressed and len(calls) == 1


def test_a_page_that_says_done_and_still_has_a_button_is_neither(visit):
    result, calls = visit(Response(200, "Your request has been confirmed." + FORM))
    assert not result.done and not result.pressed and len(calls) == 1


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


def test_a_vouched_sender_alone_opens_nothing(visit):
    headers = EmailMessage()
    headers["From"] = "privacy@company.test"
    headers["Authentication-Results"] = "mx.google.com; dkim=pass header.d=company.test"
    for urls in ([OWN], [TRACK]):
        assert not visit(urls=urls, headers=headers, proven=False)[1]


def test_a_tracking_link_from_an_unknown_sender_is_not_looked_up(visit):
    headers = EmailMessage()  # it answers our letter, and nobody vouches for who wrote it
    result, calls = visit(urls=[TRACK], headers=headers, resolve=pytest.fail)
    assert not calls and "Stealth can only check who sent an email" in result.why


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


# Which button it is -------------------------------------------------------------------------------


def form(inner="", button="Confirm", action="/finish", attrs=""):
    return f"<form method=post action='{action}' {attrs}>{inner}<button>{button}</button></form>"


ASKS = "<h1>Confirm your removal request</h1>"
WRONG = {
    "cancels": "<h1>Cancel your deletion request</h1><p>Press to keep your data.</p>" + form(),
    "cancels, small print": ASKS + form("<p>This will withdraw your request.</p>"),
    "keeps": ASKS + form() + "<a href=/no>Keep my data</a>",
    "stops it": "<h1>Confirm to stop your removal request</h1>" + form(),
    "cancel action": ASKS + form(action="/deletion/cancel"),
    "cancel query": ASKS + form(action="/finish?do=cancelRequest"),
    "cancel field": ASKS + form("<input type=hidden name=action value=cancel_erasure>"),
    "stop field": ASKS + form("<input type=hidden name=action value=stop>"),
    "no field": ASKS + form("<input type=hidden name=remove value=no>"),
    "sentence field": ASKS + form("<input type=hidden name=a value='I agree to it all'>"),
    "subscribes": "<h1>Join our mailing list</h1><p>Confirm to get marketing emails.</p>" + form(),
    "subscribe action": ASKS + form(action="/newsletter/subscribe"),
    "opt-in field": ASKS + form("<input type=hidden name=emailOptIn value=1>"),
    "agrees": ASKS + form("<p>By pressing you agree to receive marketing from partners.</p>"),
    "account": "<h1>Create your account</h1><p>Confirm to delete ads.</p>" + form(),
    "account field": ASKS + form("<input type=hidden name=create_account value=1>"),
    "register action": ASKS + form(action="/register"),
    "password": ASKS + "<p>We'll send you a password.</p>" + form(),
    "pays": ASKS + "<h1>Pay now</h1>" + form(),
    "amount": ASKS + "<p>Removal costs \u00a39.99.</p>" + form(),
    "charge field": ASKS + form("<input type=hidden name=charge value=999>"),
    "hidden form": ASKS + form(attrs="style='display:none'"),
    "form in a hidden box": ASKS + "<div hidden>" + form() + "</div>",
    "hidden button": ASKS + form().replace("<button>", "<button class=hidden>"),
    "says nothing": form(),
    "says little": "<h1>Confirm your request</h1>" + form(button="Confirm my request"),
    "says it out of sight": f"<div hidden>{ASKS}</div>" + form(),
    "says it isn't": "<p>This does not confirm your removal request.</p>" + form(),
    "only if": "<p>Confirm if you never asked for a removal.</p>" + form(),
}


@pytest.mark.parametrize("name", WRONG)
def test_the_wrong_button_is_not_pressed(visit, name):
    result, calls = visit(Response(200, WRONG[name]))
    assert not result.pressed and not result.done and [c.method for c in calls] == ["GET"]


@pytest.mark.parametrize(
    "html",
    [
        "<p>Confirm your opt-out below.</p>" + form(),
        "<p>Please confirm that you want us to delete your data.</p>" + form(button="Yes, confirm"),
        "<p>Your data will be deleted when you press the button.</p>" + form(),
        "<p>Verify your email address to complete your erasure request.</p>"
        + form(button="Verify"),
        form(button="Confirm removal"),  # the button says it all
        ASKS + form("<input type=hidden name=_csrf value='aB3+/x9=='>"),
        ASKS + form() + "<footer>Registered in England. Company registration number 1.</footer>",
        "<div hidden>Subscribe to our newsletter</div>" + ASKS + form(),
    ],
)
def test_a_button_that_plainly_confirms_the_request_is_pressed(visit, html):
    result, calls = visit(Response(200, html), OK)
    assert result.done and result.pressed and [c.method for c in calls] == ["GET", "POST"]


def test_a_page_that_never_says_what_its_button_is_for_says_so(visit):
    why = visit(Response(200, BARE))[0].why
    assert why == "the page doesn't say what its button confirms, so Stealth didn't press it"


# After the button ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        ConnectionResetError(),
        TimeoutError(),
        Response(200, "Thanks!"),
        Response(500),
        Response(200, FORM),
        Response(200, "captcha"),
        Response(302, location="https://other.test/"),
    ],
    ids=str,
)
def test_once_pressed_every_message_says_so(visit, answer):
    def fetch(request):
        if request.method == "GET":
            return Response(200, FORM)
        if isinstance(answer, Exception):
            raise answer
        return answer

    result = v.follow([OWN], DOM, proven=True, fetch=fetch, resolve=lambda _: ["8.8.8.8"])
    assert result.pressed and not result.done
    said = "Stealth pressed the confirm button, but couldn't tell whether it worked: "
    assert result.why.startswith(said)
    if isinstance(answer, Exception):
        assert "it may or may not have gone" in result.why


# Hops inside one email service --------------------------------------------------------------------


def test_a_service_may_pass_the_link_along_inside_itself(visit):
    answers = [
        Response(307, location="/events/public/v1/encoded/track/x"),
        Response(302, location="https://b.hubspotlinks.com/y"),
        Response(302, location=OWN),
        OK,
    ]
    result, calls = visit(*answers, urls=["https://abc.eu1.hubspotlinks.com/Ctc/x"])
    assert result.done and len(calls) == 4


@pytest.mark.parametrize(
    "target",
    [
        "https://u1.ct.sendgrid.net/ls/click",  # another service
        "https://hubspotlinks.com.other.test/x",
        "http://b.hubspotlinks.com/y",
        "https://other.test/",
    ],
)
def test_a_service_cannot_pass_the_link_to_anyone_else(visit, target):
    result, calls = visit(Response(302, location=target), urls=["https://a.hubspotlinks.com/x"])
    assert not result.done and len(calls) == 1


def test_the_companys_site_cannot_pass_the_link_back(visit):
    result, calls = visit(
        Response(302, location=OWN),
        Response(302, location="https://click.test/again"),
        urls=[TRACK],
    )
    assert not result.done and len(calls) == 2


def test_hops_inside_a_service_count_towards_the_limit(visit):
    hops = [Response(302, location=f"/{i}") for i in range(6)]
    result, calls = visit(*hops, urls=[TRACK])
    assert len(calls) == 6 and "too many" in result.why


def test_every_hop_inside_a_service_is_looked_up_again(visit):
    answers = iter(["8.8.8.8", "10.0.0.1"])
    result, calls = visit(
        Response(302, location="https://b.click.test/y"),
        urls=[TRACK],
        resolve=lambda _: [next(answers)],
    )
    assert len(calls) == 1 and "private" in result.why
