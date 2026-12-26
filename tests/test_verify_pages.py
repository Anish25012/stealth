"""What Stealth makes of the pages and addresses a confirmation link leads to, and of the words
of the email it came in. Every page goes through the visit itself. Made-up sites, no network."""

import time
from base64 import urlsafe_b64encode
from contextlib import suppress
from email.message import EmailMessage
from random import Random

import pytest

from stealth.inbox import verify as v
from stealth.inbox.verify import Response
from tests.helpers import GMAIL
from tests.test_verify import CONFIRMED, ME, gmail_says
from tests.test_verify_relay import FORM, OK, OWN, TRACK, visit  # noqa: F401

pytestmark = pytest.mark.usefixtures("held_back_features_on")

TOP = (
    '<!DOCTYPE html><html lang="en"><head><title>Company</title><style>p{color:#333}</style>'
    '<script>window.dataLayer=[];</script></head><body><nav><ul><li><a href="/">Home</a></li>'
    '<li><a href="/contact">Contact</a></li></ul></nav><main>'
)
END = (
    "</main><footer><p>&copy; 2026 Company Ltd. Registered in England no. 01234567.</p>"
    '<a href="/privacy">Privacy policy</a> <a href="/terms">Terms</a></footer></body></html>'
)
DONE = "<h1>Thank you</h1><p>Your removal request has been confirmed.</p>"
RECEIVED = "<p>Your removal request has been received.</p>"


def judge(visit, body):  # noqa: F811
    return visit(Response(200, TOP + body + END))[0]


# Pages that say no -------------------------------------------------------------------------------

PROCESSED = "<p>Your removal request has been processed.</p>"
NO = {
    "denied": "<p>Your removal request has been processed. Outcome: denied.</p>",
    "unsuccessful": "<p>Your removal request has been processed: unsuccessful.</p>",
    "not successful": f"{PROCESSED}<p>It was not successful.</p>",
    "ineligible": f"{PROCESSED}<p>You are ineligible for removal.</p>",
    "not eligible": f"{PROCESSED}<p>This listing is not eligible.</p>",
    "retain": f"{PROCESSED}<p>We will retain your data.</p>",
    "retained": f"{PROCESSED}<p>Your record has been retained.</p>",
    "keep": f"{PROCESSED}<p>We will continue to store your details.</p>",
    "duplicate": f"{DONE}<p>It was closed as a duplicate.</p>",
    "closed": f"{PROCESSED}<p>Your case is closed.</p>",
    "on hold": f"{DONE}<p>It is on hold.</p>",
    "cancelled": f"{PROCESSED}<p>It was cancelled.</p>",
    "not approved": f"{PROCESSED}<p>It was not approved.</p>",
    "german refusal": f"<p>Ihre Anfrage wurde abgelehnt.</p>{DONE}",
    "german": f"<p>Wir haben Ihre Daten nicht gel\u00f6scht.</p>{DONE}",
    "french": f"<p>Nous avons gard\u00e9 vos informations.</p>{DONE}",
    "spanish": f"<p>No hemos borrado los datos.</p>{DONE}",
    "polish": f"<p>Twoje dane nie zosta\u0142y usuni\u0119te.</p>{DONE}",
    "russian": f"<p>\u0412\u0430\u0448 \u0437\u0430\u043f\u0440\u043e\u0441 "
    f"\u043e\u0442\u043a\u043b\u043e\u043d\u0451\u043d.</p>{DONE}",
}


@pytest.mark.parametrize("name", NO)
def test_a_page_that_says_no_or_cant_be_read_is_not_taken_for_yes(visit, name):  # noqa: F811
    assert not judge(visit, NO[name]).done


@pytest.mark.parametrize(
    "style",
    [
        "color:transparent",
        "color: rgba(0, 0, 0, 0)",
        "color:#0000",
        "color:#ffffff00",
        "-webkit-text-fill-color:transparent",
        "color:#fff;background:#fff",
        "opacity:0",
        "opacity:.01",
        "font-size:0",
        "font-size:1px",
        "visibility:hidden",
        "display:none",
        "position:absolute;left:-9999px",
        "position:absolute;top:-99em",
        "transform:scale(0)",
        "clip-path:inset(100%)",
        "position:absolute;margin-left:-9999px",
    ],
)
def test_words_nobody_can_see_confirm_nothing(visit, style):  # noqa: F811
    said = "Your removal request has been confirmed."
    assert not judge(visit, f'<p style="{style}">{said}</p>').done
    assert not judge(visit, f"<style>.x{{{style}}}</style><p class=x>{said}</p>").done
    assert judge(visit, f'<p>{said}</p><p style="{style}">Welcome back.</p>').done


