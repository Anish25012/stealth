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
        # The only address box there is gets all of it: no part is dropped.
        ("Address|Address line 1|Address1", "1 Example Road, Flat Two, London, SW1A 1AA"),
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


# What a form must say about itself, and what stops Stealth ------------------------------------


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("12 Acacia Avenue, Bristol, BS1 4DJ, UK", {"t": "Bristol", "p": "BS1 4DJ"}),
        ("12 Acacia Avenue, Bristol, BS1 4DJ, United Kingdom", {"t": "Bristol", "p": "BS1 4DJ"}),
        ("Flat 2, 12 Acacia Avenue, BS1 4DJ", {"p": "BS1 4DJ"}),  # no town to be sure of
        ("12 Acacia Avenue, Bristol, Avon", {}),
    ],
)
def test_the_parts_of_an_address(person, address, expected):
    person.addresses = [address]
    assert decide(person, Field("t", "Town"), Field("p", "Postcode")).values == expected
    whole = decide(person, Field("a", "Address")).values["a"]
    assert whole.startswith(address.split(",")[0]) and "UK" not in whole


L1, L2, TOWN, COUNTY, POST, ONE = "1", "2", "t", "c", "p", "a"
NAMES = {
    L1: "Address line 1",
    L2: "Address line 2",
    TOWN: "Town",
    COUNTY: "County",
    POST: "Postcode",
    ONE: "Address",
}
FLAT = "Flat 2, 12 Acacia Avenue, Bristol, BS1 4DJ"
READING = "12 Acacia Avenue, Reading, Berkshire, RG1 4DJ"
ABROAD = "12 Rue de la Paix, 75002 Paris"


def address_in(person, address, boxes):
    person.addresses = [address]
    return decide(person, *(Field(b, NAMES[b]) for b in boxes))


@pytest.mark.parametrize(
    ("address", "boxes", "expected"),
    [
        (FLAT, "12tp", ["Flat 2", "12 Acacia Avenue", "Bristol", "BS1 4DJ"]),
        (FLAT, "1tp", ["Flat 2, 12 Acacia Avenue", "Bristol", "BS1 4DJ"]),
        (FLAT, "1p", ["Flat 2, 12 Acacia Avenue, Bristol", "BS1 4DJ"]),
        (FLAT, "12", ["Flat 2", "12 Acacia Avenue, Bristol, BS1 4DJ"]),
        (FLAT, "12tcp", ["Flat 2", "12 Acacia Avenue", "Bristol", None, "BS1 4DJ"]),
        (FLAT, "a2tp", ["Flat 2", "12 Acacia Avenue", "Bristol", "BS1 4DJ"]),
        (FLAT, "a", [FLAT]),
        (FLAT, "1", [FLAT]),
        (READING, "1tcp", ["12 Acacia Avenue", "Reading", "Berkshire", "RG1 4DJ"]),
        (READING, "1cp", ["12 Acacia Avenue, Reading", "Berkshire", "RG1 4DJ"]),
        (READING, "1p", ["12 Acacia Avenue, Reading, Berkshire", "RG1 4DJ"]),
        (READING, "tp", ["Reading", "RG1 4DJ"]),
        ("Rose Cottage, Ambridge, BM1 1AA", "12tp", ["Rose Cottage", None, "Ambridge", "BM1 1AA"]),
        (
            "Rose Cottage, Mill Lane, Ambridge, BM1 1AA",
            "1tp",
            ["Rose Cottage, Mill Lane", "Ambridge", "BM1 1AA"],
        ),
        (
            "Flat 2, Elm House, 12 Acacia Avenue, Bristol, BS1 4DJ",
            "12tp",
            ["Flat 2", "Elm House, 12 Acacia Avenue", "Bristol", "BS1 4DJ"],
        ),
        (
            "12 High Road, Ealing, London W5 1AA, England, UK",
            "12tp",
            ["12 High Road", "Ealing", "London", "W5 1AA"],
        ),
        ("12 Elvet Hill\nDurham\nDH1 1AA", "1tp", ["12 Elvet Hill", "Durham", "DH1 1AA"]),
        (ABROAD, "a", [ABROAD]),
        (ABROAD, "12", ["12 Rue de la Paix", "75002 Paris"]),
    ],
)
def test_every_part_of_an_address_has_its_place(person, address, boxes, expected):
    p = address_in(person, address, boxes)
    assert not p.blockers
    assert [p.values.get(b) for b in boxes] == expected


@pytest.mark.parametrize(
    ("address", "boxes"),
    [
        (READING, "1tp"),  # nowhere for the county
        (FLAT, "1t"),  # nor for the postcode
        ("12 Acacia Avenue, Reading, Royal Berks, RG1 4DJ", "12tp"),  # a county nobody lists
        ("12 Acacia Avenue, Clifton, Bristol, BS8 1AA", "12tp"),  # looks just the same
        ("12 Acacia Avenue, Berkshire, RG1 4DJ", "1tp"),  # no town at all
        ("Flat 2, 12 Acacia Avenue, BS1 4DJ", "1tp"),
        ("12 Acacia Avenue Bristol BS1 4DJ", "1tp"),
        ("12 Acacia Avenue, Bristol", "1p"),
        (ABROAD, "1tp"),
        (ABROAD, "1p"),
    ],
)
def test_an_address_stealth_cannot_place_is_left_to_the_person(person, address, boxes):
    p = address_in(person, address, boxes)
    assert "which part of your address" in " ".join(p.blockers) and not p.values


def test_an_address_abroad_is_not_split(person):
    person.country = "FR"
    assert address_in(person, FLAT, "1").values == {"1": FLAT}
    assert address_in(person, FLAT, "1tp").blockers


