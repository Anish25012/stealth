"""Which pages and addresses Stealth takes at their word, both ways: honest ones it should, and
ones that still want something or do something else. Two reviewers' lists. Made-up companies, no
network; nothing is pressed, as shipped."""

import base64
import random
import uuid

import pytest

from stealth.inbox import verify as v
from stealth.inbox.verify import Response

DOMAINS = {"company.test"}
HEAD = (
    '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Company</title>'
    '<link rel="stylesheet" href="/s.css"></head><body><header><a href="/">Company</a>'
    '<nav><a href="/about">About us</a> <a href="/contact">Contact</a></nav></header><main>'
)
FOOT = (
    "</main><footer><p>&copy; 2026 Company Ltd. Registered in England no. 01234567.</p>"
    '<a href="/privacy">Privacy policy</a> <a href="/terms">Terms</a></footer></body></html>'
)
OK = "<h1>Thank you</h1><p>Your removal request has been confirmed.</p>"
SAYS = "Your request has been confirmed."
GOT = "<p>We have received your removal request.</p>"


@pytest.fixture
def visit(monkeypatch):
    monkeypatch.setattr(v, "_NO_SITE", tuple(x for x in v._NO_SITE if x != "test"))

    def run(page, path="/r/9f3a77/confirm"):
        return v.follow(
            ["https://company.test" + path],
            DOMAINS,
            proven=True,
            confident=True,
            fetch=lambda _request: Response(200, page),
            resolve=lambda _host: ["8.8.8.8"],
        )

    return run


# Pages --------------------------------------------------------------------------------------------

