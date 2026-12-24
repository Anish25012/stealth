from dataclasses import replace

import pytest

from stealth.core.jurisdictions import for_country
from stealth.forms.flow import can_offer_auto
from stealth.forms.plan import Field, Seen, allowed, plan
from stealth.profiles.models import DEFAULT_SETTINGS, Settings
from stealth.registry.details import FULL, NAME_EMAIL

URL = "https://forms.orbit.example/request"
BASE = Seen(URL, URL, "POST", [], {"send": "Submit request"})


@pytest.fixture(autouse=True)
def _auto_unlocked(monkeypatch):
    """These tests cover the automatic path itself; the shipped lock has its own test."""
    monkeypatch.setattr("stealth.forms.flow.AUTO_ALLOWED", True)


def decide(person, *fields, details=FULL, **changes):
    return plan(
        replace(BASE, fields=list(fields), **changes),
        person,
        None,
        details,
        for_country("GB"),
        {"orbit.example", "named.example"},
    )


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        ("Full name|Your name|Contact name", "Test Person"),
        ("First name|Given name|Forename", "Test"),
        ("Last name|Surname|Family name", "Person"),
        ("Email|E-mail address|Confirm email|Repeat email address", "test.person@example.org"),
        ("Phone|Mobile number|Telephone number", "+44 7700 900123"),
        ("Address line 1|Address1|Street address 1", "1 Example Road"),
        ("Address line 2|Address2|Street address 2", "Flat Two"),
        ("City|Town|Town or city", "London"),
        ("Postcode|ZIP code|Postal code", "SW1A 1AA"),
        ("Country|Country of residence|Country name", "United Kingdom"),
    ],
)
def test_details(person, labels, expected):
    person.addresses = ["1 Example Road, Flat Two, London, SW1A 1AA"]
    for label in labels.split("|"):
        assert decide(person, Field("a", label, required=True)).values == {"a": expected}


@pytest.mark.parametrize("label", ["Phone", "Postal address", "Country", "Town", "Post code"])
def test_minimum(person, label):
    f = Field("a", label)
    assert not decide(person, f, details=NAME_EMAIL).values
    assert decide(person, replace(f, required=True), details=NAME_EMAIL).blockers


def test_missing_unknown_and_hidden(person):
    person.phones = []
    for f in [
        Field("a", "Phone"),
        Field("a", "Moon"),
        Field("a", "Name", max_length=2),
        Field("a", "Name", visible=False),
        Field("a", "Email", autocomplete="tel"),
    ]:
        assert not decide(person, f).values
        assert decide(person, replace(f, required=True)).blockers


@pytest.mark.parametrize(
    "url",
    [
        "http://orbit.example",
        "https://orbit.example.evil.test",
        "https://badexample",
        "https://user@orbit.example",
        "https://orbit.example:9000",
        "https://127.0.0.1",
        "https://10.0.0.1",
        "https://[::1]",
        "https://localhost",
    ],
)
def test_urls(person, url):
    for key in ("url", "action"):
        p = decide(person, Field("a", "Name"), **{key: url})
        assert p.blockers and not p.values and not p.send
    assert decide(person, Field("a", "Name"), action="https://named.example").send


def test_demo_only():
    origin = "http://127.0.0.1:8080"
    assert allowed(origin + "/form", [], origin)
    assert not allowed(origin, ["127.0.0.1"])
    assert not allowed(origin + "1", [], origin)
    assert not allowed("http://10.0.0.1:8080", [], "http://10.0.0.1:8080")


@pytest.mark.parametrize(
    ("kind", "label"),
    [
        ("file", "Photo"),
        ("password", "New password"),
        ("text", "Signature"),
        ("text", "Payment"),
        ("text", "Passport"),
        ("checkbox", "Create an account"),
    ],
)
def test_forbidden(person, kind, label):
    p = decide(person, Field("a", label, type=kind), Field("b", "Name"))
    assert p.blockers and not p.values


@pytest.mark.parametrize(
    "label",
    [
        "I confirm I am the person this request is about",
        "I confirm the information is accurate",
        "I agree to the privacy notice for handling this request",
    ],
)
def test_declarations(person, label):
    f = Field("a", label, type="checkbox")
    assert decide(person, f).values == {"a": True}
    for word in [
        "marketing",
        "offers",
        "newsletters",
        "partners",
        "updates",
        "promotions",
        "anything",
    ]:
        extra = replace(f, label=f"{label} and accept {word}")
        assert not decide(person, extra).values
        assert decide(person, replace(extra, required=True)).blockers


def test_robot(person):
    p = decide(person, Field("a", "Name"), robot_check=True)
    assert p.robot_check and p.values and not p.blockers


def test_choices(person):
    f = Field(
        "a", "Request type", type="select", options=[("a", "Access"), ("d", "Delete my data")]
    )
    assert decide(person, f).values == {"a": "d"}
    assert decide(person, replace(f, options=[*f.options, ("b", "Erasure")])).blockers
    radio = Field("b", "Right to erasure", "request_type", "radio", True)
    assert decide(person, radio, replace(radio, label="Access", key="c")).values == {"b": True}
    for label in ["Details of your request", "Message", "Request details"]:
        message = decide(person, Field("a", label, type="textarea")).values["a"]
        assert message == "Please erase my personal data under the UK GDPR."


def test_signals(person):
    for f in [
        Field("a", "", type="email"),
        Field("a", "", name="confirmEmail"),
        Field("a", "", autocomplete="email"),
    ]:
        assert decide(person, f).values["a"] == person.emails[0]


@pytest.mark.parametrize(
    "changes",
    [
        {"buttons": {}},
        {"buttons": {"a": "Send", "b": "Send"}},
        {"buttons": {"a": "Buy"}},
        {"other_forms": True},
        {"method": "GET"},
    ],
)
def test_changed(person, changes):
    p = decide(person, Field("a", "Email"), **changes)
    assert p.blockers and not p.send and not p.values


@pytest.mark.usefixtures("held_back_features_on")  # the offer itself; it is held back for now
def test_offer():
    s = Settings(**DEFAULT_SETTINGS)
    assert not can_offer_auto(s)
    for mode, count, offer in [
        ("show", 2, False),
        ("show", 3, True),
        ("auto", 4, False),
        ("off", 3, False),
    ]:
        assert can_offer_auto(replace(s, forms=mode, forms_approved=count)) is offer
