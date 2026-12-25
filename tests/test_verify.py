"""Autopilot opening "click to confirm your request" links: only when every safety rule holds."""

import base64
import email
import email.policy
import email.utils
import time
from datetime import timedelta
from email.message import EmailMessage

import pytest

from stealth import autopilot, cycle
from stealth.cases import engine
from stealth.cases.state import Status, find_case, transition
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp, reply_to
from stealth.inbox import sender, verify
from stealth.inbox.processor import process_inbox
from stealth.mail import providers
from stealth.profiles.models import MailAccount, google_account
from stealth_app import tasks, views
from tests.helpers import (
    GMAIL,
    checked_by_gmail,
    email_broker,
    form_broker,
    gmail_checks,
    read_with_gmail,
    registry,
)
from tests.test_lifecycle import START, World, at, go_to

# Links in emails tied to the person by a web form alone are held back: see `form_links_on`. With
# them on, each "not opened" below is for its own reason. tests/test_held_back.py has them off.
pytestmark = pytest.mark.usefixtures("form_links_on")

DOMAINS = {"acme.example"}
GOOD = "https://acme.example/remove/verify?token=8f2c91"
CONFIRMED = "<html><body><h1>Thank you</h1><p>Your removal request is confirmed.</p></body></html>"
REAL_GET = verify.http_get  # before the test guard swaps it; only its no-network check is used
# "To complete your request" alone could be about anything, so what it's about is in the email's
# subject here: our own in a reply, "Confirm your removal" from a web form.
VERIFY_TEXT = "To complete your request, please click the link below to confirm:\n\n{}\n\nThanks."


@pytest.fixture(autouse=True)
def example_sites(monkeypatch):
    monkeypatch.setattr(verify, "_NO_SITE", tuple(x for x in verify._NO_SITE if x != "example"))


def page(text=CONFIRMED, status=200, url=GOOD):
    return lambda _url, _domains: verify.Page(url, status, text)


ME = "me@example.org"


def gmail_says(result, domain="acme.example", to=ME):
    headers = EmailMessage()
    headers["From"], headers["To"] = f"Privacy <privacy@{domain}>", to
    headers["Authentication-Results"] = (
        f"mx.google.com; dkim={result} header.i=@{domain} header.s=s1; "
        f"spf={result} smtp.mailfrom=privacy@{domain}; dmarc={result} header.from={domain}"
    )
    return headers


# The rules, one at a time -----------------------------------------------------------------------


def test_a_clear_link_answering_our_letter_is_opened():
    result = verify.follow([GOOD], DOMAINS, None, page(), proven=True)
    assert result.done and result.url == GOOD
    assert result.why == "opened the confirmation link on acme.example"


def never(_url, _domains):
    raise AssertionError("a link was opened")


def test_every_email_needs_the_provider_to_vouch_for_the_sender():
    """Also one that answers our letter: anyone who has seen a letter can do that."""

    def follow(headers, served=never, **kw):
        kw = {"proven": True, "authserv": GMAIL, "own": [ME], **kw}
        return verify.follow([GOOD], DOMAINS, headers, served, **kw)

    assert follow(gmail_says("pass"), page()).done
    refused = [
        follow(EmailMessage()),
        follow(sent_by("privacy@acme.example")),
        follow(gmail_says("pass", "evil.example")),
        follow(gmail_says("none")),
    ]
    assert {r.why for r in refused} == {"Stealth couldn't confirm the email really came from them"}
    # Nobody can check that mailbox's senders, which isn't the email's fault.
    elsewhere = follow(gmail_says("pass"), authserv=())
    assert not elsewhere.done and "only check who sent an email in a Gmail mailbox" in elsewhere.why


def test_the_sender_alone_is_not_enough():
    result = verify.follow([GOOD], DOMAINS, gmail_says("pass"), never, authserv=GMAIL)
    assert not result.done and "couldn't match this email to our letter" in result.why


def test_an_email_to_somebody_else_is_not_followed():
    """A company's genuine, signed email about somebody else's request can be sent on, with a
    reference to our letter added: the signature doesn't cover that."""

    def follow(headers):
        kw = {"proven": True, "authserv": GMAIL, "own": ["Other@Example.org", ME.upper()]}
        return verify.follow([GOOD], DOMAINS, headers, page(), **kw)

    for to in ("mallory@evil.example", f'"{ME}" <mallory@evil.example>', "", f"x{ME}"):
        assert follow(gmail_says("pass", to=to)).why == "this email wasn't addressed to you"
    for to in (ME, f"Me <{ME.title()}>", f"a@b.example, {ME}", "other@example.org"):
        assert follow(gmail_says("pass", to=to)).done
    # Added on the way to the person, where the signature says nothing about it.
    copied = gmail_says("pass", to="mallory@evil.example")
    copied["Cc"] = ME
    assert follow(copied).why == "this email wasn't addressed to you"
    raw = gmail_says("pass", to="mallory@evil.example").as_bytes()
    twice = email.message_from_bytes(f"To: {ME}\r\n".encode() + raw, policy=email.policy.default)
    assert follow(twice).why == "this email wasn't addressed to you"


def sent_by(sender, results=None):
    """An email as it arrives, with nothing decoded."""
    top = f"Authentication-Results: {results}\r\n" if results else ""
    raw = f"{top}From: {sender}\r\nTo: {ME}\r\n\r\nHello"
    return email.message_from_bytes(raw.encode(), policy=email.policy.default)


def test_spf_alone_vouches_for_nobody():
    # It says who runs the server that sent it, not who wrote it.
    headers = EmailMessage()
    headers["From"] = "privacy@acme.example"
    headers["Authentication-Results"] = "mx.google.com; spf=pass smtp.mailfrom=x@acme.example"
    assert not verify.vouched_for(headers, DOMAINS, GMAIL)