@pytest.mark.parametrize(
    "extra",
    [
        "<p>Deutsch Fran\u00e7ais Espa\u00f1ol Italiano</p>",
        "<p>\u0420\u0443\u0441\u0441\u043a\u0438\u0439</p><p>\u4e2d\u6587</p>",
        "<p>We will keep your data safe.</p>",
        "<p>La Poste Data Services</p>",
        '<h1 style="color:transparent;background:linear-gradient(red,blue);'
        '-webkit-background-clip:text">Company</h1>',
    ],
)
def test_an_ordinary_page_is_still_read_as_yes(visit, extra):  # noqa: F811
    result = judge(visit, DONE + extra)
    assert result.done, result.why


def test_a_heading_filled_with_a_pattern_of_colours_is_in_sight(visit):  # noqa: F811
    style = "color:transparent;background:linear-gradient(red,blue);-webkit-background-clip:text"
    said = "Your removal request has been confirmed."
    assert judge(visit, f'<h1 style="{style}">{said}</h1>').done
    assert not judge(visit, f'<h1 style="color:transparent;background:red">{said}</h1>').done


# Pages that say it's done -------------------------------------------------------------------------

SAID = {
    "plain": "<p>Your request has been confirmed</p>",
    "email verified": "<p>Thank you. Your email address has been\n   verified and we will now "
    "process\n   your erasure request.</p>",
    "email verified heading": "<h1>Email verified</h1><p>We will now process your removal "
    "request.</p>",
    "wrapped": "<p>\n        Your removal request has been\n        confirmed.\n    </p>",
    "br": "<h1>Your removal request<br>has been confirmed</h1>",
    "inline tags": "<p>Your <strong>removal request</strong> has been <em>confirmed</em>.</p>",
    "now": "<p>Your removal request has now been confirmed.</p>",
    "already": "<p>Your removal request has already been confirmed.</p>",
    "thank you for confirming": "<p>Thank you for confirming your request.</p>",
    "we've received": "<p>Thank you. We've received your removal request.</p>",
    "we have received": "<p>We have received your opt-out request.</p>",
    "heading": "<h1>Removal request confirmed</h1><p>We will remove your record in 30 days.</p>",
    "nothing else to do": "<p>Your removal request has been confirmed and you do not need to do "
    "anything else.</p>",
    "a form round the page": "<form method=post action=./a.aspx><input type=hidden name=s>"
    f"{DONE}</form>",
}


@pytest.mark.parametrize("name", SAID)
def test_a_page_that_says_so_is_confirmed(visit, name):  # noqa: F811
    result = judge(visit, SAID[name])
    assert result.done, result.why


AROUND = {
    "cookies": '<div class="cookie"><p>We use cookies.</p><button type="button">I agree</button>'
    '<button type="button">Reject all</button></div>',
    "search": '<form action="/search" method="get"><input type="search" name="q">'
    '<button type="submit">Search</button></form>',
    "home button": '<a class="btn btn-primary" href="/">Back to home</a>',
    "on to home": '<a class="btn" href="/">Continue to our homepage</a>',
    "click here for home": '<p>Please <a href="/">click here</a> to return to our homepage.</p>',
    "menu": '<button class="navbar-toggler" type="button">Menu</button>',
    "tag manager": "<noscript><iframe src='https://tags.test/ns' height='0' width='0'></iframe>"
    "</noscript>",
    "recaptcha script": '<script src="https://www.google.com/recaptcha/api.js" async></script>',
    "cloudflare script": "<script>(function(){var a=document.createElement('script');a.src="
    "'/cdn-cgi/challenge-platform/scripts/jsd/main.js';document.head.append(a);})();</script>",
}