# ruff: noqa: E501
# fmt: off
SAYS_IT = {
    "footer: sign in link": OK + '<a href="/login">Sign in to your account</a>',
    "cookie banner Accept all": OK + '<div id="cookie-banner" class="cookie-banner"><p>We use cookies to improve this site.</p><button>Accept all</button><button>Manage</button></div>',
    "OneTrust cookie banner": OK + '<div id="onetrust-consent-sdk"><div id="onetrust-banner-sdk"><p>By clicking "Accept All Cookies", you agree to the storing of cookies on your device.</p><button id="onetrust-accept-btn-handler">Accept All Cookies</button><button>Cookies Settings</button></div></div>',
    "consent banner not named cookie": OK + '<div class="consent-bar"><p>We use cookies.</p><button>Accept all</button></div>',
    "Cookiebot": OK + '<div id="CybotCookiebotDialog"><p>This website uses cookies. You can change your consent at any time.</p><button>Allow all</button><input type="checkbox" checked><label>Marketing</label></div>',
    "we will email you when done": OK + "<p>We will email you when your data has been removed.</p>",
    "we will send you an email": OK + "<p>We will send you an email once this is complete.</p>",
    "please allow 30 days": OK + "<p>Please allow up to 30 days for us to complete your request.</p>",
    "contact us if": OK + "<p>If you have any questions, please contact privacy@company.test.</p>",
    "please contact us, no if": OK + "<p>For questions about this, please contact our privacy team.</p>",
    "you can close this window": OK + "<p>You can now close this window.</p>",
    "reference number": OK + "<p>Your reference number is 48213.</p>",
    "request ID": OK + "<p>Request ID: 48213</p>",
    "next steps: nothing": OK + "<h2>Next steps</h2><p>You don't need to do anything else.</p>",
    "what happens next": OK + "<h2>What happens next</h2><p>We will remove your record within 30 days.</p>",
    "we take identity seriously": OK + "<p>We protect your identity and never share it.</p>",
    "alert box": '<div class="alert alert-success" role="alert">Your request has been confirmed.</div>',
    "alert with close button": '<div class="alert alert-success alert-dismissible">Your request has been confirmed.<button type="button" class="btn-close" aria-label="Close"></button></div>',
    "sr-only duplicate heading": '<h1 class="sr-only">Removal request confirmed</h1>' + OK,
    "visually-hidden duplicate": '<h2 class="visually-hidden">Status</h2>' + OK,
    "d-none d-md-block helper, message plain": OK + '<div class="d-none d-md-block"><p>Thanks for visiting.</p></div>',
    "message in d-none d-md-block": '<div class="d-none d-md-block">' + OK + '</div><div class="d-md-none">' + OK + "</div>",
    "tailwind hidden md:block and md:hidden": '<div class="hidden md:block">' + OK + '</div><div class="md:hidden">' + OK + "</div>",
    "hidden generic modal": OK + '<div class="modal fade" aria-hidden="true"><p>Are you sure?</p><button>Yes</button><button>Cancel</button></div>',
    "noscript note": OK + "<noscript>Please enable JavaScript to use this site.</noscript>",
    "we have received your request to delete": "<p>We have received your request to delete your personal data.</p>",
    "your request to opt out": "<p>Your request to opt out has been received.</p>",
    "you're all set": "<h1>You're all set!</h1><p>Your request is confirmed.</p>",
    "thank you for confirming your request": "<p>Thank you for confirming your request.</p>",
    "success, verified": "<h1>Success</h1><p>Your email address has been verified. Your removal request is now being processed.</p>",
    "email confirmed only": "<h1>Email confirmed</h1><p>We'll now start work on your data deletion request.</p>",
    "you have been unsubscribed": "<p>You have been removed from our database.</p>",
    "request has been verified and will be processed": "<p>Your request has been verified and will be processed within 45 days.</p>",
    "your record will be removed": "<p>Thank you, your removal request has been submitted. Your record will be removed within 72 hours.</p>",
    "opted out of sale": "<p>You have successfully opted out.</p>",
    "do not sell footer": OK + '<a href="/dns">Do Not Sell or Share My Personal Information</a>',
    "share buttons": OK + '<a class="btn btn-share" href="#">Share on Facebook</a>',
    "contact button": OK + '<a class="btn" href="/contact">Contact us</a>',
    "search in the menu": OK + '<form action="/search" method="get"><input type="search" name="q"><button>Search</button></form>',
    "language picker": OK + '<form action="/lang"><select name="l"><option>English</option></select></form>',
    "back button": OK + '<a class="btn btn-primary" href="/">Back to homepage</a>',
    "phone number line": OK + "<p>Call us on 0800 123 456, Monday to Friday.</p>",
    "feedback survey": OK + '<p>How did we do? <a class="btn" href="/survey">Give feedback</a></p>',
    "privacy request footer link": OK + '<a class="btn" href="/privacy-request">Submit another request</a>',
}
NOT_FINISHED = {
    "we sent another email": "<p>Your removal request has been received. We have just emailed you a link to confirm it.</p>",
    "verify in the email": "<p>Your request has been received. Look out for an email from us with a confirmation link.</p>",
    "waiting for confirmation": "<p>Your request has been submitted and is awaiting confirmation by email.</p>",
    "select your record": "<p>Your email address has been verified. Your removal request: select which records are yours below.</p><ul><li>A Person, Leeds</li><li>A Person, York</li></ul>",
    "identity": "<p>Your request has been received. Our team will ask for identification documents by email.</p>",
    "one more thing": "<p>Your email address has been verified. One more thing: tell us which listing is yours to start your removal request.</p>",
    "reply to the email": "<p>Your removal request has been received. Reply to the email we have sent to confirm it.</p>",
    "choose": "<p>Your request has been verified. Now choose what you want deleted.</p>",
    "part 1 of 2": "<p>Step 1 of 2. Your email address has been verified. Your removal request starts in step 2.</p>",
    "only received, needs phone call": "<p>Your request has been received. We will call you to confirm it.</p>",
    "opt out of email only": "<p>You have successfully opted out of our mailing list.</p>",
    "someone else's": "<p>Your request has been received by our partner site. Repeat it there.</p>",
    "opted out of cookies": "<p>You have opted out of analytics on this device.</p>",
    "not found": "<p>Your request was received but there was no match for your details.</p>",
    # The way people-search sites and privacy portals really build the page behind the link
    "pick your record, buttons": "<h1>Email verified</h1><p>Your email address has been verified. Select the record that is yours to finish your removal request.</p><ul><li>A Person, Leeds <a class='btn' href='/pick/1'>This is me</a></li><li>A Person, York <a class='btn' href='/pick/2'>This is me</a></li></ul>",
    "pick your record, tick boxes": "<h1>Email verified</h1><p>Your email address has been verified. Tick the listings to include in your removal request.</p><label><input type='checkbox' name='r' value='1'> A Person, Leeds</label> <label><input type='checkbox' name='r' value='2'> A Person, York</label><button type='button'>Done</button>",
    "choose what to delete, buttons": "<h1>Your request has been verified</h1><p>What would you like us to do?</p><button type='button'>Delete everything</button><button type='button'>Delete marketing only</button>",
    "portal: message waiting": "<h1>Your request has been verified</h1><p>We have a question for you about your request. Read it in the privacy portal.</p><a class='btn' href='/portal'>Open portal</a>",
    "portal: status page": "<h1>Request 48213</h1><p>Status: waiting on you</p><p>Your request has been received.</p>",
    "date of birth asked in words": "<p>Your email address has been verified. To find your record, tell us your date of birth by replying to our email about your removal request.</p>",
    "received, confirm by replying": "<p>Your removal request has been received. It won't start until you reply YES to our email.</p>",
    "second email, common wording": "<p>Your request has been submitted. An email is on its way to you with a link to confirm it.</p>",
    "second email, we'll send": "<p>Your opt-out request has been received. We'll send you an email to confirm your address.</p>",
    "expires": "<p>Your request has been submitted. It lapses in 48 hours without the code we texted.</p>",
}
NOT_DONE = {
    "awaiting": GOT + "<p>Status: awaiting confirmation.</p>",
    "unverified": GOT + "<p>Status: unverified.</p>",
    "a second link": GOT + "<p>We will email you a second link.</p>",
    "reply": GOT + "<p>Reply to our email with your date of birth.</p>",
    "log in": GOT + "<p>Log in here to see it.</p>",
    "a script's button": GOT + '<div id="app"></div><script>render("Confirm")</script>',
    "yes it was me": GOT + '<a href="/go">Yes, it was me</a>',
    "tick box": GOT + '<label><input type="checkbox"> Remove me</label>',
    "French, English footer": f"<p>Ce lien a expir\u00e9.</p><footer>{GOT}</footer>",
    "listed again": "<p>Your request has been processed: your listing is visible again.</p>",
    "taken off the suppression list": "<p>You have been removed from our suppression list.</p>",
    "an access request": "<p>Your data access request has been confirmed.</p>",
    "a table of meanings": f"<table><tr><td>Green</td><td>{SAYS}</td></tr><tr><td>Grey</td>"
    "<td>Nobody has used the link.</td></tr></table>",
    "Vue": f'<div v-if="done">{SAYS}</div><div v-else>Loading</div>',
    "Alpine": f'<style>[x-cloak]{{display:none}}</style><div x-cloak x-show="done">{SAYS}</div>',
    "Angular": f'<div ng-if="done">{SAYS}</div>',
    "Bootstrap": f'<div class="modal fade">{SAYS}</div><p>Loading</p>',
    "a template": "<p>{{ t('" + SAYS + "') }}</p>",
    "hidden by tag": f"<style>output{{display:none}}</style><output>{SAYS}</output>",
    "hidden by attribute": f"<style>[data-s=ok]{{display:none}}</style><p data-s=ok>{SAYS}</p>",
    "hidden by parent": f"<style>.step2 p{{display:none}}</style><div class=step2><p>{SAYS}</p></div>",
    "JSON": '{"status":"ERR","template":"' + SAYS + '"}',
}
# fmt: on