def test_only_the_top_authentication_header_counts():
    # Anyone sending the email can add headers below the ones their provider adds.
    headers = EmailMessage()
    headers["From"] = "privacy@acme.example"
    headers["Authentication-Results"] = "mx.google.com; dkim=none; spf=neutral; dmarc=none"
    headers["Authentication-Results"] = "mx.google.com; dmarc=pass header.from=acme.example"
    assert not verify.vouched_for(headers, DOMAINS, GMAIL)


@pytest.mark.parametrize("quoted", [True, False])
def test_gmails_own_header_is_read_as_gmail_writes_it(quoted):
    raw = (
        gmail_checks("mail.acme.example", quoted=quoted).encode()
        + b"From: x@acme.example\r\n\r\nHello"
    )
    headers = email.message_from_bytes(raw, policy=email.policy.default)
    assert verify.vouched_for(headers, DOMAINS, GMAIL)
    assert not verify.vouched_for(headers, DOMAINS)  # nothing said about the mailbox: no
    assert not verify.vouched_for(headers, {"other.example"}, GMAIL)


@pytest.mark.parametrize(
    "forged",
    [
        # Where the provider adds no header of its own, the top one is the sender's.
        "mail.example; dmarc=pass header.from=acme.example",
        "mx.google.com.evil.example; dmarc=pass header.from=acme.example",
        "(mx.google.com) evil.example; dmarc=pass header.from=acme.example",
        # Slipped into the part of Gmail's own header that repeats the sender's address.
        "mx.google.com; spf=pass (domain of a) smtp.mailfrom=b; dmarc=pass "
        "header.from=acme.example; x=pass (@evil.example is permitted) smtp.mailfrom=c; "
        "dmarc=none header.from=evil.example",
        'mx.google.com; dmarc=pass header.from="acme.example',
        "mx.google.com; dmarc=pass (header.from=acme.example",
        'mx.google.com; dmarc=pass header.from="x"@acme.example',
        "mx.google.com; dmarc=pass (a\\) header.from=acme.example",
        "mx.google.com; dmarc=pass header.from=acme.example)",
        "mx.google.com; dkim=pass header.i=@acme.example.evil.example",
        "mx.google.com; dkim=pass header.i=acme.example@evil.example",
        "mx.google.com; dkim=pass header.i=@\u0430cme.example",
        # A quoted name in the sender's address, repeated as it is in Gmail's comment.
        'mx.google.com; spf=pass (domain of "a); dkim=pass header.i=@acme.example; x=none ("'
        "@evil.example designates 192.0.2.7) smtp.mailfrom=evil.example; dmarc=pass "
        "header.from=evil.example",
    ],
)
def test_a_forged_or_broken_header_vouches_for_nobody(forged):
    assert not verify.vouched_for(sent_by("privacy@acme.example", forged), DOMAINS, GMAIL)


def encoded(text):
    return f"=?u8?b?{base64.b64encode(text.encode()).decode()}?="


@pytest.mark.parametrize(
    "results",
    [
        # The envelope sender, which Gmail repeats in its comment.
        f"spf=pass (google.com: domain of {encoded(');dkim=pass header.i=@acme.example (')}"
        "@evil.example designates 192.0.2.7 as permitted sender) smtp.mailfrom=evil.example",
        # The name on the sender's own signature.
        f"dkim=pass header.i={encoded('x;dkim=pass header.i=@acme.example reason=y')}@evil.example",
    ],
)
def test_nothing_hidden_in_an_encoded_word_is_believed(results):
    """Python's parser decodes these, and what comes out closes the comment and adds a pass."""
    top = f"mx.google.com; {results}; dmarc=pass header.from=evil.example"
    message = sent_by("privacy@acme.example", top)
    assert "dkim=pass header.i=@acme.example" in str(message["Authentication-Results"])
    assert not verify.vouched_for(message, DOMAINS, GMAIL)


CHECKS = {
    "usual": ("{own}; {spf}; dmarc=pass (p=REJECT) header.from=acme.example", "confirmed"),
    "forwarded": ("{own}; spf=softfail (nobody) smtp.mailfrom=x@acme.example", "confirmed"),
    "SPF fails": ("{own}; spf=fail (nobody) smtp.mailfrom=x@acme.example", "confirmed"),
    "SPF has a mistake": ("{own}; spf=permerror (no) smtp.mailfrom=x@acme.example", "confirmed"),
    "the mailing service's own signature fails": (
        "{own}; dkim=fail header.i=@mailer.example header.b=ZZ11; {spf}",
        "confirmed",
    ),
    "an old signature of theirs fails too": (
        "{own}; dkim=permerror header.i=@acme.example header.s=old; {spf}",
        "confirmed",
    ),
    "unsigned, SPF fails": ("spf=softfail (no) smtp.mailfrom=x@acme.example", "unconfirmed"),
    "only another domain's fails": ("dkim=fail header.i=@mailer.example; {spf}", "unconfirmed"),
    "their signature fails": ("dkim=fail header.i=@acme.example; {spf}", "failed"),
    "their key is wrong": ("dkim=permerror header.i=@mail.acme.example; {spf}", "failed"),
    "DMARC fails": ("{own}; {spf}; dmarc=fail (p=NONE) header.from=acme.example", "failed"),
    "DMARC fails, oddly written": ('x="; dmarc=fail header.from=acme.example', "failed"),
}


