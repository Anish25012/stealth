"""What this version holds back for everyone, exactly as it ships.

Four things wait for a further safety review and are switched off in code, with nothing in
the app that can switch them on: filling in a company's web form, opening a confirmation link
that goes through another site (an email service's tracking address), pressing a confirmation
button on a page, and opening the link in an email that doesn't answer our letter, going by a
web form sent lately. Each is left for the person under Needs you.
A fifth goes with them: no link from an email is ever put on a button (`tasks.LINK_BUTTON`).

The features' own tests (test_forms_*.py, test_verify_relay.py) switch them on with the
`held_back_features_on` fixture. Nothing here does.
"""

import email.policy
import email.utils
from dataclasses import replace
from datetime import timedelta
from email.message import EmailMessage

import pytest

from stealth import cycle
from stealth.cases import engine
from stealth.cases.state import Status, find_case
from stealth.core.errors import StealthError
from stealth.db import events
from stealth.devmail.servers import LocalImap, LocalSmtp, reply_to
from stealth.forms import flow
from stealth.forms.window import FormWindow
from stealth.inbox import verify
from stealth.inbox.processor import process_inbox
from stealth.profiles.models import DEFAULT_SETTINGS, Settings
from stealth.registry.forms import FormRecord, records
from stealth.registry.loader import load_registry
from stealth_app import tasks, views
from tests.helpers import checked_by_gmail, email_broker, form_broker, registry
from tests.test_dashboard import app, client, demo, post, real, wait_for_job  # noqa: F401
from tests.test_forms_flow import setup, site  # noqa: F401
from tests.test_lifecycle import START, World, at, go_to

OWN = "https://company.test/verify?secret=abc"
HUBSPOT = "https://d2x4q04.na1.hubspotlinks.com/Ctc/GH+113/d2x4Q04/confirm-your-request-7Qm2"
DOMAINS = {"company.test"}
CONFIRMED = verify.Response(200, "Your request has been confirmed.")
BUTTON = (
    '<form method=post action="/finish"><input type=hidden name=id value="1">'
    "<button>Confirm my request</button></form>"
)
ID = "orbit-data"


def test_all_of_it_ships_switched_off():
    assert (flow.AVAILABLE, flow.AUTO_ALLOWED) == (False, False)
    assert flow.OTHER_SITES_ALLOWED is False
    assert (verify.RELAYS_ALLOWED, verify.PRESS_ALLOWED) == (False, False)
    assert verify.FORM_TIE_ALLOWED is False
    assert tasks.LINK_BUTTON is False


# Confirmation links -----------------------------------------------------------------------------


@pytest.fixture
def visit(monkeypatch):
    monkeypatch.setattr(verify, "_NO_SITE", tuple(x for x in verify._NO_SITE if x != "test"))

    def run(link, *answers, by_form=False):
        fetched, looked_up = [], []

        def fetch(request):
            fetched.append((request.method, request.url))
            return answers[len(fetched) - 1]

        def resolve(host):
            looked_up.append(host)
            return ["8.8.8.8"]

        result = verify.follow(
            [link],
            DOMAINS,
            None,
            proven=True,
            by_form=by_form,
            confident=True,
            fetch=fetch,
            resolve=resolve,
        )
        return result, fetched, looked_up

    return run


@pytest.mark.parametrize(
    "link",
    [
        HUBSPOT,
        "https://u123.ct.sendgrid.net/ls/click?upn=abc",
        "https://abc123.r.eu-west-1.awstrack.me/L0/confirm",
    ],
)
def test_a_link_through_another_site_is_not_opened_or_even_looked_up(visit, link):
    result, fetched, looked_up = visit(link)
    assert not result.done and result.hops == ()
    assert fetched == [] and looked_up == []
    assert "goes through another website" in result.why
    assert "this version of Stealth leaves those for you to open" in result.why
    assert result.held  # nothing was wrong with it: only this version's hold-back stopped it


def test_a_link_stealth_would_refuse_anyway_is_not_called_held_back(visit):
    # An address Stealth doesn't know, or an email it can't tie to its own letter, is refused
    # for that reason whether or not links through other sites are switched on.
    result, fetched, looked_up = visit("https://unheard-of.test/c/abc")
    assert (result.done, result.held, fetched, looked_up) == (False, False, [], [])
    assert "which Stealth doesn't know" in result.why
    vouched = EmailMessage()
    vouched["Authentication-Results"] = "mx.test; dmarc=pass header.from=company.test"
    result = verify.follow([HUBSPOT], DOMAINS, vouched, confident=True, fetch=None, resolve=None)
    assert (result.done, result.held) == (False, False)
    assert "couldn't match this email to our letter" in result.why