@pytest.mark.parametrize("name", SAYS_IT)
def test_a_page_that_says_it_is_done(visit, name):
    result = visit(HEAD + SAYS_IT[name] + FOOT)
    assert result.done, result.why


@pytest.mark.parametrize("name", NOT_FINISHED)
def test_a_page_that_still_wants_something(visit, name):
    assert not visit(HEAD + NOT_FINISHED[name] + FOOT).done


@pytest.mark.parametrize("name", NOT_DONE)
def test_a_page_that_is_no_confirmation(visit, name):
    assert not visit(NOT_DONE[name]).done


@pytest.mark.parametrize(
    ("style", "inside", "seen"),
    [
        (".a p{display:none}", "<div class=a><p>{}</p></div>", False),
        (".a p{display:none}", "<div class=b><p>{}</p></div>", True),
        (".a > .b p{display:none}", "<div class=a><i class=b><p>{}</p></i></div>", False),
        (".a + p{display:none}", "<b class=a>x</b><p>{}</p>", False),
        ("[data-s=ok]{display:none}", "<p data-s=no>{}</p>", True),
        ('[data-s = "ok"]{display:none}', "<p data-s=ok>{}</p>", False),
        ("[data-s^=o]{display:none}", "<p data-s=ok>{}</p>", False),
        ("p:empty{display:none}", "<p>{}</p>", True),
        ("*{display:none}", "<p>{}</p>", False),
        (".a *{display:none}", "<div class=b><p>{}</p></div>", True),
    ],
)
def test_what_a_style_rule_hides_does_not_confirm(visit, style, inside, seen):
    page = f"<style>{style}</style>" + inside.format(SAYS)
    assert visit(page).done == seen