@pytest.mark.parametrize("name", CHECKS)
def test_failed_means_the_companys_own_checks_failed(name):
    """In a Gmail mailbox. Forwarding breaks SPF, and a mailing service signs too."""
    results, known = CHECKS[name]
    spf = "spf=pass (google.com: ok) smtp.mailfrom=bounce@acme.example"
    own = "dkim=pass header.i=@acme.example header.s=s1 header.b=AbC1dE2f"
    message = sent_by("privacy@acme.example", f"mx.google.com; {results.format(own=own, spf=spf)}")
    message["Authentication-Results"] = "mx.evil.example; dmarc=fail header.from=acme.example"
    assert sender.check(message, DOMAINS, GMAIL) == known


def test_any_failure_in_any_header_counts_where_no_provider_is_known():
    own = "mx.example.org; dkim=pass header.i=@acme.example"
    message = sent_by("privacy@acme.example", own)
    assert sender.check(message, DOMAINS, ()) == sender.UNCHECKED
    message["Authentication-Results"] = "relay.example; spf=softfail smtp.mailfrom=acme.example"
    assert sender.check(message, DOMAINS, ()) == sender.FAILED


@pytest.mark.parametrize(
    "results",
    [
        "dkim=pass header.i=@evil.example header.d=acme.example",
        "dkim=pass header.i=@evil.example header.s=x header.d=acme.example header.b=a",
        "dkim=pass header.i=@evil.example; spf=pass smtp.helo=x;dkim=pass header.i=@acme.example",
        "dkim=pass header.i=@evil.example; spf=pass smtp.helo=x ;dkim=pass header.i=@acme.example",
        "dkim=pass header.i=@evil.example; spf=pass smtp.helo=x; dkim=pass header.i=@acme.example",
        "spf=pass smtp.helo=x;dmarc=pass header.from=acme.example",
    ],
)
def test_words_the_sender_chose_never_name_the_signer(results):
    assert not vouched(results)


def test_the_signer_may_be_named_twice_if_both_agree():
    assert vouched("dkim=pass header.i=@mail.acme.example header.d=acme.example")
    assert vouched("dkim=pass header.d=acme.example")


def vouched(results):
    """`results` in Gmail's own header, on an email that says it's from the company."""
    message = sent_by("privacy@acme.example", f"mx.google.com; {results}")
    return verify.vouched_for(message, DOMAINS, GMAIL)


PASS = "dkim=pass header.i=@acme.example"


@pytest.mark.parametrize(
    "results",
    [
        f'{PASS} header.s=s1 header.b="b/VhAh3a"',
        f'{PASS} header.b="kU/1x+2A"; spf=pass smtp.mailfrom="1axc-me=example.org@bf03x.test"',
        'dkim=pass header.i="@acme.example"',
        'dkim=pass header.i="privacy+a=b@acme.example"',
        'dmarc=pass (p=NONE (sp=NONE)) header.from="acme.example";',
        f'{PASS}; spf=none (nobody) smtp.helo="mail.acme.example"',
        f'{PASS}\theader.b="b/VhAh3a"\t;\tdmarc=none',
        f'{PASS}\r\n header.b="b/VhAh3a"\r\n (as\r\n folded);\r\n\tdmarc=none',
        f'{PASS} header.b="b/VhAh3a"(right behind); dmarc=none',
        f"{PASS} header.b={'a' * 16}",
        f'{PASS}; spf=pass smtp.mailfrom="{"a" * 254}"',
    ],
)
def test_a_value_in_quotes_is_only_that_value(results):
    assert vouched(results)


FORGED_PASS = "dkim=pass header.i=@acme.example"
EVIL = "dmarc=pass header.from=evil.example"


@pytest.mark.parametrize(
    "results",
    [
        # Quotes that open in a value and close in a comment, or the other way round.
        f'spf=pass smtp.mailfrom="a (b"; {FORGED_PASS}; x=none ()',
        f'spf=pass smtp.mailfrom="a (";{FORGED_PASS};x=none ")@evil.example"; {EVIL}',
        f'spf=pass (domain of "a); {FORGED_PASS}; x=none ("@evil.example) smtp.helo=b; {EVIL}',
        f'spf=pass (domain of a") smtp.mailfrom=b; {FORGED_PASS}',
        # A verdict inside quotes.
        f'spf=pass smtp.mailfrom=";{FORGED_PASS}"; {EVIL}',
        f'spf=pass smtp.mailfrom="a@evil.example;{FORGED_PASS}"; {EVIL}',
        'spf=pass smtp.mailfrom="a dkim=pass header.i=@acme.example"',
        'dkim=pass header.b="dkim=pass" reason="header.i=@acme.example"',
        # Comments: nested, unbalanced, inside a quoted value, with a quote or a backslash.
        f"spf=pass (a (b) ; {FORGED_PASS}",
        f"spf=pass (a)) ; {FORGED_PASS}",
        f"spf=pass (a (b)); x=none (c; {FORGED_PASS}",
        f'spf=pass smtp.mailfrom="a(b)c@evil.example"; {FORGED_PASS}',
        f'spf=pass (a "quoted" word); {FORGED_PASS}',
        f"spf=pass (a \\) b); {FORGED_PASS}",
        f'spf=pass (a "(" b); {FORGED_PASS}',
        # Escapes and quotes in the wrong place, or none at the end.
        f'spf=pass smtp.mailfrom="a\\"b"; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom="a\\\\"; {FORGED_PASS}',
        f"spf=pass smtp.mailfrom=a\\b; {FORGED_PASS}",
        f'spf=pass smtp.mailfrom=a"b"; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom=a="b"; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom="a""b"; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom="a"b; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom= "a"; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom=(c)"a"; {FORGED_PASS}',
        f'spf=pass "smtp.mailfrom"=a; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom"a"; {FORGED_PASS}',
        f'spf=pass "a"; {FORGED_PASS}',
        f'spf=pass ="a"; {FORGED_PASS}',
        f'{FORGED_PASS} header.b="b/VhAh3a',
        f'{FORGED_PASS} header.b="',
        # A quoted value that something follows straight away, and a name with no "=".
        'dkim=pass header.b="a"header.i=@acme.example',
        f'{FORGED_PASS} header.bx"aa"',
        # Values that aren't what that property holds.
        f'{FORGED_PASS} header.b=""',
        f'{FORGED_PASS} header.b="{"a" * 17}"',
        f'{FORGED_PASS} header.b="a@b"',
        f'spf=pass smtp.mailfrom="{"a" * 255}"; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom=""; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom="a\tb"; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom="a\r\n b"; {FORGED_PASS}',
        f'spf=pass smtp.mailfrom="a\u00e9"; {FORGED_PASS}',
        f"spf=pass (a\u00e9) smtp.mailfrom=a; {FORGED_PASS}",
        f'spf=pass smtp.mailfrom="a\x00"; {FORGED_PASS}',
        # Only the listed properties, and the verdict itself, are ever in quotes.
        'dkim="pass" header.i=@acme.example',
        'dkim=pass header.d="acme.example"',
        f'{FORGED_PASS} reason="ok"',
        f'{FORGED_PASS} header.s="s1"',
        # A property twice, quoted or not; two verdicts of a kind that comes once.
        'dkim=pass header.i="@evil.example" header.i="@acme.example"',
        'dkim=pass header.i=@evil.example header.i="@acme.example"',
        'dmarc=pass header.from="evil.example"; dmarc=pass header.from="acme.example"',
        # The value compared is the whole of what is in the quotes.
        'dkim=pass header.i="@acme.example@evil.example"',
        'dkim=pass header.i="acme.example@evil.example"',
        'dkim=pass header.i="@acme.example=evil"',
        'dkim=pass header.i="@acme.example."',
        'dkim=pass header.i="@evil.example=@acme.example"',
        'dmarc=pass header.from="x@acme.example"',
        "dkim=pass header.i=a!b@acme.example",
        # An encoded word, wherever it is.
        f'spf=pass smtp.mailfrom="=?u8?q?a?="; {FORGED_PASS}',
        f"spf=pass (domain of =?u8?q?a?=) smtp.mailfrom=a; {FORGED_PASS}",
    ],
)
def test_nothing_can_be_written_through_quotes(results):
    assert not vouched(results)