@pytest.mark.parametrize("name", AROUND)
def test_what_every_site_has_around_a_page_doesnt_matter(visit, name):  # noqa: F811
    result = judge(visit, DONE + AROUND[name])
    assert result.done, result.why


# Pages that don't, whatever else they say ---------------------------------------------------------

NOT_DONE = {
    # A line break in the source is only a space.
    "wrapped once": "<p>We will write to you once\n   your removal request has been confirmed.</p>",
    "br once": "<p>We'll be in touch once<br>your removal request has been confirmed.</p>",
    "wrapped if": "<p>Contact us if\n  your removal request has been processed.</p>",
    # Something more is wanted.
    "click here": f'{RECEIVED}<p><a href="/go">Click here</a> to finish.</p>',
    "photo": f"{RECEIVED}<p>Upload a photo of your ID.</p>",
    "passport": "<p>Your email address has been verified. The next step in your removal request is "
    "to send a copy of your passport.</p>",
    "ID": f"{RECEIVED}<p>We now need a copy of your ID before we act on it.</p>",
    "another email": f"{RECEIVED}<p>We have sent you an email: click the link in it.</p>",
    "inbox": f"{RECEIVED}<p>Check your inbox for the next step.</p>",
    "code": f"{RECEIVED}<p>The code is on its way.</p>",
    "ID, only if": f"{DONE}<p>If you live abroad we also want your passport.</p>",
    # It was refused, or failed.
    "declined": "<p>Your removal request has been processed and declined.</p>",
    "refused": "<p>Your removal request has been processed.</p><p>We have refused it.</p>",
    "both": f"{DONE}<p>Sorry, your removal request could not be confirmed.</p>",
    "a script chooses": f"{DONE}<div hidden>Something went wrong. Please try again.</div>",
    "hidden by a class": f"{DONE}<div class='hide'>This link has expired.</div>",
    # It leads on.
    "continue": f'{RECEIVED}<a href="/go">Continue</a>',
    "picture of a button": f'{RECEIVED}<a href="/go"><img src=b.png alt="Confirm request"></a>',
    "span": f"{RECEIVED}<span onclick=go()>Finish</span>",
    "moves on": f"<meta http-equiv=refresh content='0;url=/step2'>{RECEIVED}",
    "frame": f"{RECEIVED}<iframe src=/confirm></iframe>",
    "box to type in": f"{RECEIVED}<input name=email>",
    "file": f"{RECEIVED}<input type=file name=f>",
    "newsletter": f"{DONE}<form action=/n method=post><input name=e><button>Go</button></form>",
    "search form for the request": f"{RECEIVED}<form action=/find><input type=search name=q>"
    "<button>Find my request</button></form>",
    "all inside cookies": f'<div class="no-cookies">{RECEIVED}<button type=button>Confirm</button>'
    "</div>",
    # It's about something else.
    "halt": "<p>Your request to halt the deletion has been confirmed.</p>",
    "pause": "<p>Your request to pause removal has been confirmed.</p>",
    "exclude": "<p>Your request to be excluded from deletion has been confirmed.</p>",
    "reject": "<p>Your request to reject the removal has been confirmed.</p>",
    # Nobody can see it.
    "off screen": f"<div style='position:absolute;left:-9999px'>{DONE}</div>",
    "no height": f"<div style='height:0;overflow:hidden'>{DONE}</div>",
    "font": f"<div style='font-size:0px'>{DONE}</div>",
    "faint": f"<div style='opacity:0.0!important'>{DONE}</div>",
    "struck out": "<p><s>Your removal request has been confirmed.</s></p>",
    # It isn't a statement.
    "question": "<p>Has your removal request been held up? Your removal request has been "
    "confirmed?</p>",
}


@pytest.mark.parametrize("name", NOT_DONE)
def test_a_page_that_isnt_finished_is_left(visit, name):  # noqa: F811
    assert not judge(visit, NOT_DONE[name]).done


HIDING = [
    ".x{display:none}",
    ".x { visibility : hidden }",
    "p.x{opacity:0}",
    ".a .x{font-size:0px}",
    ".y,.x{position:absolute;left:-9999px}",
    ".x{clip:rect(0,0,0,0)}",
    ".x{clip-path:inset(50%)}",
    "@media (max-width:600px){.y{color:red}.x{display:none}}",
    "/* .z{} */ .x/* a } b */{color:red;display:none!important}",
    ".x:not(.active){display:none}",
    "#i{display:none}",
    "@charset 'utf-8';.x{display:none}",
]


