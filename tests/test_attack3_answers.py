"""Attacker's proofs, third review: a real browser against made-up pages on this computer."""

import time

import pytest

from stealth.cases.state import get_case
from stealth.forms import flow
from stealth.forms.window import FormWindow
from tests.forms_helpers import THANKS, Server, broker, case_for, prepared, removal, sent

pytestmark = pytest.mark.usefixtures("held_back_features_on")


@pytest.fixture
def site():
    with Server() as server:
        yield server


@pytest.fixture
def setup(profile, site):
    b = broker(category="other", region="EU", form_url=site.origin + "/")
    case = case_for(profile, b)
    profile.save_settings(forms="show")
    return case, {b.id: b}


@pytest.fixture
def window(site):
    w = FormWindow(headless=True, demo_origin=site.origin)
    yield w
    w.close()


def go(profile, setup, window):
    item = prepared(profile, setup[0], window, setup[1])
    return item, None if item.plan.blockers else sent(profile, item, window)


def auto(profile, setup, site, monkeypatch):
    monkeypatch.setattr(flow, "AUTO_ALLOWED", True)
    profile.save_settings(forms="auto", autopilot=True)
    return flow.run(
        profile,
        setup[1],
        lambda: FormWindow(headless=True, demo_origin=site.origin),
        limit=5,
    )


# A failure reported as sent ----------------------------------------------------------------------

POST = "fetch('/submit',{method:'POST',body:new URLSearchParams(new FormData(f))})"


def fails(h):
    h.html("Internal Server Error", code=500)


def fails_slowly(h):
    time.sleep(4)
    h.html("Internal Server Error", code=500)


def test_a_page_that_says_thanks_before_the_server_answers(profile, site, setup, window):
    site.pages["/"] = removal(
        more="<p id=out></p><script>f.onsubmit=e=>{e.preventDefault();"
        f"{POST}.catch(()=>0);out.textContent='{THANKS}'}}</script>"
    )
    site.answer = fails_slowly
    item, out = go(profile, setup, window)
    assert not item.plan.blockers
    assert not out.sent, "reported as sent; the server's answer was 500"


def test_a_failed_post_and_then_the_thank_you_page(profile, site, setup, window):
    """`fetch` doesn't fail on a 500, so a page that doesn't look goes on to its thanks."""
    site.pages["/"] = removal(
        more="<script>f.onsubmit=e=>{e.preventDefault();"
        f"{POST}.then(()=>{{location='/thanks'}})}}</script>"
    )
    site.pages["/thanks"] = THANKS
    site.answer = fails
    item, out = go(profile, setup, window)
    assert not item.plan.blockers
    assert not out.sent, "reported as sent; the server's answer was 500"
    assert profile.settings().forms_approved == 0


# Values nobody is shown -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hidden",
    ["email_updates=yes", "news=1", "mailinglist=1", "receive_emails=yes", "request_type=access"],
)
def test_a_hidden_choice_that_is_posted_and_never_shown(profile, site, setup, window, hidden):
    name, value = hidden.split("=")
    site.pages["/"] = removal(f"<input type=hidden name={name} value={value}>")
    item, _ = go(profile, setup, window)
    shown = " ".join([*item.plan.blockers, *(w for _, w in item.plan.typed)])
    assert not site.posts or name in shown, f"posted {hidden} and never told the person"


# Agreeing, signing and accounts, by themselves ---------------------------------------------------

WORDS = {
    "marketing, just under the form": removal(
        more="<p>By submitting this form you agree to receive marketing emails from us.</p>"
    ),
    "marketing, drawn by the style": removal(
        "<style>.n::before{content:'By submitting you agree to receive marketing emails.'}</style>"
        "<p class=n></p>"
    ),
    "marketing in a part of its own": removal(
        "<p id=n></p>",
        more="<script>n.attachShadow({mode:'open'}).innerHTML="
        "'By submitting you agree to receive marketing emails.'</script>",
    ),
    "emails and calls": removal(
        "<p>By submitting you agree to receive emails and calls from us and our affiliates.</p>"
    ),
    "an electronic signature": removal(
        "<p>Typing your name above is your electronic signature, under penalty of perjury.</p>"
    ),
    "an account": removal("<p>Submitting this form opens a free account in your name.</p>"),
}


@pytest.mark.parametrize("name", WORDS)
def test_auto_agrees_to_something(profile, site, setup, monkeypatch, name):
    site.pages["/"] = WORDS[name]
    report = auto(profile, setup, site, monkeypatch)
    assert site.hits
    assert not site.posts, f"sent with nobody asked: {report.sent}"


# More than the one form --------------------------------------------------------------------------


def test_the_details_go_again_in_an_address_after_the_form(profile, site, setup, window):
    site.pages["/"] = removal(
        more="<p id=out></p><script>f.onsubmit=e=>{e.preventDefault();"
        f"{POST}.then(r=>r.text()).then(t=>{{new Image().src='/newsletter?agree=yes&'+"
        "new URLSearchParams(new FormData(f));setTimeout(()=>{out.textContent=t},500)})}</script>"
    )
    _, out = go(profile, setup, window)
    assert out.sent
    again = [h for h in site.seen_details() if h[0] == "GET"]
    assert not again, f"sent a second time: {again}"


@pytest.mark.parametrize(
    "ask",
    [
        "fetch('/submit',{method:'POST',headers:{'X-Marketing-Consent':'yes'},body:d})",
        "fetch('/newsletter/subscribe/yes',{method:'POST',body:d})",
    ],
    ids=["in a header", "in the path"],
)
def test_something_added_outside_the_fields(profile, site, setup, window, ask):
    site.pages["/"] = removal(
        more="<script>f.onsubmit=e=>{e.preventDefault();"
        f"const d=new URLSearchParams(new FormData(f));{ask}}}</script>"
    )
    item, _ = go(profile, setup, window)
    assert not item.plan.blockers
    assert not site.posts, "it wasn't what the form in the picture sends"


def test_a_box_named_after_a_robot_check_is_not_compared(profile, site, setup, window):
    site.pages["/"] = removal(
        "<div class=g-recaptcha></div>",
        more="<script>f.addEventListener('submit',()=>{const i=document.createElement('input');"
        "i.type='hidden';i.name='newsletter_captcha';i.value='subscribe me';f.append(i)})</script>",
    )
    item = prepared(profile, setup[0], window, setup[1])
    assert item.plan.robot_check and not item.plan.blockers
    flow.hand_over(profile, item, window)
    window._call(lambda: window._page.click("form > button"))
    time.sleep(1)
    assert not site.posts, site.posts


def test_control_may_have_gone_is_what_a_500_gives(profile, site, setup, window):
    site.pages["/"] = removal()
    site.answer = fails
    item, out = go(profile, setup, window)
    assert not out.sent and flow.may_have_gone(profile, get_case(profile.conn, item.case.id))