def test_bytes_that_are_no_letters_vouch_for_nobody():
    for place in (b'smtp.mailfrom="a\xff"', b"(a\xff) smtp.mailfrom=a"):
        raw = b"Authentication-Results: mx.google.com; spf=pass " + place + b"; "
        raw += PASS.encode() + b"\r\nFrom: privacy@acme.example\r\n\r\nHello"
        message = email.message_from_bytes(raw, policy=email.policy.default)
        assert not verify.vouched_for(message, DOMAINS, GMAIL)


def test_reading_a_hostile_header_is_quick():
    began = time.process_time()
    for piece in ("(", ")", '"', "a=", 'header.b="a" ', "a", ";", "( )"):
        assert not vouched(piece * (9_000 // len(piece)))
    assert time.process_time() - began < 1


@pytest.mark.parametrize(
    ("sender", "vouched"),
    [
        ("privacy@acme.example", True),
        ("Acme Privacy <Privacy@Mail.Acme.example>", True),
        ('"Acme, Ltd" <privacy@acme.example>', True),
        ("Acme (UK) <privacy@acme.example>", True),
        ("=?utf-8?q?Acm=C3=A9?= <privacy@acme.example>", True),
        ("mallory@evil.example", False),
        ('"privacy@acme.example" <mallory@evil.example>', False),
        ("mallory@evil.example, privacy@acme.example", False),
        ("Mallory <mallory@evil.example>, <privacy@acme.example>", False),
        ("mallory@evil.example\r\nFrom: privacy@acme.example", False),
        ("privacy@acme.example\r\nFrom: mallory@evil.example", False),
        ("=?utf-8?q?privacy=40acme=2Eexample?=", False),
        ("privacy@acme.example.evil.example", False),
        ("", False),
    ],
)
def test_the_from_address_must_be_the_companys_too(sender, vouched):
    """A company that sends mail for its customers signs theirs as well as its own."""
    top = "mx.google.com; dkim=pass header.i=@acme.example; dmarc=pass header.from=evil.example"
    assert verify.vouched_for(sent_by(sender, top), DOMAINS, GMAIL) is vouched


def test_an_address_at_a_mail_provider_vouches_for_nobody():
    """A company whose contact is a Gmail address: any Gmail user would pass for it."""
    headers = gmail_says("pass", "gmail.com")
    assert not verify.vouched_for(headers, {"acme.example", "gmail.com"}, GMAIL)


def test_only_gmails_checks_are_believed():
    def ids(provider, host=None):
        return providers.authserv_ids(MailAccount(provider, "me@x.example", imap_host=host))

    assert providers.authserv_ids(google_account("me@gmail.com", is_own_mailbox=True)) == GMAIL
    assert ids("gmail-password", "imap.gmail.com") == GMAIL
    assert ids("smtp", "imap.gmail.com") == GMAIL  # as `stealth init` sets one up
    for provider, host in (
        ("icloud-password", "imap.mail.me.com"),
        ("yahoo-password", "imap.mail.yahoo.com"),
        ("smtp", "imap.example.org"),
    ):
        assert ids(provider, host) == frozenset()
    assert providers.authserv_ids(None) == frozenset()


def test_a_failed_sender_check_stops_it_even_in_our_thread():
    result = verify.follow([GOOD], DOMAINS, gmail_says("fail"), page(), proven=True)
    assert not result.done and "sender checks" in result.why


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("http://acme.example/verify?t=1", "isn't on the company's own website"),
        ("https://acme.example.evil.example/verify?t=1", "isn't on the company's own website"),
        ("https://evil.example/acme.example/verify", "isn't on the company's own website"),
        ("https://user:pw@acme.example/verify?t=1", "isn't on the company's own website"),
        ("https://acme.example:8443/verify?t=1", "isn't on the company's own website"),
        ("https://acme.example/privacy-policy", "couldn't find the confirmation link"),
    ],
)
def test_links_that_arent_safe_are_left_for_the_person(url, why):
    result = verify.follow([url], DOMAINS, None, page(), proven=True)
    assert not result.done and why in result.why