@pytest.mark.parametrize("rule", HIDING)
@pytest.mark.parametrize("last", [False, True])
def test_a_sentence_the_pages_own_style_hides_confirms_nothing(visit, rule, last):  # noqa: F811
    said = "<p class='y x' id=i>Your removal request has been <b>confirmed</b>.</p>"
    around = f"<div class='x' id=i><section>{DONE}</section></div>"
    style = f"<style>{rule}</style>"
    for body in (said, around):
        if "p.x" in rule and body is around:
            continue
        page = "{0}{1}" if not last else "{1}{0}"
        assert not judge(visit, page.format(style, body)).done
        # Another sentence, in sight, still does.
        assert judge(visit, page.format(style, body) + DONE).done


@pytest.mark.parametrize(
    "rule",
    [
        ".other{display:none}",
        ".x.other{display:none}",
        ".x .other{display:none}",
        ".x::after{display:none}",
        ".x:before{opacity:0}",
        "a.x{display:none}",
        ".x{display:block;margin-left:-10px;clip:auto;opacity:0.9}",
        "/* .x{display:none} */",
    ],
)
def test_a_style_rule_for_something_else_hides_nothing(visit, rule):  # noqa: F811
    style = f"<style>{rule}</style>"
    assert judge(visit, style + f"<div class='x'>{DONE}</div>").done


def test_what_a_style_rule_hides_still_counts_against_a_page(visit):  # noqa: F811
    style = "<style>.x{display:none}</style>"
    for more in (
        "<p class=x>This link has expired.</p>",
        "<button class=x>Confirm my request</button>",
        "<form class=x action=/go method=post><button>Go</button></form>",
    ):
        assert not judge(visit, style + DONE + more).done
    # Nor does taking a word out make a sentence say something else.
    once = "<p><span class=x>Once</span> your removal request has been confirmed.</p>"
    assert not judge(visit, style + once).done
    # An account in a hidden menu still makes "email verified" doubtful.
    verified = "<p>Your email address has been verified for your removal request.</p>"
    assert judge(visit, style + verified).done
    assert not judge(visit, style + verified + "<p class=x>Your account</p>").done


ONE_RULE = {
    # Each of these is refused by the one rule named, so it proves that rule.
    "negative": "<p>Contact us to confirm your removal request has been received.</p>",
    "conditional": "<p>We reply after your removal request has been confirmed.</p>",
    "another matter": "<p>Your removal request has been received with your order.</p>",
}


@pytest.mark.parametrize("name", ONE_RULE)
def test_each_sentence_is_judged_by_every_rule(visit, name):  # noqa: F811
    assert not judge(visit, ONE_RULE[name]).done
    assert judge(visit, ONE_RULE[name] + DONE).done  # and by itself: the next one may say so


def test_what_happens_only_if_isnt_asking_for_more(visit):  # noqa: F811
    warned = "<p>If you need to complete another request, visit our privacy page.</p>"
    assert judge(visit, DONE + warned).done
    assert not judge(visit, DONE + warned.replace("If you", "You")).done


@pytest.mark.parametrize(
    ("body", "why"),
    [
        (DONE + NOT_DONE["newsletter"], "the page has other buttons, so Stealth couldn't be sure"),
        (DONE + "<iframe src=/x></iframe>", "the page opens another one"),
        ("<p>Hello.</p>", "the page didn't say it was confirmed"),
        (DONE + '<div class="g-recaptcha"></div>', "you're not a robot"),
        (DONE + '<script src="https://challenges.cloudflare.com/a.js"></script>', "not a robot"),
        (DONE + "<script src='/cdn-cgi/challenge-platform/h/b/orchestrate/x'></script>", "a robot"),
        (
            DONE + "<script src='https://www.google.com/recaptcha/api.js?onload=go'></script>",
            "a ro",
        ),
    ],
)
def test_the_reason_given_is_the_true_one(visit, body, why):  # noqa: F811
    result = judge(visit, body)
    assert not result.done and why in result.why