def test_a_web_form_sent_lately_is_not_enough_to_open_a_link(visit):
    result, fetched, looked_up = visit(OWN, by_form=True)
    assert not result.done and result.held and fetched == looked_up == []
    assert "can't tell which request this link belongs to" in result.why


def test_a_confirmation_button_is_not_pressed(visit):
    result, fetched, _ = visit(OWN, verify.Response(200, BUTTON))
    assert not result.done and not result.pressed and result.held
    assert fetched == [("GET", OWN)]  # the page was read, and nothing was sent to it
    assert "button to press to confirm" in result.why


def test_a_plain_link_on_the_companys_own_site_is_still_opened(visit):
    result, fetched, _ = visit(OWN, CONFIRMED)
    assert result.done and not result.pressed and not result.held
    assert fetched == [("GET", OWN)]


def test_a_link_that_leaves_the_companys_own_site_stops_there(visit):
    result, fetched, _ = visit(OWN, verify.Response(302, location=HUBSPOT))
    assert not result.done and not result.held and fetched == [("GET", OWN)]


@pytest.fixture
def world(profile, monkeypatch):
    monkeypatch.setattr(verify, "_NO_SITE", tuple(x for x in verify._NO_SITE if x != "example"))
    go_to(START)
    with LocalSmtp() as smtp, LocalImap("pw") as imap:
        w = World(profile, smtp, imap, registry(email_broker("acme")))
        profile.save_settings(autopilot=True, auto_complaints=False)
        yield w


TEXT = "To complete your request, please click the link below to confirm:\n\n{}\n\nThanks."


def _a_reply_with(world, link):
    address = "privacy@acme.example"
    world.imap.add(reply_to(world.sent_to(address).data, address, TEXT.format(link), day=at(START)))


def _skipped(world):
    case = find_case(world.profile.conn, "acme")
    return [
        e["payload"]
        for e in events.for_case(world.profile.conn, case.id)
        if e["type"] == "verify_skipped"
    ]


def _task(world):
    """The one thing Needs you shows for the company."""
    (mine,) = [t for t in tasks.for_profile(world.profile) if t.company == "acme Ltd"]
    return mine


def _no_button_leaves_the_app(world):
    for task in tasks.for_profile(world.profile):
        assert not task.external and task.href.startswith("/")
        assert not task.key.startswith("link-") and task.button != "Open the link"
        assert "open the link" not in task.text.lower() and "click it" not in task.text.lower()


def _the_steps(world):
    case = find_case(world.profile.conn, "acme")
    (skipped,) = _skipped(world)
    assert skipped["held"] and skipped["hops"] == [] and not skipped["pressed"]
    assert "goes through another website (d2x4q04.na1.hubspotlinks.com)" in skipped["reason"]
    task = _task(world)
    assert task.key == f"read-{case.id}" and task.group == tasks.DECISION
    assert task.text == (
        "acme Ltd replied. Stealth's reading: they want you to click a link to confirm. "
        "Read it and say what happened."
    )
    assert (task.button, task.href, task.external) == ("Read the reply", "/cases/acme", False)
    _no_button_leaves_the_app(world)


def test_autopilot_leaves_a_link_through_another_site_under_needs_you(world):
    # No real lookup or visit can happen in a test (see conftest), and none is tried.
    world.cycle()
    _a_reply_with(world, HUBSPOT)
    report = process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
    assert report.verified == [] and report.replies == ["acme Ltd"]
    assert find_case(world.profile.conn, "acme").status is Status.REPLIED
    _the_steps(world)


def test_the_steps_are_still_there_once_the_deadline_has_passed(world):
    world.cycle()
    _a_reply_with(world, HUBSPOT)
    case = find_case(world.profile.conn, "acme")
    assert case.deadline_on is not None
    process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
    go_to(case.deadline_on + timedelta(days=1))
    world.cycle()
    assert find_case(world.profile.conn, "acme").status is Status.NEEDS_YOU
    _the_steps(world)