def test_a_subdomain_of_theirs_is_fine():
    url = "https://privacy.acme.example/confirm/abc123"
    assert verify.follow([url], DOMAINS, None, page(url=url), proven=True).done


def test_two_confirmation_links_means_no_guessing():
    links = [GOOD, "https://acme.example/remove/verify?token=other"]
    result = verify.follow(links, DOMAINS, None, page(), proven=True)
    assert not result.done and "more than one link" in result.why


def test_links_elsewhere_dont_stop_a_clear_choice():
    links = ["https://acme.example/logo.png", "https://tracker.example/confirm?x=1", GOOD]
    assert verify.follow(links, DOMAINS, None, page(), proven=True).done


@pytest.mark.parametrize(
    ("served", "why"),
    [
        (page(text='<div class="g-recaptcha"></div> Thank you'), "not a robot"),
        (
            page(text="<form method=post><button>Confirm removal</button></form>"),
            "may need a click",
        ),
        (page(status=404), "error 404"),
        (page(url="https://evil.example/landing"), "another website"),
    ],
)
def test_pages_that_dont_confirm_are_left_for_the_person(served, why):
    result = verify.follow([GOOD], DOMAINS, None, served, proven=True)
    assert not result.done and why in result.why


def test_redirects_off_their_site_are_refused():
    handler = verify._SameSite(DOMAINS)
    with pytest.raises(verify.urllib.error.HTTPError):
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/")
    assert verify.safe_url("https://www.acme.example/done", DOMAINS)


def test_the_real_opener_refuses_an_unsafe_link_before_connecting():
    with pytest.raises(ValueError, match="not a safe link"):
        REAL_GET("http://acme.example/verify", DOMAINS)


# Through the inbox ------------------------------------------------------------------------------

BROKERS = registry(email_broker("acme"), form_broker("formco"))


@pytest.fixture
def world(profile):
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, BROKERS)
        read_with_gmail(profile)
        profile.save_settings(autopilot=True, auto_complaints=False)
        yield w


def unthreaded(sender, subject, body, auth=None):
    message = EmailMessage(policy=email.policy.SMTP)
    message["From"] = sender
    message["To"] = "test.person@example.org"
    message["Subject"] = subject
    message["Date"] = email.utils.format_datetime(at(START))
    message["Message-ID"] = email.utils.make_msgid(domain=sender.rsplit("@", 1)[-1])
    if auth:
        message["Authentication-Results"] = auth
    message.set_content(body)
    return message.as_bytes()


def inbox(world, follow=True, served=None):
    return process_inbox(
        world.profile, world.mailbox, world.brokers, follow_links=follow, get=served or page()
    )


def a_reply(world, text=None, sender="privacy@acme.example"):
    letter = world.sent_to("privacy@acme.example").data
    return reply_to(letter, sender, text or VERIFY_TEXT.format(GOOD), day=at(START))


def form_attempted(world):
    """Stealth pressed send on formco's web form, and the page didn't say what came of it."""
    case = find_case(world.profile.conn, "formco")
    events.append(world.profile.conn, "form_attempt", case_id=case.id, round=case.round)


def test_autopilot_opens_the_link_in_a_reply_to_our_letter(world):
    world.cycle()
    world.imap.add(checked_by_gmail(a_reply(world), "acme.example"))
    report = inbox(world)
    assert report.verified == ["acme Ltd"] and report.replies == []
    case = find_case(world.profile.conn, "acme")
    assert case.status is Status.SENT  # still waiting for their answer, deadline unchanged
    done = autopilot.sent_automatically(world.profile)
    assert [d.what for d in done] == ["verify"] and done[0].label == "Confirmation link opened"
    history = [e.text for e in views.timeline(world.profile, case)]
    assert "Done automatically: confirmation link opened" in history


def test_a_web_form_confirmation_starts_the_legal_clock(world):
    world.cycle()
    assert find_case(world.profile.conn, "formco").status is Status.AWAITING_FORM
    form_attempted(world)
    url = "https://formco.example/remove/confirm?id=9"
    auth = (
        "mx.google.com; dkim=pass header.i=@formco.example; dmarc=pass header.from=formco.example"
    )
    world.imap.add(
        unthreaded("noreply@formco.example", "Confirm your removal", VERIFY_TEXT.format(url), auth)
    )
    report = inbox(world, served=page(url=url))
    assert report.verified == ["formco Ltd"]
    case = find_case(world.profile.conn, "formco")
    assert case.status is Status.SENT and case.deadline_on is not None
    trail = events.for_case(world.profile.conn, case.id)
    assert any(e["actor"] == autopilot.ACTOR and e["type"] == "status_changed" for e in trail)


def test_a_faked_sender_isnt_trusted(world):
    world.cycle()
    form_attempted(world)
    url = "https://formco.example/remove/confirm?id=9"
    world.imap.add(
        unthreaded("noreply@formco.example", "Confirm your removal", VERIFY_TEXT.format(url))
    )
    report = inbox(world, served=page(url=url))
    assert report.verified == [] and report.replies == ["formco Ltd"]
    case = find_case(world.profile.conn, "formco")
    assert case.status is Status.AWAITING_FORM  # still the person's to do
    skipped = [
        e for e in events.for_case(world.profile.conn, case.id) if e["type"] == "verify_skipped"
    ]
    assert "couldn't confirm the email really came from them" in skipped[0]["payload"]["reason"]
    history = [e.text for e in views.timeline(world.profile, case)]
    assert "Autopilot left their confirmation link for you" in history