# Where a link leads -------------------------------------------------------------------------------

WRONG = [
    "/removal/cancel?token=9",
    "/newsletter/subscribe/confirm?token=9",
    "/account/activate?token=9",
    "/unsubscribe/undo?token=9",
    "/%2563ancel",
    "/undoremoval",
    "/abort",
    "/dont-delete",
    "/do-not-remove",
    "/mailinglist/join-now",
    "/membership/start",
    "/checkout",
    "/order/9",
    "/removal/no",
    "/verify?remove=no",
    "/verify?action=cancelRemovalRequest",
    "/verify?action=stopThisRemoval22",
    "/verify?keep=1",
    "/%25252563ancel",
]


@pytest.mark.parametrize("path", WRONG)
def test_no_page_of_theirs_that_does_something_else_is_opened(visit, path):  # noqa: F811
    wrong = "https://company.test" + path
    assert visit(OK, urls=[wrong + "#verify"])[1] == []
    for start in (OWN, TRACK):
        result, calls = visit(Response(302, location=wrong), OK, urls=[start])
        assert [c.url for c in calls] == [start]
        assert result.why == "the link's address suggests it does something else"
    result, calls = visit(Response(200, FORM), Response(303, location=path), OK)
    assert not result.done and len(calls) == 2


@pytest.mark.parametrize("host", ["accounts", "newsletter", "subscribe"])
def test_a_host_name_can_be_wrong_too(visit, host):  # noqa: F811
    assert visit(OK, urls=[f"https://{host}.company.test/verify?t=1"])[1] == []
    # The company's own name is only its name.
    link = f"https://www.{host}.example/verify?t=1"
    assert not v._wrong_address(link, {f"{host}.example"})


@pytest.mark.parametrize(
    "link",
    [
        "/removals/found/border/confirm",
        "/verify?t=Zk3feebQ9xpay7keEpAb12&id=5",
        "/verify?t=9f3aOpTin7c1b22d4e5f6",
        "/confirm?lang=en-GB&step=2",
    ],
)
def test_letters_that_only_look_like_a_word_dont_count(visit, link):  # noqa: F811
    assert visit(OK, urls=["https://company.test" + link])[0].done


def test_random_tokens_are_hardly_ever_refused():
    random = Random(7)
    tokens = [urlsafe_b64encode(random.randbytes(300)).decode() for _ in range(4000)]
    wrong = [t for t in tokens if v._wrong_address(f"https://a.test/verify?upn=u001.{t}")]
    assert len(wrong) <= 4


def test_a_name_that_cant_be_looked_up_was_not_a_visit(visit):  # noqa: F811
    told = []

    def offline(_host):
        assert told == []
        raise OSError("offline")

    def follow(resolve):
        return v.follow(
            [OWN],
            {"company.test"},
            proven=True,
            fetch=lambda _request: OK,
            resolve=resolve,
            opened=list(told),
            opening=told.append,
        )

    assert visit  # its fixture lets made-up names through
    assert not follow(offline).done and told == []
    assert follow(lambda _host: ["8.8.8.8"]).done and told == [v.fingerprint(OWN)]
    assert follow(lambda _host: ["8.8.8.8"]).repeat == v.fingerprint(OWN)


@pytest.mark.parametrize(
    "same",
    [
        OWN.replace("company", "COMPANY"),
        OWN.replace("https", "HTTPS"),
        OWN.replace(".test/", ".test:443/"),
        OWN + "&",
        OWN + "?",
        OWN + "#x",
    ],
)
def test_one_page_has_one_fingerprint(same):
    assert v.fingerprint(same) == v.fingerprint(OWN)
    assert v.fingerprint(OWN + "1") != v.fingerprint(OWN)


def test_two_links_to_one_page_open_it_once(visit):  # noqa: F811
    asked, opened = [], []

    def fetch(request):
        asked.append(request.url)
        path = request.url.rpartition("/")[2]
        return Response(302, location="/middle") if path.startswith("verify-") else OK

    for number in (1, 2):
        result = v.follow(
            [f"https://company.test/verify-{number}"],
            {"company.test"},
            proven=True,
            fetch=fetch,
            resolve=lambda _: ["8.8.8.8"],
            opened=list(opened),
            opening=opened.append,
        )
    assert asked.count("https://company.test/middle") == 1
    assert not result.done and result.repeat


