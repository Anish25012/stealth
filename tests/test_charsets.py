"""An email or a website says which letters it uses, and may say anything. Made-up companies, no
network."""

import time

import pytest

from stealth.core.charsets import KNOWN, decoded
from stealth.custom import policy_fetch
from stealth_app import phone, views
from tests.test_email_notes import pages, text_of  # noqa: F401
from tests.test_inbox_safety import ME
from tests.test_lifecycle import START, at
from tests.test_phone import view  # noqa: F401
from tests.test_verify_relay import read, world  # noqa: F401

HALF = b"Hello +2AA- \\ud800 there"


def forged(charset, body):
    return (
        f"From: privacy@acme.example\r\nTo: {ME}\r\nSubject: Your request\r\n"
        f"Date: {at(START):%a, %d %b %Y %H:%M:%S} +0000\r\nMessage-ID: <1@acme.example>\r\n"
        f"Content-Type: text/plain; charset={charset}\r\nContent-Transfer-Encoding: 8bit\r\n\r\n"
    ).encode() + body


@pytest.mark.parametrize("charset", ["utf-7", "unicode_escape", "raw_unicode_escape", "idna"])
def test_half_a_letter_is_never_what_comes_out(charset):
    assert decoded(HALF, charset) == HALF.decode()


@pytest.mark.parametrize("charset", ["punycode", *sorted(KNOWN)])
def test_a_long_one_takes_no_time_to_speak_of(charset):
    began = time.process_time()
    decoded(b"a" * 5_000_000, charset).encode()
    decoded(bytes(range(256)) * 10_000, charset).encode()
    assert time.process_time() - began < 3


@pytest.mark.parametrize(
    ("charset", "words"),
    [
        ("ISO-8859-1", "café"),
        ("windows-1252", "it\u2019s"),
        ("utf-8", "it\u2019s"),
        ("shift_jis", "削除"),
    ],
)
def test_the_ones_in_real_use_are_read_as_what_they_are(charset, words):
    assert decoded(words.encode(charset), charset) == words


@pytest.mark.parametrize("charset", [None, "", "no-such-letters"])
def test_anything_else_is_read_as_utf_8(charset):
    assert decoded("it\u2019s".encode() + b"\xff", charset) == "it\u2019s�"


@pytest.mark.parametrize(
    ("charset", "body"),
    [("utf-7", HALF), ("unicode_escape", HALF), ("punycode", b"a" * 400_000)],
)
def test_an_email_in_odd_letters_doesnt_break_a_page(world, pages, charset, body):  # noqa: F811
    world.imap.add(forged(charset, body))
    read(world)
    (reply,) = [m for m in views.messages(world.profile, world.case()) if m["direction"] == "in"]
    began = time.process_time()
    for url in ("/cases/acme", f"/cases/acme/messages/{reply['id']}"):
        page = pages.get(url)
        assert page.status_code == 200 and body[:9].decode() in text_of(page)
    assert time.process_time() - began < 3


def test_an_email_in_older_letters_is_shown_as_it_was_written(world, pages):  # noqa: F811
    world.imap.add(forged("iso-8859-1", "Votre demande a été reçue".encode("iso-8859-1")))
    read(world)
    assert "Votre demande a été reçue" in text_of(pages.get("/cases/acme"))


def test_no_page_fails_on_half_a_letter(pages, view, monkeypatch):  # noqa: F811
    """Wherever it came from: the last thing that looks at a page before it goes."""
    monkeypatch.setattr(views, "regulator_wording", lambda _page, _where: "a\ud800b")
    assert pages.get("/help").text == "a?b"
    assert phone._page(view, "phone/code.html", title="a\ud800b").status_code == 200


class Answer:
    status = 200

    def __init__(self, charset, body):
        self.body, self.headers = body, self
        self.charset = charset

    def get(self, _name):
        return None

    def get_content_charset(self):
        return self.charset

    def read(self, _most):
        return self.body


class Conn:
    def __init__(self, *what):
        self.answer = Answer(*what)

    def request(self, *_args, **_kwargs):
        pass

    def getresponse(self):
        return self.answer

    def close(self):
        pass


def test_a_website_in_odd_letters_can_be_read_and_shown():
    title = b"<title>Acme " + HALF + b"</title>"
    for charset in ("utf-7", "unicode_escape"):
        assert policy_fetch._ask(Conn(charset, title), "/").text.encode() == title
    assert policy_fetch._ask(Conn("iso-8859-1", b"caf\xe9"), "/").text == "café"
    began = time.process_time()  # nothing is left running after it is given up on
    policy_fetch._ask(Conn("punycode", b"a" * 400_000), "/")
    assert time.process_time() - began < 1