def test_a_newer_reply_takes_the_place_of_the_link(world):
    world.cycle()
    _a_reply_with(world, HUBSPOT)
    process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
    world.reply(text="We could not tell what you were asking for. Kind regards.")
    process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
    _no_button_leaves_the_app(world)


def _unthreaded(link, auth=None):
    message = EmailMessage(policy=email.policy.SMTP)
    message["From"] = "privacy@acme.example"
    message["To"] = "test.person@example.org"
    message["Subject"] = "Confirm your request"
    message["Date"] = email.utils.format_datetime(at(START))
    message["Message-ID"] = email.utils.make_msgid(domain="acme.example")
    if auth:
        message["Authentication-Results"] = auth
    message.set_content(TEXT.format(link))
    return message.as_bytes()


@pytest.mark.parametrize("auth", [None, "mx.google.com; dkim=fail; spf=fail; dmarc=fail"])
@pytest.mark.parametrize(
    "link",
    [
        "https://evil-login.com/confirm?id=1",
        "https://acme.example@evil-login.com/confirm?id=1",
        "https://192.168.1.1/confirm?id=1",
        "https://evil-login.com:8443/confirm?id=1",
        HUBSPOT,
    ],
)
def test_a_link_from_an_email_that_may_be_forged_gets_no_button_and_no_invitation(
    world, link, auth
):
    """Anyone can send an email that claims to be from the company. Its link is never put on
    a button, and Needs you never tells the person to open it."""
    world.cycle()
    world.imap.add(_unthreaded(link, auth))
    process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
    assert not any(payload.get("held") for payload in _skipped(world))
    _no_button_leaves_the_app(world)


@pytest.mark.parametrize(
    "link",
    [
        "https://unheard-of.example/c/abc",
        "https://acme.example@d2x4q04.na1.hubspotlinks.com/c/abc",
        "https://d2x4q04.na1.hubspotlinks.com:8443/c/abc",
    ],
)
def test_a_link_stealth_would_refuse_anyway_gets_the_ordinary_task(world, link):
    world.cycle()
    _a_reply_with(world, link)
    process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
    assert not any(payload.get("held") for payload in _skipped(world))
    assert _task(world).key.startswith("read-")
    _no_button_leaves_the_app(world)


@pytest.mark.parametrize("auth", [None, "mx.google.com; dkim=fail; spf=fail; dmarc=fail"])
def test_a_forged_email_gets_no_button_when_a_real_reply_is_already_waiting(world, auth):
    # The company's own reply is waiting to be read, so nothing moves the case on when the
    # forged one arrives, and its link is the latest thing on record.
    world.cycle()
    world.reply(text="We could not tell what you were asking for. Kind regards.")
    process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
    assert find_case(world.profile.conn, "acme").status is Status.REPLIED
    world.imap.add(_unthreaded("https://evil-login.com/confirm?id=1", auth))
    process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
    assert len(_skipped(world)) == 1 and not _skipped(world)[0]["held"]
    _no_button_leaves_the_app(world)


# Web forms --------------------------------------------------------------------------------------


def test_no_recorded_form_address_is_used():
    """The records file ships, but nothing goes by it."""
    brokers = load_registry()
    assert records() and not any(flow.recorded(brokers[company]) for company in records())
    # Some would be with form filling on: it is that switch, and not the file, that stops them.
    assert any(flow.on_own_site(record, brokers[company]) for company, record in records().items())
    assert FormWindow(headless=True).listed == ()


def test_with_forms_alone_switched_on_another_site_is_still_refused(monkeypatch, profile, setup):  # noqa: F811
    monkeypatch.setattr(flow, "AVAILABLE", True)
    case, brokers = setup
    there = FormRecord("https://forms.portal.example/orbit", "https://orbit.example/", "2026-12-27")
    monkeypatch.setattr(flow, "records", lambda: {case.broker_id: there})
    profile.save_settings(forms="show")
    window = _NoWindow()
    b = replace(brokers[case.broker_id], form_url=there.url)
    with pytest.raises(StealthError, match="not an approved company form address"):
        flow.prepare(profile, case, window, {b.id: b})
    assert window.listed == () and not window.accepts(there.url)