# What the email says ------------------------------------------------------------------------------

ASKS = "Please confirm your removal request by clicking the link below."


@pytest.mark.parametrize(
    "extra",
    [
        "By confirming you agree to receive our email updates.",
        "We share your details with third parties.",
        "This starts your membership.",
        "By clicking you accept our terms.",
        "Click if you want us to leave your data in place.",
        "This will halt the process.",
        "Click to stop the removal.",
        "Click to withdraw.",
        "Click to can\u00adcel it.",
        "Click to can\u200bcel it.",
        "Click to \uff43\uff41\uff4e\uff43\uff45\uff4c it.",
        "Click to c\u0430ncel it.",
        "We will never ask for your password, but you need one for your account.",
        "You need an account.",
        "Read our newsletter.",
    ],
)
def test_an_email_that_says_something_else_is_left(extra):
    assert v.wrong_email(f"{ASKS}\n\n{extra}")
    # Below a line that only looks like the start of a quote, too.
    assert v.wrong_email(ASKS, below=f"-----Original Message-----\n> {extra}")


@pytest.mark.parametrize(
    "extra",
    [
        "We will never ask for your password.",
        "This mailbox is not monitored.",
        "No account is needed.",
        "This is not a newsletter.",
        "We will stop sending you marketing emails.",
        "We keep your information safe.",
        "If you do not confirm within 14 days, your request will be cancelled.",
    ],
)
def test_a_harmless_sentence_is_no_reason_to_leave_it(extra):
    assert v.wrong_email(f"{ASKS}\n\n{extra}") is None


def test_our_own_letter_quoted_back_is_not_theirs():
    ours = "Please delete my data.\nDo not use it for marketing, and close any account I have."
    quoted = "On Monday you wrote:\n> Please delete my data.\n> Do not use it for\n> marketing, "
    quoted += "and close any account I have."
    assert v.wrong_email(ASKS, quoted, ours) is None
    assert v.wrong_email(ASKS, quoted, "")
    assert v.wrong_email(ASKS, quoted + "\n> This opens an account.", ours)


# Who sent it, by the same way in ------------------------------------------------------------------


def _follow(headers, words=ASKS, *, own=(ME,), authserv=GMAIL):
    asked = []

    def fetch(request):
        asked.append(request.url)
        return Response(200, CONFIRMED)

    result = v.follow(
        ["https://acme.example/verify?t=1"],
        {"acme.example"},
        headers,
        proven=True,
        fetch=fetch,
        resolve=lambda _: ["8.8.8.8"],
        authserv=authserv,
        own=own,
        words=words,
    )
    assert bool(asked) is result.done
    return result


@pytest.fixture
def made_up(monkeypatch):
    monkeypatch.setattr(v, "_NO_SITE", tuple(x for x in v._NO_SITE if x != "example"))


def test_the_visit_is_made_only_for_the_right_sender_reader_and_words(made_up):
    assert _follow(gmail_says("pass")).done
    refused = {
        "failed its sender checks": _follow(gmail_says("fail")),
        "couldn't confirm the email really came": _follow(gmail_says("none")),
        "couldn't confirm the email": _follow(gmail_says("pass", "evil.example")),
        "wasn't addressed to you": _follow(gmail_says("pass", to="other@example.org")),
        "in a Gmail mailbox": _follow(gmail_says("pass"), authserv=()),
        "an account": _follow(gmail_says("pass"), "Confirm your removal request and account."),
        "doesn't say it's about": _follow(gmail_says("pass"), "Please confirm your address."),
    }
    for why, result in refused.items():
        assert not result.done and why in result.why
    encoded = gmail_says("none")
    assert isinstance(encoded, EmailMessage)
    encoded.replace_header("From", "=?utf-8?q?Privacy?= <privacy@acme.example>")
    assert not _follow(encoded).done