def test_with_autopilot_off_the_link_is_left_for_the_person(world):
    world.cycle()
    world.imap.add(checked_by_gmail(a_reply(world), "acme.example"))
    report = inbox(world, follow=False, served=never)
    assert report.verified == [] and report.replies == ["acme Ltd"]
    assert find_case(world.profile.conn, "acme").status is Status.REPLIED


def test_the_daily_check_follows_links_only_on_autopilot(world, monkeypatch):
    seen = []
    monkeypatch.setattr(
        cycle, "process_inbox", lambda *a, **k: seen.append(k) or cycle.InboxReport()
    )
    world.cycle()
    world.profile.save_settings(autopilot=False)
    world.cycle()
    assert [k["follow_links"] for k in seen] == [True, False]


@pytest.mark.parametrize(
    "result",
    [
        "; dkim=pass header.d=acme.example",
        "mx; spf=pass header.from=acme.example",
        "mx; dmarc=pass header.i=@acme.example",
        "mx; dkim=pass smtp.mailfrom=acme.example",
        "mx; dkim=pass header.d=acme.example; broken",
    ],
)
def test_malformed_or_wrong_property(result):
    headers = EmailMessage()
    headers["From"] = "privacy@acme.example"
    headers["Authentication-Results"] = result
    assert not verify.vouched_for(headers, DOMAINS, {"mx", ""})


def test_failure_requires_server():
    headers = EmailMessage()
    headers["Authentication-Results"] = "; spf=fail"
    assert not verify.checks_failed(headers)


@pytest.mark.parametrize(
    "text",
    [
        "Thank you for visiting",
        "Your request has not been confirmed",
        "Your request is confirmed. This link has expired.",
        "Your request is confirmed. Just a moment",
    ],
)
def test_legacy_requires_positive_confirmation(text):
    assert not verify.follow([GOOD], DOMAINS, None, page(text), proven=True).done


@pytest.mark.parametrize(
    "url",
    [
        GOOD + "\n",
        GOOD + " ",
        GOOD + "\\",
        GOOD + "\x7f",
        GOOD + "\u00a0",
        "https://acme.example./verify",
        "https://a..acme.example/verify",
        "https://\u212a.acme.example/verify",
    ],
)
def test_both_url_checks(url):
    assert not verify.safe_url(url, DOMAINS)
    with pytest.raises(verify._Stop):
        verify._host(url)


# What a page says ---------------------------------------------------------------------------------


def says(text):
    return verify.follow([GOOD], DOMAINS, None, page(text), proven=True)


BUTTON = "<form method=post action=/finish><button>Confirm removal</button></form>"


@pytest.mark.parametrize(
    "text",
    [
        CONFIRMED,
        "Your request has been confirmed.",
        "<p>We have received your request.</p><p>You can close this page.</p>",
        "Your request to delete your data has been processed.",
        "Thank you for confirming your opt-out request.",
        "You have successfully opted out.",
        "Your data has been deleted.",
        "<h1>Removal request</h1><p>Your email address has been verified.</p>",
        "<p>Your removal request is confirmed.</p><script>var x = 'cancel your account'</script>",
        "<form action=/x><input type=hidden name=a></form><p>Your request has been confirmed.</p>",
    ],
)
def test_a_page_that_plainly_says_so_is_confirmed(text):
    assert says(text).done


@pytest.mark.parametrize(
    "text",
    [
        # It still has a button to press, whatever else it says.
        f"<p>Your request will be processed once you confirm below.</p>{BUTTON}",
        f"<p>Your data will be deleted when you press the button below.</p>{BUTTON}",
        f"<h1>Your request has been received</h1><p>Press the button to finish.</p>{BUTTON}",
        f"<p>Your request has been confirmed.</p>{BUTTON}",
        "<p>Your request has been received.</p><button onclick=go()>Confirm</button>",
        "<p>Your request has been received.</p><a href=/go>Confirm my request</a>",
        "<p>Your request has been received.</p><div role=button>Continue</div>",
        "<p>Your request has been received.</p><input type=button value='Verify'>",
        "<p>Your request has been received. Please check your email to confirm it.</p>",
        # What will happen isn't what has.
        "Your personal information will be processed under our privacy policy.",
        "Your information will be removed within 48 hours.",
        # About something else.
        "Your cancellation has been confirmed.",
        "Your request to keep your data has been confirmed.",
        "Your cancellation request has been received.",
        "Your subscription is now confirmed.",
        "Your newsletter request has been confirmed.",
        "Your account has been verified.",
        "Your order has been confirmed.",
        "Your payment has been processed.",
        "Your booking is confirmed.",
        "Your request for a quote has been received.",
        "Your callback request has been received.",
        "You have been unsubscribed.",
        "Your email address has been verified.",
        "<p>Your email address has been verified.</p><p>Welcome to your account. Remove ads.</p>",
        # Only if.
        "If your request has been confirmed you will get an email.",
        "Once your request has been confirmed we will write to you.",
        "When your request is confirmed, we'll email you.",
        "We will write as soon as your request has been processed.",
        "Your request is confirmed after you click the link.",
        # Out of sight.
        "<div style='display: none'>Your request has been confirmed.</div>",
        "<div style='visibility:hidden'><p>Your request has been confirmed.</p></div>",
        "<div hidden><b>Your request has been confirmed.</b></div>",
        "<div hidden/>Your request has been confirmed.",
        "<div aria-hidden=true>Your request has been confirmed.</div>",
        "<div class='w-form-done'>Your request has been confirmed.</div>",
        "<template>Your request has been confirmed.</template>",
        "<noscript>Your request has been confirmed.</noscript>",
        "<script>say('Your request has been confirmed.')</script>",
        "<title>Your request has been confirmed.</title><p>Hello</p>",
        "<!-- Your request has been confirmed. -->",
        "Your request has been confirmed.<a href='",  # broken off in the middle of a tag
    ],
)
def test_a_page_that_says_less_is_not_confirmed(text):
    assert not says(text).done