@pytest.mark.parametrize("stored", ["off", "show", "auto"])
def test_form_filling_reads_as_off_whatever_is_stored(stored):
    settings = replace(Settings(**DEFAULT_SETTINGS), forms=stored, forms_approved=9)
    assert flow.mode(settings) == "off"
    assert not flow.can_offer_auto(settings)


class _NoWindow(FormWindow):
    def __init__(self):
        super().__init__(headless=True)

    def open(self, url):
        raise AssertionError("a form was opened")


def _never():
    raise AssertionError("a form window was asked for")


@pytest.mark.parametrize("stored", ["show", "auto"])
def test_no_form_is_opened_filled_or_sent(profile, setup, stored):  # noqa: F811
    case, brokers = setup
    profile.save_settings(forms=stored, forms_approved=9)
    assert list(flow.waiting(profile, brokers)) == []
    with pytest.raises(StealthError, match="held back"):
        flow.prepare(profile, case, _NoWindow(), brokers)
    report = flow.run(profile, brokers, _never, limit=5)
    assert (report.ready, report.sent, report.blocked) == ([], [], [])
    assert not [e for e in events.for_case(profile.conn, case.id) if e["type"].startswith("form")]


def test_a_form_already_prepared_cannot_be_sent(profile):
    prepared = flow.Prepared.__new__(flow.Prepared)  # however one came to exist
    with pytest.raises(StealthError, match="held back"):
        flow.send(profile, prepared, _NoWindow(), actor="stealth")
    with pytest.raises(StealthError, match="held back"):
        flow.sent_by_person(profile, prepared, _NoWindow())


def test_the_daily_check_opens_no_form(client, demo):  # noqa: F811
    with demo.store.open() as profile:
        profile.save_settings(forms="auto", forms_approved=9, autopilot=True)
        report = cycle.run_cycle(
            profile,
            demo.brokers(),
            *demo.mail(profile),
            sleep=demo.sleep,
            hold_for_approval=True,
            make_window=_never,
        )
        assert (report.forms.ready, report.forms.sent, report.forms.blocked) == ([], [], [])
        assert find_case(profile.conn, ID).status is Status.AWAITING_FORM


def test_settings_cannot_switch_form_filling_on(client, demo):  # noqa: F811
    for wanted in ("show", "auto"):
        refused = post(client, "/settings/forms", forms=wanted)
        assert refused.status_code == 400
        assert "held back while it has a further safety check" in refused.text
    with demo.store.open() as profile:
        assert profile.settings().forms == "off"
    assert post(client, "/settings/forms", forms="off").status_code == 303
    page = client.get("/settings").text
    assert "Not in this version." in page
    assert "held back, for everyone, while it has a further safety check" in page
    for choice in ("show", "auto"):
        radio = page.split(f'value="{choice}"', 1)[1].split(">", 1)[0]
        assert "disabled" in radio and "checked" not in radio


def test_the_app_offers_no_form_filling_even_if_the_setting_is_stored(client, demo):  # noqa: F811
    with demo.store.open() as profile:
        profile.save_settings(forms="show", forms_approved=9)
    demo.form_window = _never
    needs = client.get("/needs").text
    assert (
        "Orbit Data only takes requests through its web form. Fill it in, then tell Stealth."
        in needs
    )
    assert "/forms/" not in needs
    company = client.get(f"/cases/{ID}").text
    assert f"/cases/{ID}/forms" not in company and f"/forms/{ID}" not in company
    assert post(client, f"/cases/{ID}/forms").status_code == 400
    job, _page = wait_for_job(client, post(client, f"/forms/{ID}/fill"))
    assert job.state != "done"
    with demo.store.open() as profile:
        case = find_case(profile.conn, ID)
        assert case.status is Status.AWAITING_FORM
        assert not [
            e for e in events.for_case(profile.conn, case.id) if e["type"].startswith("form")
        ]
        assert engine.jurisdiction_of(profile) is not None  # the profile still opens


# An email only a web form ties to the person ------------------------------------------------------


@pytest.fixture
def gmail(world):
    """The one kind of mailbox where Stealth can tell who sent an email."""
    account = replace(world.profile.mail_account(), provider="gmail-password")
    world.profile.save_mail_account(account, password="pw")
    return world