def test_judging_the_longest_page_and_address_is_quick(visit):  # noqa: F811
    for piece in (
        "your request to ",
        "not a b c ",
        "cookie ",
        "please a b ",
        "if ",
        "id ",
        "<style>",
        "<style>.x{display:none}",
        "<style>/*",
        "<style>{(((",
        "<style>a[[[",
        "<i class=x>",
    ):
        text = piece * (v.MAX_BYTES // len(piece))
        began = time.process_time()
        judge(visit, text[: v.MAX_BYTES - len(TOP) - len(END)])
        assert time.process_time() - began < 2
    # As many rules as are read, on as many elements as fit.
    rules = "".join(f".x{n}.y{{display:none}}" for n in range(v.MAX_RULES))
    began = time.process_time()
    judge(visit, f"<style>{rules}</style>" + "<b class='x1 z y'>a</b>" * 9_000)
    assert time.process_time() - began < 2
    more = f"<style>{rules}.a{{display:none}}</style>"
    assert "too large" in judge(visit, more + DONE).why
    for piece in ("(", "[", "\\", ".a", "#a", " ", ",", ":a", ".a{display:none}", "{", "/*"):
        began = time.process_time()
        with suppress(v._Stop):
            v._hiding_rules("<style>" + piece * (200_000 // len(piece)) + "{display:none}")
        assert time.process_time() - began < 2, piece
    began = time.process_time()
    with suppress(v._Stop):
        many = ",".join(f":a{n}" for n in range(30_000))
        v._hiding_rules(f"<style>{many}{{display:none}}")
    assert time.process_time() - began < 2
    began = time.process_time()
    v._wrong_address("https://a.test/?" + "aB3" * 30_000, {"a.test"})
    v._wrong_address("https://a.test/" + "%25" * 30_000, {"a.test"})
    assert time.process_time() - began < 2


# What the email must be about ---------------------------------------------------------------------

ABOUT_SOMETHING_ELSE = {
    "a newsletter": "Please click the link to confirm your email address so we can send you our "
    "weekly updates.\n\nYou can opt out at any time.",
    "preferences": "Click the link below to confirm your email preferences.\n\nYou can opt out at "
    "any time.",
    "a profile": "Click the link below to verify your email and claim your profile. Deleted "
    "records are not shown.",
    "access": "You wrote about deletion. Please click the link below to verify your subject "
    "access request.",
    "a copy": "Please click the link below to verify your request about deletion. Once verified "
    "we will send a copy of your personal data.",
    "moving it": "Click below to confirm your data portability request, or your deletion request.",
    "a new address": "You asked us to correct the email address on your record. Please click the "
    "link to confirm your removal request.",
    "new details": "Click the link to confirm your request. We will then update your contact "
    "details and stop the deletion.",
    "alerts": "Click the link below to confirm your request for deletion alerts.",
    "the click is for something else": "We have your removal request. Please click the link below "
    "to verify your email address.",
}


@pytest.mark.parametrize("name", ABOUT_SOMETHING_ELSE)
def test_an_email_asking_for_something_else_is_left(name):
    assert v.wrong_email(ABOUT_SOMETHING_ELSE[name])


@pytest.mark.parametrize(
    "words",
    [
        "To confirm your removal request, please click the link below.",
        "We received a request to delete your data.\n\nPlease click the button to confirm your "
        "request.",
        "Click here to verify your opt-out.\n\nUnsubscribe | Manage preferences",
        "Please confirm that you want us to erase your data.",
        "Please follow this link to complete the deletion of your data.\n\nIf the button doesn't "
        "work, paste the address into your browser.",
    ],
)
def test_an_email_about_the_request_is_followed(words):
    assert v.wrong_email(words, own=[ME], domains={"acme.example"}) is None


@pytest.mark.parametrize(
    ("address", "fine"),
    [
        (ME, True),
        (ME.upper(), True),
        ("privacy@acme.example", True),
        ("dpo@mail.acme.example", True),
        ("john@evil.example", False),
        ("privacy@acme.example.evil.example", False),
        ("john%40evil.example", False),
    ],
)
def test_an_email_naming_somebody_elses_address_is_left(address, fine):
    words = f"Please click the link below to confirm the removal request for {address}."
    left = v.wrong_email(words, own=[ME], domains={"acme.example"})
    assert (left is None) == fine
    below = v.wrong_email(ASKS, below=f"> {address}", own=[ME], domains={"acme.example"})
    assert (below is None) == fine