def test_a_status_table_is_not_a_status(visit):
    row = "<table><tr>{}<td>" + SAYS + "</td></tr></table>"
    assert visit(row.format("")).done
    assert visit("<table><tr><td>Company</td><td>" + row.format("") + "</td></tr></table>").done
    assert not visit(row.format("<td>Green</td>")).done


# Addresses ----------------------------------------------------------------------------------------

# fmt: off
ELSEWHERE = [
    "/listing/republish/confirm", "/unsuppress/confirm", "/profile/unhide?confirm=1",
    "/suppressions/delete?token=1", "/confirm-email-change?token=1", "/verify/magic-link?token=1",
    "/removal/void?token=1", "/removal/discard?token=1", "/verify?optout=off", "/verify?removal=0",
    "/verify?type=access", "/dsar/download?confirm=1", "/verify/annuler", "/%u0063ancel/verify",
    "/confirm?p=eyJhY3Rpb24iOiJjYW5jZWwifQ==",
]
# fmt: on
ELSEWHERE += [
    "/account/confirm",
    "/marketing/confirm",
    "/privacy/removal/cancel",
    "/privacy/keep/confirm",
    "/opt-out/undo",
    "/gdpr/subscribe-optin/confirm",
    "/removal/confirm?q=100%",
    "/removal/confirm?optout=n",
    "/removal/confirm?answer=no",
    "/verify/behalten",
    "/confirmer/conserver",
    "/confirmar/anular",
]
HONEST = [
    "/account/privacy/confirm",
    "/unsubscribe/confirm-removal",
    "/member-services/gdpr/verify",
    "/privacy/opt-out/confirm",
    "/optout/confirm",
    "/gdpr/confirm?type=erasure",
    "/dsar/verify?email=a%40b.test&token=9f3a77",
    "/removal/confirm?utm_source=email&utm_medium=email&utm_campaign=removal",
    "/removal/confirm?locale=no",
    "/removal/confirm?lang=no&page=0",
    "/do-not-sell/confirm",
    "/marketing-opt-out/confirm",
    "/subscriber/privacy/confirm-deletion",
    "/suppression/confirm?campaign=gdpr",
    "/removal/confirm?step=0",
    "/removal/confirm?p=eyJhY3Rpb24iOiJjb25maXJtIn0",
]


@pytest.mark.parametrize("path", ELSEWHERE)
def test_an_address_that_does_something_else(path):
    assert v._wrong_address("https://company.test" + path, DOMAINS)


@pytest.mark.parametrize("path", HONEST)
def test_an_honest_address(visit, path):
    result = visit(OK, path)
    assert result.done, result.why


def _token(kind, rng):
    raw = rng.randbytes(rng.choice([16, 20, 24, 32, 48]))
    if kind == "hex":
        return raw.hex()
    if kind == "uuid":
        return str(uuid.UUID(bytes=rng.randbytes(16), version=4))
    if kind == "jwt":
        parts = [base64.urlsafe_b64encode(rng.randbytes(n)).decode() for n in (27, 120, 32)]
        return ".".join(part.rstrip("=") for part in parts)
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize("where", ["/removal/confirm/", "/removal/confirm?token="])
@pytest.mark.parametrize("kind", ["hex", "uuid", "jwt", "base64"])
def test_chance_letters_in_a_token_are_no_word(kind, where):
    rng = random.Random(20261225)
    urls = [f"https://company.test{where}{_token(kind, rng)}" for _ in range(3_000)]
    assert sum(v._wrong_address(url, DOMAINS) for url in urls) <= 3


def test_a_wrong_word_spelt_out_in_a_long_name_still_counts():
    for path in ("/cancelRemovalRequest2026", "/confirm?next=doNotDeleteMyData2026"):
        assert v._wrong_address("https://company.test" + path, DOMAINS)
