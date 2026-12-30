"""Made-up companies' web forms for the tests: pages on 127.0.0.1, and a window with no browser."""

import contextlib
import ssl
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

import pytest

from stealth.cases import engine
from stealth.core.errors import StealthError
from stealth.forms import flow
from stealth.forms.plan import Field, Seen
from stealth.forms.window import FormWindow
from stealth.registry.loader import Broker, Selection
from stealth.scan.assisted import NoBrowser

THANKS = "Thank you, your request has been received"
BASE = """<label>Full name<input name=name required></label>
<label>Email<input type=email name=email required></label>"""


def removal(extra="", button="<button>Submit request</button>", action="/submit", more=""):
    """A plain removal form, with anything a test wants added inside it or after it."""
    return f"""<!doctype html><title>Delete my data</title><h1>Deletion request</h1>
<form id=f action="{action}" method="post">{BASE}{extra}{button}</form>{more}"""


class Server:
    """Pages by path. Every request is kept, and each POST's fields."""

    def __init__(self):
        self.pages, self.hits, self.posts, self.redirects = {}, [], [], {}
        self.slow = {}  # seconds to keep a path waiting
        self.answer = None  # a test's own way of answering a POST
        self.serve = {}  # and, by path, a GET
        self.closing = Event()
        me = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def head(self, code=200, kind="text/html; charset=utf-8", **headers):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Access-Control-Allow-Origin", "*")
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()

            def html(self, text, code=200):
                self.head(code)
                self.wfile.write(text.encode())

            def go(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", "replace")
                path = urlsplit(self.path).path
                me.hits.append((self.command, self.path, body))
                me.closing.wait(me.slow.get(path, 0))
                if path in me.redirects:
                    code, to = me.redirects[path]
                    self.head(code, Location=to)
                    return
                if self.command == "POST":
                    me.posts.append((path, parse_qs(body, keep_blank_values=True)))
                    if me.answer:
                        me.answer(self)
                        return
                elif path in me.serve:
                    me.serve[path](self)
                    return
                kind = "text/javascript" if path.endswith(".js") else "text/html; charset=utf-8"
                self.head(kind=kind)
                text = me.pages.get(path, THANKS if self.command == "POST" else "")
                self.wfile.write(text.encode())

            do_GET = do_POST = do_HEAD = go

            def do_OPTIONS(self):
                self.send_response(204)
                for header in ("Origin", "Headers", "Methods"):
                    self.send_header(f"Access-Control-Allow-{header}", "*")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)

    def tls(self, folder):
        """Serve HTTPS instead, with a certificate nobody has vouched for."""
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "orbit.example")])
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(1)
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .sign(key, hashes.SHA256())
        )
        pem = folder / f"{self.port}.pem"
        pem.write_bytes(
            cert.public_bytes(serialization.Encoding.PEM)
            + key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(pem)
        self.server.socket = context.wrap_socket(
            self.server.socket, server_side=True, do_handshake_on_connect=False
        )
        return self

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.closing.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def seen_details(self):
        """Requests that carried anything Stealth typed."""
        return [h for h in self.hits if any(w in h[1] + h[2] for w in ("example.org", "Test"))]


def broker(key="orbit", tier="core", category="people-search", region="UK", form_url=None):
    return Broker(
        key,
        key.title(),
        f"{key}.example",
        region,
        category,
        "form",
        None,
        form_url or f"https://{key}.example/remove",
        "",
        "",
        "",
        ("uk-gdpr",),
        tier,
        1.0,
    )


def case_for(profile, b, tier="core"):
    return engine._create_for(profile, Selection(b, tier), hold=True)


def prepared(profile, case, window, brokers):
    try:
        return flow.prepare(profile, case, window, brokers)
    except NoBrowser:
        pytest.skip("no Edge or Chrome on this machine")


def sent(profile, item, window, actor="you"):
    """Send, whichever way a problem is reported."""
    try:
        return flow.send(profile, item, window, actor=actor)
    except StealthError as exc:
        return flow.Outcome(False, exc.message)


class FakeWindow(FormWindow):
    """The flow's own logic with no browser. `sent` collects what would have been posted."""

    sent: ClassVar[list] = []
    opened: ClassVar[list] = []

    def __init__(self, page=THANKS, robot=False, error=None, picture_fails=False, fields=None):
        super().__init__()
        self.page, self.robot, self.error = page, robot, error
        self.picture_fails, self.done, self.fields = picture_fails, False, fields

    def open(self, url):
        if not self.accepts(url):
            raise StealthError("not approved")
        FakeWindow.opened.append(url)
        self.url = url

    def read(self):
        return Seen(
            self.url,
            self.url,
            "POST",
            self.fields or [Field("a", "Name"), Field("e", "Email")],
            {"b": "Submit"},
            robot_check=self.robot,
        )

    def fill(self, plan):
        pass

    def picture(self):
        if self.done and self.picture_fails:
            raise StealthError("The window has closed.")
        return b"\x89PNG-picture"

    def result(self):
        return self.url, "Removal form"

    def hand_over(self, plan):
        self.passed = 0

    def answer(self):
        return self.url, self.page

    def send(self, plan):
        self.done = True
        FakeWindow.sent.append((self.url, dict(plan.values)))
        if self.error:
            raise self.error
        return self.url, self.page


@contextlib.contextmanager
def fake_window(**kw):
    window = FakeWindow(**kw)
    try:
        yield window
    finally:
        window.close()