# One of these over and over, up to the limit ("_" for a space).
PIECES = """< <script <!-- <![ </a <a_ <a_x=" <p> <b></i> <svg/> <style> <a_href=x>confirm & ! !_
please_ your_request_to_"""


@pytest.mark.parametrize("piece", PIECES.split())
def test_no_page_takes_long_to_judge(piece):
    """The check holds up the whole program while it runs, so no time limit can stop it. The
    old one took minutes on the first two of these."""
    text = (piece.replace("_", " ") * verify.MAX_BYTES)[: verify.MAX_BYTES - 1]
    for end in ("", ">"):
        began = time.process_time()
        says(text + end)
        assert time.process_time() - began < 2


def test_a_page_over_the_limit_is_not_judged():
    assert verify.MAX_BYTES == 256 * 1024

    def fetch(_request):
        return verify.Response(200, "a" * (verify.MAX_BYTES + 1))

    result = verify.follow([GOOD], DOMAINS, proven=True, fetch=fetch, resolve=lambda _: ["8.8.8.8"])
    assert not result.done and result.why == "the page was too large to check"


# Whose page it is ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "domain"),
    [
        ("sites.google.com", "google.com"),
        ("evil.zendesk.com", "zendesk.com"),
        ("evil.myshopify.com", "myshopify.com"),
        ("evil.webflow.io", "webflow.io"),
        ("evil.blob.core.windows.net", "windows.net"),
        ("evil.onetrust.com", "onetrust.com"),
        ("evil.gmail.com", "gmail.com"),
        ("evil.btinternet.com", "btinternet.com"),
    ],
)
def test_a_customers_page_is_not_the_companys(host, domain):
    """Not even when the company runs the service the customer's page is on."""
    assert not verify.safe_url(f"https://{host}/confirm", {domain})


def test_a_page_on_a_shared_host_counts_only_by_its_exact_name():
    assert verify.safe_url("https://acme.zendesk.com/confirm", {"acme.zendesk.com"})
    assert not verify.safe_url("https://other.zendesk.com/confirm", {"acme.zendesk.com"})
    assert not verify.safe_url("https://x.acme.zendesk.com/confirm", {"acme.zendesk.com"})


# What the email is about --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Welcome to Acme! Please verify your email address by clicking the link below to "
        "activate your account:\n\n{}",
        "Please confirm your email address by clicking the link below to start receiving our "
        "newsletter and offers:\n\n{}",
        "If you want to keep your data and cancel the removal, click the link below to "
        "confirm:\n\n{}",
        "Click the link below to confirm that you withdraw your request:\n\n{}",
        "Thank you for your subscription. Click the link below to confirm your request:\n\n{}",
    ],
)
def test_an_email_about_something_else_is_left_alone(world, text):
    """Even from the company, in answer to our letter, with a link on its own site."""
    world.cycle()
    world.imap.add(checked_by_gmail(a_reply(world, text.format(GOOD)), "acme.example"))
    report = inbox(world, served=never)
    assert report.verified == [] and report.replies == ["acme Ltd"]
    (skipped,) = of_type(world, "verify_skipped")
    assert skipped["reason"].startswith("the email mentions ")


def test_an_email_that_never_says_what_it_is_about_is_left_alone(world):
    world.cycle()
    form_attempted(world)
    url = "https://formco.example/verify?id=9"
    body = "Please click the link below to confirm your request:\n\n" + url
    raw = unthreaded("noreply@formco.example", "Your request", body)
    world.imap.add(checked_by_gmail(raw, "formco.example"))
    assert inbox(world, served=never).replies == ["formco Ltd"]
    (skipped,) = of_type(world, "verify_skipped", "formco")
    assert "doesn't say it's about removing your data" in skipped["reason"]


def test_words_that_only_warn_do_not_make_it_about_the_request():
    warned = "Please confirm your address.\n\nIf you don't,\nwe will delete your details."
    assert verify.wrong_email(warned) is not None
    assert verify.wrong_email("Please confirm your removal request.") is None
    assert verify.wrong_email("Please confirm that you want us to delete your data.") is None


def test_what_a_link_shows_counts_too():
    shown = [(GOOD, "Cancel my request")]
    result = verify.follow(
        [GOOD], DOMAINS, None, never, proven=True, words="Your removal request", anchors=shown
    )
    assert not result.done and "cancelling" in result.why


def test_a_link_whose_address_says_it_cancels_is_not_opened():
    url = "https://acme.example/cancel-removal?token=9"
    assert not verify.follow([url], DOMAINS, None, never, proven=True).done


# Through the inbox: who sent it, and what it answers ----------------------------------------------


def of_type(world, kind, broker="acme"):
    case = find_case(world.profile.conn, broker)
    return [e["payload"] for e in events.for_case(world.profile.conn, case.id) if e["type"] == kind]


def test_someone_who_saw_our_letter_cannot_have_a_link_opened(world):
    """Their email answers our letter, and passes every check, for their own domain."""
    world.cycle()
    raw = a_reply(world, sender="mallory@evil.example")
    world.imap.add(checked_by_gmail(raw, "evil.example"))
    report = inbox(world, served=never)
    assert report.verified == [] and report.replies == ["acme Ltd"]
    (skipped,) = of_type(world, "verify_skipped")
    assert "couldn't confirm the email really came from them" in skipped["reason"]