def test_part_of_an_address_that_does_not_fit(person):
    person.addresses = [FLAT]
    fields = [Field("1", "Address line 1", max_length=10), Field("t", "Town")]
    assert decide(person, *fields, Field("p", "Postcode")).blockers


def test_an_address_the_company_may_not_have(person):
    person.addresses = [READING]
    p = decide(
        person,
        Field("e", "Email"),
        Field("1", "Address line 1"),
        Field("t", "Town"),
        details=NAME_EMAIL,
    )
    assert p.values.keys() == {"e"} and not p.blockers


# Boxes that aren't surely the person's ---------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "name"),
    [
        ("Contact", ""),
        ("Contact", "tel"),
        ("Full name", "agent_name"),
        ("Full name", "representative[name]"),
        ("Phone", "guardianPhone"),
        ("Postcode", "previous_postcode"),
    ],
)
def test_a_box_that_may_be_for_something_else(person, label, name):
    email, box = Field("e", "Email"), Field("x", label, name)
    p = decide(person, email, box)
    assert "x" not in p.values and "e" in p.values
    assert decide(person, email, replace(box, required=True)).blockers


@pytest.mark.parametrize("label", ["Full name", "Phone", "Postcode", "First name"])
def test_the_same_box_twice_is_left_to_the_person(person, label):
    p = decide(person, Field("e", "Email"), Field("a", label), Field("b", label))
    assert "same thing twice" in " ".join(p.blockers) and not p.values
    unseen = decide(person, Field("a", label), Field("b", label, visible=False))
    assert unseen.values.keys() == {"a"}


def test_a_form_that_is_not_there_is_said_plainly(person):
    for several in (True, False):
        reasons = " ".join(
            decide(
                person, action="", method="", other_forms=several, buttons={}, purpose=False
            ).blockers
        )
        assert reasons and "outside the company's approved site" not in reasons


@pytest.mark.parametrize(
    "fields",
    [
        [Field("f", "First name *"), Field("l", "Last name *"), Field("e", "Email *")],
        [Field("f", "First name", required=True), Field("e", "Email")],
        [
            Field("e", "Email"),
            Field("1", "Access my data", "kind", "radio"),
            Field("2", "Delete my data", "kind", "radio"),
            Field("3", "Erase my data", "kind", "radio"),
        ],
        [Field("e", "Email"), Field("1", "Access my data", "kind", "radio")],
    ],
    ids=["three names", "required", "two of them", "none of them"],
)
def test_nothing_that_looks_required_is_left_blank(person, fields):
    person.display_name = "Maria Garcia Lopez"  # which of these is the surname isn't known
    p = decide(person, *fields)
    assert p.blockers and not p.values


def test_the_reasons_use_plain_words(person):
    person.display_name = "Maria Garcia Lopez"
    p = decide(person, Field("l", "Surname", required=True))
    assert "your surname" in " ".join(p.blockers) and "required last box" not in str(p.blockers)


@pytest.mark.parametrize(
    "heading",
    [
        "Cancel my deletion request",
        "Withdraw your opt-out request",
        "Contact sales about removals",
        "Delete your data by joining our newsletter",
        "Create an account to delete your data",
    ],
)
def test_a_heading_that_says_something_else(person, heading):
    fields = [Field("n", "Name"), Field("e", "Email")]
    assert decide(person, *fields, heading=heading).blockers
    assert not decide(person, *fields, heading="Delete my data").blockers


@pytest.mark.parametrize("label", ["Email", "Alternative email", "Confirm email"])
def test_a_second_email_box(person, label):
    p = decide(person, Field("a", "Email address"), Field("b", label))
    assert ("b" in p.values) is (label == "Confirm email")


# Seen on real forms --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "ours"),
    [
        ("Delete my information", True),
        ("Delete information", True),
        ("Data deletion", True),
        ("Remove me from your database", True),
        ("Delete my personal data", True),
        ("Erasure request", True),
        ("Remove me from your mailing list", False),
        ("Do not delete my data", False),
        ("Cancel deletion", False),
        ("Access my information", False),
    ],
)
def test_choices_that_mean_deletion(person, text, ours):
    options = [("a", "Access my data"), ("b", text)]
    p = decide(person, Field("r", "Request type", "request", "select", True, options))
    assert p.values == ({"r": "b"} if ours else {}) and bool(p.blockers) is not ours


@pytest.mark.parametrize("label", ["Delete my data", "Access my data", "Do not sell my data"])
def test_an_unmarked_kind_of_request_is_never_skipped(person, label):
    p = decide(person, Field("e", "Email"), Field("t", label, "t", "checkbox"))
    assert "which of the form's choices" in " ".join(p.blockers) and not p.values


@pytest.mark.parametrize("label", ["Android ID", "Device ID", "Mobile Advertising ID", "IDFA"])
def test_a_device_id_is_not_proof_of_identity(person, label):
    p = decide(person, Field("e", "Email"), Field("d", label))
    assert "device or advertising ID" in " ".join(p.blockers)
    assert "proof of identity" not in " ".join(p.blockers)
    assert "proof of identity" in " ".join(decide(person, Field("d", "ID")).blockers)


@pytest.mark.parametrize(
    ("label", "name", "filled"),
    [
        ("you@company.com", "email", True),
        ("Enter your email", "your_email", True),
        ("e.g. name@example.com", "email_address", True),
        ("you@company.com", "box1", False),
        ("Enter your email", "manager", False),
        ("Friend's email", "email", False),
        ("Enter your manager's email", "email", False),
    ],
)
def test_an_example_as_the_label_of_an_email_box(person, label, name, filled):
    p = decide(person, Field("e", label, name, "email", required=True))
    assert bool(p.values) is filled and bool(p.blockers) is not filled
    assert not decide(person, Field("e", label, name, required=True)).values  # not type=email