@pytest.fixture
def form(gmail, monkeypatch):
    """A company with only a web form, which the person has filled in."""
    world = gmail
    world.brokers = registry(email_broker("acme"), form_broker("formco"))
    world.cycle()
    engine.form_done(world.profile, "formco")

    def never(*args):
        raise AssertionError("a website was visited")

    monkeypatch.setattr(verify, "_fetch", never)
    monkeypatch.setattr(verify, "_resolve", never)
    return world


FORM_LINK = "https://formco.example/verify?secret=abc"


def _from_formco(text=TEXT, link=FORM_LINK):
    message = EmailMessage(policy=email.policy.SMTP)
    message["From"], message["To"] = "noreply@formco.example", "test.person@example.org"
    message["Subject"], message["Date"] = "Confirm your removal request", at(START)
    message["Message-ID"] = email.utils.make_msgid(domain="formco.example")
    message.set_content(text.format(link))
    return checked_by_gmail(message.as_bytes(), "formco.example")


def _about(world, kind):
    case = find_case(world.profile.conn, "formco")
    return [e["payload"] for e in events.for_case(world.profile.conn, case.id) if e["type"] == kind]


def test_a_forms_confirmation_email_is_kept_for_the_person_with_the_reason(form):
    form.imap.add(_from_formco())
    report = process_inbox(form.profile, form.mailbox, form.brokers, follow_links=True)
    assert report.verified == [] and report.replies == ["formco Ltd"]
    (skipped,) = _about(form, "verify_skipped")
    assert skipped["reason"] == (
        "Stealth can't tell which request this link belongs to, so it's left for you"
    )
    assert skipped["held"] and _about(form, "link_opening") == []
    case = find_case(form.profile.conn, "formco")
    assert case.status is Status.REPLIED and case.deadline_on
    (task,) = [t for t in tasks.for_profile(form.profile) if t.company == "formco Ltd"]
    assert (task.button, task.href) == ("Read the reply", "/cases/formco")
    _no_button_leaves_the_app(form)
    # Its address isn't shown to use: nothing in the email proves it answers the form. The person
    # can still say they have used it.
    message = views.latest_reply(form.profile, case)
    assert message.link == "" and "Stealth won't let you click it" in message.link_note
    assert "link_confirmed" in dict(views.outcomes_for(case))
    after = engine.confirm(form.profile, "formco", "link_confirmed")
    assert after.status is Status.SENT and after.deadline_on == case.deadline_on


def test_saying_the_form_went_keeps_the_email_listed_and_opens_nothing(gmail, monkeypatch):
    """The usual order: the form, its email, and only then "I've filled in their form"."""
    world = gmail
    world.brokers = registry(email_broker("acme"), form_broker("formco"))
    world.cycle()
    monkeypatch.setattr(verify, "_fetch", None)
    world.imap.add(_from_formco())
    process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
    engine.form_done(world.profile, "formco")
    for _day in range(3):
        report = process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
        assert report.verified == [] and _about(world, "link_opening") == []
        assert "formco Ltd" in [t.company for t in tasks.for_profile(world.profile)]
    assert "couldn't match this email" in _about(world, "verify_skipped")[-1]["reason"]
    assert len(_about(world, "verify_skipped")) == 1  # said once, not every day


@pytest.mark.parametrize("answers_us", [True, False])
def test_only_an_email_that_answers_our_letter_has_its_link_opened(gmail, monkeypatch, answers_us):
    world, opened = gmail, []
    page = verify.Response(200, "Your removal request has been confirmed.")
    monkeypatch.setattr(verify, "_fetch", lambda request: opened.append(request.url) or page)
    monkeypatch.setattr(verify, "_resolve", lambda host: ["8.8.8.8"])
    world.cycle()
    link, address = "https://acme.example/verify?secret=abc", "privacy@acme.example"
    words = "To confirm your removal request, please click the link below:\n\n{}"
    raw = reply_to(world.sent_to(address).data, address, words.format(link), day=at(START))
    if not answers_us:
        kept = (b"in-reply-to:", b"references:", b"subject:")
        raw = b"\r\n".join(x for x in raw.split(b"\r\n") if not x.lower().startswith(kept))
    world.imap.add(checked_by_gmail(raw, "acme.example"))
    report = process_inbox(world.profile, world.mailbox, world.brokers, follow_links=True)
    assert opened == ([link] if answers_us else [])
    assert report.verified == (["acme Ltd"] if answers_us else [])