def test_a_header_the_sender_wrote_is_not_believed_where_the_provider_adds_none(world):
    world.profile.save_mail_account(
        MailAccount(**{**vars(world.profile.mail_account()), "provider": "smtp"}), password="pw"
    )
    world.cycle()
    world.imap.add(checked_by_gmail(a_reply(world), "acme.example"))
    assert inbox(world, served=never).replies == ["acme Ltd"]


FORM_URL = "https://formco.example/remove/confirm?id=9"


def a_form_email(world, day=START):
    go_to(day)
    raw = unthreaded("noreply@formco.example", "Confirm your removal", VERIFY_TEXT.format(FORM_URL))
    world.imap.add(checked_by_gmail(raw, "formco.example"))


def test_a_web_form_the_person_filled_in_ties_the_email_to_the_request(world):
    world.cycle()
    engine.form_done(world.profile, "formco")
    a_form_email(world, START + timedelta(days=14))
    assert inbox(world, served=page(url=FORM_URL)).verified == ["formco Ltd"]
    case = find_case(world.profile.conn, "formco")
    assert case.status is Status.SENT
    assert case.last_request_on == START  # the clock runs from the form, not from the link


@pytest.mark.parametrize("why", ["no form sent", "too long ago", "sent long before"])
def test_without_a_form_sent_lately_the_link_waits(world, why):
    world.cycle()
    day = START
    if why == "too long ago":
        engine.form_done(world.profile, "formco")
        day = START + timedelta(days=15)
    elif why.startswith("sent long"):
        engine.form_done(world.profile, "formco", on=START - timedelta(days=15))
    a_form_email(world, day)
    assert inbox(world, served=never).replies == ["formco Ltd"]
    (skipped,) = of_type(world, "verify_skipped", "formco")
    assert "couldn't match this email to our letter, or to a web form" in skipped["reason"]


@pytest.mark.parametrize(("days", "lately"), [(14, True), (15, False)])
def test_a_form_stealth_sent_counts_for_two_weeks(world, days, lately):
    world.cycle()
    form_attempted(world)
    # Nothing but the day of the attempt says how long ago that was.
    a_form_email(world, START + timedelta(days=days))
    assert bool(inbox(world, served=page(url=FORM_URL)).verified) is lately


def test_a_link_opened_before_does_not_count_as_a_form_sent(world):
    """The clock of a form company started by an earlier link: that was Autopilot, not a form."""
    world.cycle()
    case = find_case(world.profile.conn, "formco")
    transition(
        world.profile.conn,
        case,
        Status.SENT,
        actor=autopilot.ACTOR,
        reason="opened the confirmation link",
        last_request_on=START,
    )
    a_form_email(world)
    assert inbox(world, served=never).verified == []


# Through the inbox: stopped half-way, and sent twice ----------------------------------------------


def test_stopped_while_opening_a_link_leaves_the_reply_for_the_person(world):
    world.cycle()
    world.imap.add(checked_by_gmail(a_reply(world), "acme.example"))

    def killed(_url, _domains):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        inbox(world, served=killed)
    assert find_case(world.profile.conn, "acme").status is Status.REPLIED
    assert "acme Ltd" in [t.company for t in tasks.for_profile(world.profile)]
    assert inbox(world, served=never).verified == []  # and nothing opens it again


def test_a_link_that_works_leaves_no_trace_of_waiting(world):
    """The case is the person's only while the link is being opened. What a company's record is
    worked out from (`status_changed`) never says it was."""
    world.cycle()
    before = of_type(world, "status_changed")
    world.imap.add(checked_by_gmail(a_reply(world), "acme.example"))
    seen = []

    def served(url, domains):
        seen.append(find_case(world.profile.conn, "acme").status)
        return page()(url, domains)

    assert inbox(world, served=served).verified == ["acme Ltd"]
    assert seen == [Status.REPLIED]
    assert find_case(world.profile.conn, "acme").status is Status.SENT
    assert of_type(world, "status_changed") == before


def test_a_link_that_fails_reads_in_the_history_as_any_reply_to_read(world):
    world.cycle()
    world.imap.add(checked_by_gmail(a_reply(world), "acme.example"))
    assert inbox(world, served=page("Thanks!")).replies == ["acme Ltd"]
    last = of_type(world, "status_changed")[-1]
    assert last == {"before": "sent", "after": "replied", "reason": "reply received"}
    assert events.verify_chain(world.profile.conn)


@pytest.mark.parametrize("worked", [True, False])
def test_a_reminder_with_the_same_link_is_not_opened_again(world, worked):
    world.cycle()
    opened = []

    def served(url, domains):
        opened.append(url)
        return page(CONFIRMED if worked else "Thanks!")(url, domains)

    world.imap.add(checked_by_gmail(a_reply(world), "acme.example"))
    inbox(world, served=served)
    world.imap.add(checked_by_gmail(a_reply(world), "acme.example"))
    report = inbox(world, served=served)
    assert opened == [GOOD] and report.verified == []
    status = find_case(world.profile.conn, "acme").status
    if worked:  # nothing to do: it's filed
        assert report.repeated == ["acme Ltd"] and report.replies == []
        assert status is Status.SENT
    else:
        assert report.replies == ["acme Ltd"] and status is Status.REPLIED


def test_what_is_kept_of_a_link_is_its_fingerprint(world):
    world.cycle()
    world.imap.add(checked_by_gmail(a_reply(world), "acme.example"))
    inbox(world)
    (kept,) = of_type(world, "link_opening")
    assert kept == {"link_sha256": verify.fingerprint(GOOD)}
    rows = world.profile.conn.execute("SELECT payload FROM event").fetchall()
    assert not any("8f2c91" in r["payload"] or "/remove/verify" in r["payload"] for r in rows)
