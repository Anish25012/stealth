"""Reading the forms companies really have. Each made-up form here is shaped like some of the
real ones, and beside it is the same form with one thing changed so that it must be left alone.
Made-up people and companies only; the pages are on this computer."""

from dataclasses import replace

import pytest

from stealth.forms import flow
from stealth.forms.plan import FIRST_STEP, Field, Seen, for_myself, plain_kind, plan
from stealth.registry.details import FULL, NAME_EMAIL
from tests.forms_helpers import prepared, removal
from tests.test_forms_plan import BASE, decide
from tests.test_forms_safety import evil, go, setup, site, window  # noqa: F401

pytestmark = pytest.mark.usefixtures("held_back_features_on")

NAME, EMAIL = Field("n", "Name", required=True), Field("e", "Email", required=True)


def reasons(person, *fields, **changes):
    return " ".join(decide(person, *fields, **changes).blockers)


# The button ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "words",
    ["Submit", "Opt Out", "OPT OUT", "Remove Yourself", "Submit Opt-Out Request", "Delete my data"],
)
def test_words_that_send_this_request(person, words):
    assert decide(person, EMAIL, buttons={"b": words}).send == "b"


@pytest.mark.parametrize(
    "words",
    ["Subscribe", "Opt in", "Save", "Sign up", "Opt out of deletion", "Remove", "Buy", "Cancel"],
)
def test_words_that_do_not(person, words):
    p = decide(person, EMAIL, buttons={"b": words})
    assert p.blockers and not p.send and not p.values


@pytest.mark.parametrize(
    "words",
    ["Continue", "Next", "Get Code", "Begin Removal Process", "Send verification link", "Search"],
)
def test_words_that_only_lead_to_the_next_step(person, words):
    p = decide(person, EMAIL, buttons={"b": words})
    assert FIRST_STEP in p.blockers and not p.send and not p.values


def test_a_page_that_says_more_comes_after_the_form(person):
    near = (("Step 1 of 5: your details", False),)
    assert FIRST_STEP in decide(person, EMAIL, near=near).blockers
    near = (("Tell us in one step", False),)
    assert decide(person, EMAIL, near=near).send


def test_other_buttons_matter_only_if_they_might_send(person):
    calm = ("Clear the field", "x", "Learn More")
    assert decide(person, EMAIL, others=calm).send == "send"
    for words in ("Submit", "Send request", "Next"):
        assert "single send button" in reasons(person, EMAIL, others=(*calm, words))


BUTTONS = {
    "a clear button": ("<button type=button>Clear the field</button><button>Submit</button>", True),
    "a reset button": ("<input type=reset value=Reset><button>Submit</button>", True),
    "another that submits": ("<button>Submit</button><button>Submit request</button>", False),
    "a scripted twin": ("<button type=button>Submit</button><button>Submit</button>", False),
    "one that opens elsewhere": ("<button formtarget=_blank>Submit</button>", False),
    "one that subscribes": ("<button type=button>x</button><button>Subscribe</button>", False),
}


@pytest.mark.parametrize("name", BUTTONS)
def test_the_send_button_among_several(profile, site, setup, window, name):  # noqa: F811
    button, sends = BUTTONS[name]
    site.pages["/"] = removal(button=button)
    item, _out = go(profile, setup, window)
    assert bool(item.plan.values) is sends and len(site.posts) == sends


SWITCH = """<script>f.oninput=()=>{b.disabled=!(f.name.value&&f.email.value)}</script>"""


@pytest.mark.parametrize("wakes", [True, False])
def test_a_button_switched_off_until_the_form_is_filled_in(
    profile,
    site,  # noqa: F811
    setup,  # noqa: F811
    window,  # noqa: F811
    wakes,
):
    page = removal(button="<button id=b disabled>Submit</button>", more=SWITCH if wakes else "")
    site.pages["/"] = page.replace("name=name", "name=who").replace("f.name.", "f.who.")
    if wakes:
        assert go(profile, setup, window)[1].sent and len(site.posts) == 1
        return
    with pytest.raises(flow.StealthError, match="stays switched off"):
        prepared(profile, setup[0], window, setup[1])
    assert not site.posts


def test_a_switched_off_button_waits_for_the_robot_check(profile, site, setup, window):  # noqa: F811
    site.pages["/"] = removal(
        "<div class=g-recaptcha></div>", button="<button disabled>Submit</button>"
    )
    item = prepared(profile, setup[0], window, setup[1])
    assert item.plan.robot_check and item.plan.values and not site.posts


# The form itself --------------------------------------------------------------------------


@pytest.mark.parametrize("fits", [True, False])
def test_a_form_the_browser_does_not_check(profile, site, setup, window, fits):  # noqa: F811
    """`novalidate` is no reason to stop by itself, but then Stealth looks at the boxes."""
    page = removal(button="<button>Submit</button>").replace("<form", "<form novalidate")
    site.pages["/"] = page if fits else page.replace("name=name", "name=name pattern='[0-9]+'")
    if fits:
        assert go(profile, setup, window)[1].sent
        return
    with pytest.raises(flow.StealthError, match="doesn't accept"):
        prepared(profile, setup[0], window, setup[1])
    assert not site.posts


OTHER_FORMS = {
    "a search box": (
        "<form action=/find><input name=q><select name=t></select></form>",
        1,
    ),
    "a search box of type search": ("<form><input type=search name=x></form>", 1),
    "a sign-up": ("<form action=/news><input type=email name=email></form>", 0),
    "a search that posts": ("<form action=/find method=post><input name=q></form>", 0),
    "a search with more in it": ("<form><input name=q><input name=email></form>", 0),
}


@pytest.mark.parametrize("name", OTHER_FORMS)
def test_only_a_search_box_may_be_on_the_page_as_well(profile, site, setup, window, name):  # noqa: F811
    form, sends = OTHER_FORMS[name]
    site.pages["/"] = f"<header>{form}</header>" + removal()
    item, _ = go(profile, setup, window)
    assert bool(item.plan.values) is bool(sends) and len(site.posts) == sends
    if not sends:
        assert "more than one form" in item.plan.blockers[0]


@pytest.mark.parametrize("name", ["action", "method", "elements"])
def test_a_box_named_after_part_of_a_form(profile, site, setup, window, name):  # noqa: F811
    site.pages["/"] = removal(f"<input type=hidden name={name} value=''>")
    assert go(profile, setup, window)[1].sent and len(site.posts) == 1


def test_a_hidden_file_box_goes_empty_or_not_at_all(profile, site, setup, window):  # noqa: F811
    box = "<input type=file name=letter id=l style='display:none'>"
    page = removal(box).replace("<form", "<form enctype=multipart/form-data")
    site.pages["/"] = page
    item, out = go(profile, setup, window)
    assert out.sent and not item.plan.blockers


@pytest.mark.parametrize("how", ["words to press", "filled by a script"])
def test_a_file_box_that_asks_for_something(profile, site, setup, window, how):  # noqa: F811
    box = "<input type=file name=letter id=l style='display:none'>"
    if how == "words to press":
        site.pages["/"] = removal(box + "<label for=l>Choose a document</label>")
    else:
        site.pages["/"] = removal(
            box,
            more="<script>const d=new DataTransfer();d.items.add(new File(['x'],'a.txt'));"
            "l.files=d.files</script>",
        )
    item, _ = go(profile, setup, window)
    assert item.plan.blockers and not site.posts


@pytest.mark.parametrize(
    ("label", "ours"),
    [
        ("Enter Email Address", True),
        ("Please enter your email address", True),
        ("Enter your friend's email address", False),
        ("Enter email address of your agent", False),
        ("Re-enter the code we sent", False),
    ],
)
def test_a_label_that_tells_you_to_enter_it(person, label, ours):
    for kind in ("email", "text"):
        box = Field("x", label, "optout_email", kind, required=True)
        p = decide(person, NAME, box)
        assert ("x" in p.values) is ours is not bool(p.blockers)
    assert decide(person, NAME, replace(box, name="box7")).blockers
    assert decide(person, NAME, replace(box, name="agent_email")).blockers


# Boxes -------------------------------------------------------------------------------------

LABELS = {
    "said twice": ("<label for=x>Surname</label><input id=x name=x aria-label=Surname>", True),
    "with a star": ("<label for=x>Surname *</label><input id=x name=x aria-label=Surname>", True),
    "two different names": (
        "<label for=x>Surname</label><input id=x name=x aria-label='Your agent'>",
        False,
    ),
}


@pytest.mark.parametrize("name", LABELS)
def test_a_label_given_twice_is_read_once(profile, site, setup, window, name):  # noqa: F811
    box, filled = LABELS[name]
    page = removal(box.replace("<input", "<input required"))
    site.pages["/"] = page.replace("Full name", "First name").replace("name=name", "name=fname")
    item = prepared(profile, setup[0], window, setup[1])
    assert bool(item.plan.values) is filled
    if filled:
        assert ("last", "Person") in item.plan.typed


def test_a_star_beside_a_box_with_no_label_counts(profile, site, setup, window):  # noqa: F811
    row = "<div><div>Reference STAR</div><div><input name=ref></div></div>"
    site.pages["/"] = removal(row.replace("STAR", "*"))
    assert prepared(profile, setup[0], window, setup[1]).plan.blockers


def test_an_optional_box_with_no_label_is_left_empty(profile, site, setup, window):  # noqa: F811
    site.pages["/"] = removal("<div><div>Reference</div><div><input name=ref></div></div>")
    assert go(profile, setup, window)[1].sent and site.posts[0][1]["ref"] == [""]


TRAPS = [
    "Leave this field empty",
    "Leave blank",
    "Please leave this box blank",
    "Do not fill this in",
]


@pytest.mark.parametrize("label", TRAPS)
def test_a_trap_for_robots_is_left_empty(person, label):
    p = decide(person, EMAIL, Field("t", label, "website", required=True))
    assert p.values.keys() == {"e"} and not p.blockers


@pytest.mark.parametrize(
    "trap",
    [
        Field("t", "Leave this field empty", "website", value="x"),
        Field("t", "Leave this field empty if you have an account number", required=True),
        Field("t", "Leave us a message about your account number", required=True),
    ],
)
def test_what_only_looks_like_one(person, trap):
    assert decide(person, EMAIL, trap).blockers


def test_every_box_is_needed_when_the_page_says_so(person):
    boxes = (EMAIL, Field("t", "Town"))
    assert decide(person, *boxes, details=NAME_EMAIL).values.keys() == {"e"}
    for words in (
        "Please complete the form below in its entirety.",
        "All fields are required.",
        "Fill in all the fields to go on.",
    ):
        assert decide(person, *boxes, details=NAME_EMAIL, words=words).blockers
        assert decide(person, *boxes, details=FULL, words=words).values.keys() == {"e", "t"}
    marked = "All fields marked with a star are required."
    assert decide(person, *boxes, details=NAME_EMAIL, words=marked).send


def test_the_only_box_under_a_heading_that_asks_for_an_email(person):
    box = Field("x", "someone@example.org", "form_fields[name]", "email")
    heading = "PLEASE INPUT YOUR EMAIL HERE\nDo Not Sell Request"
    assert decide(person, box, heading=heading).values == {"x": person.emails[0]}
    for changed in (
        {"heading": "Do Not Sell Request"},
        {"heading": "Please input your friend's email here"},
    ):
        assert decide(person, box, **changed).blockers
    assert decide(person, box, Field("y", "Notes"), heading=heading).blockers
    assert decide(person, replace(box, name="friend[email2]"), heading=heading).blockers


@pytest.mark.parametrize(
    ("label", "name", "value"),
    [
        ("Street address", "address", "1 Example Road"),
        ("County", "state", None),
        ("Address", "address1", "1 Example Road, London, SW1A 1AA"),
    ],
)
def test_where_a_label_and_a_name_differ(person, label, name, value):
    person.addresses = ["1 Example Road, London, SW1A 1AA"]
    boxes = [Field("x", label, name)]
    if value == "1 Example Road":
        boxes += [Field("t", "Town/City"), Field("p", "Postcode")]
    p = decide(person, EMAIL, *boxes)
    assert not p.blockers and p.values.get("x") == value


STATES = [("", "Select a State"), ("AL", "Alabama")]


def test_a_us_state_is_never_guessed(person):
    state = Field("s", "State *", type="select", required=True, options=STATES)
    assert "a US state" in reasons(person, EMAIL, state)
    for text in ("Outside the US", "All States", "Not in the US"):
        given = replace(state, options=[*STATES, ("x", text)])
        assert decide(person, EMAIL, given).values["s"] == "x"
        twice = replace(given, options=[*given.options, ("y", "Non-US")])
        assert decide(person, EMAIL, twice).blockers
    person.country = "US"
    assert decide(person, EMAIL, replace(state, options=[*STATES, ("x", "All States")])).blockers


TICKS = ("Delete my data", "Access my data", "I want to opt-out of emails from Orbit")


@pytest.mark.parametrize(
    ("labels", "ticked"),
    [
        (TICKS, "0"),
        ((*TICKS, "General questions"), "0"),
        ((*TICKS, "Opt out of the sale of my data"), ""),  # two that might be meant
        (("Do not sell my personal information",), ""),  # with nothing beside it to choose from
        (("Delete my account and data", "Access my data"), ""),
        (("Access my data", "Correct my data"), ""),
        (("I confirm that I want you to delete my data",), ""),  # a declaration, not a choice
        (("I agree that you may delete my data",), ""),
        ((*TICKS, "Send me offers"), ""),
    ],
)
def test_tick_boxes_for_the_kind_of_request(person, labels, ticked):
    boxes = [Field(str(i), t, "nature", "checkbox") for i, t in enumerate(labels)]
    p = decide(person, EMAIL, *boxes)
    assert p.values == ({"e": person.emails[0], ticked: True} if ticked else {})
    assert bool(p.blockers) is not bool(ticked)
    already = [replace(b, checked=b.key == "1") for b in boxes]
    if len(boxes) > 1:
        assert decide(person, EMAIL, *already).blockers


def test_which_law_applies(person):
    options = [("c", "CCPA (California)"), ("g", "GDPR (Non US Requests)")]
    law = Field("l", "Regulation*", type="select", required=True, options=options)
    assert decide(person, EMAIL, law).values["l"] == "g"
    for changed in (
        replace(law, options=options[:1]),
        replace(law, options=[*options, ("u", "UK GDPR")]),
        replace(law, options=[("g", "I waive the GDPR")]),
        replace(law, label="Regulation number"),
    ):
        assert not decide(person, EMAIL, changed).values


def test_words_for_their_own_customers_are_not_marketing(person):
    calm = "Email us if you are a customer or partner of Orbit and have questions."
    assert decide(person, EMAIL, words=calm).send
    ending = "For information on how to unsubscribe, see our privacy notice."
    assert decide(person, EMAIL, words=ending).send
    assert "mentions marketing" in reasons(person, EMAIL, words="We subscribe you. " + ending)
    for words in (
        "We share this with every customer or partner of Orbit.",
        calm + " Partner offers",
    ):
        assert "mentions marketing" in reasons(person, EMAIL, words=words)


@pytest.mark.parametrize(
    "label",
    [
        "I agree to the privacy notice for handling this request",
        "I agree to the Terms of Use",
        "I consent to this",
    ],
)
def test_agreeing_is_the_persons_to_do(person, label):
    assert decide(person, EMAIL, Field("x", label, type="checkbox", required=True)).blockers


# What the request is, and whose --------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "picked"),
    [
        (["Access Information", "Delete Information"], "Delete Information"),
        (["Get a copy", "Delete all records of my data"], "Delete all records of my data"),
        (["Know more", "Opt out of the sale of my data"], "Opt out of the sale of my data"),
        (["Access my data", "Do not sell my personal information"],) * 1
        + ("Do not sell my personal information",),
        (["Delete my data", "Opt out of the sale of my data"], ""),  # two that might be meant
        (["Access my data", "Do not delete my data"], ""),
        (["Access my data", "Delete my account"], ""),
        (["Access my data", "Remove me from your mailing list"], ""),
        (["Delete my data and send me a copy"], ""),
        (["Access my data", "Correct my data"], ""),
    ],
)
def test_the_kind_of_request(person, options, picked):
    assert plain_kind(options) == picked
    radios = [Field(str(i), t, "what", "radio", True) for i, t in enumerate(options)]
    p = decide(person, EMAIL, *radios)
    assert p.values == ({"e": person.emails[0], str(options.index(picked)): True} if picked else {})
    listed = Field("r", "Request type", type="select", options=[(t, t) for t in options])
    if options[0] != "Delete my data":  # the exact words, which were enough in 0.5.2 as well
        assert decide(person, EMAIL, listed).values.get("r", "") == picked


@pytest.mark.parametrize(
    ("options", "picked"),
    [
        (["Myself", "For someone else (I am an authorised agent)"], "Myself"),
        (["This request is for myself.", "Another person"], "This request is for myself."),
        (["Myself", "My company"], ""),
        (["Myself"], ""),
        (["Someone else", "A parent"], ""),
        (["Myself and my family", "Someone else"], ""),
    ],
)
def test_who_the_request_is_for(person, options, picked):
    assert for_myself(options) == picked
    radios = [Field(str(i), t, "submitter", "radio", True) for i, t in enumerate(options)]
    p = decide(person, EMAIL, *radios)
    assert bool(p.values) is bool(picked)
    if picked:
        assert p.values["0"] is True and "whose" in p.filled


# Words that mean something else here ------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "calm"),
    [
        ("Your pseudonymous user ID for our platform", True),
        ("For identification and quality purposes", True),
        ("User ID card", False),
        ("Your ID", False),
        ("Photo ID", False),
        ("Upload identification for our purposes", False),
        ("Send identification and proof", False),
    ],
)
def test_what_is_and_is_not_proof_of_identity(person, label, calm):
    said = reasons(person, EMAIL, Field("x", label))
    assert ("proof of identity" in said) is not calm


@pytest.mark.parametrize(
    ("label", "calm"),
    [
        ("Correct / update my data", True),
        ("Send me updates", False),
        ("Update me about your data products", False),
        ("Update my data and send me offers", False),
    ],
)
def test_what_is_and_is_not_marketing(person, label, calm):
    said = reasons(person, EMAIL, Field("x", label, type="checkbox"))
    assert ("marketing" in said) is not calm


@pytest.mark.parametrize(
    ("words", "stops"),
    [
        (
            "Automated tools and AI agents are blocked, so the form must be completed manually.",
            True,
        ),
        ("This form must be filled in by hand.", True),
        ("Please do not use bots to send this form.", True),
        ("Bots will be rejected.", True),
        ("Our automated systems will delete your data within a month.", False),
        ("The form can be completed in two minutes.", False),
        ("Requests are blocked for 24 hours if you send too many.", False),
    ],
)
def test_a_company_that_wants_its_form_done_by_hand(person, words, stops):
    p = decide(person, NAME, EMAIL, page=words)
    assert any("by hand" in b for b in p.blockers) is stops is not bool(p.values)


@pytest.mark.parametrize(
    ("words", "stops"),
    [
        (
            "By clicking Submit button, you agree to our Policy and Terms & Conditions.",
            True,
        ),
        ("By submitting this form you are agreeing to our Terms of Service.", True),
        ("By submitting this form you confirm the details are yours.", False),
        ("You can read our terms and conditions on our site.", False),
    ],
)
def test_sending_that_agrees_to_their_terms(person, words, stops):
    p = decide(person, EMAIL, page=words)
    assert any("their terms" in b for b in p.blockers) is stops is not bool(p.values)


def test_nothing_new_gets_past_what_always_stops(person):
    """The widest reading of a form, with one thing on it that is never Stealth's to do."""
    form = replace(
        BASE,
        fields=[EMAIL, Field("t", "Leave blank"), Field("m", "Myself", "who", "radio", True),
                Field("o", "Someone else", "who", "radio")],
        buttons={"b": "Opt Out"},
        off=("b",),
        others=("Clear",),
    )  # fmt: skip
    assert isinstance(form, Seen)
    from stealth.core.jurisdictions import for_country

    def read(*more):
        seen = replace(form, fields=[*form.fields, *more])
        return plan(seen, person, None, FULL, for_country("GB"), {"orbit.example"})

    assert read().send == "b"
    for more in (
        Field("x", "Send me marketing emails", type="checkbox"),
        Field("x", "I agree to the Terms of Use", type="checkbox", required=True),
        Field("x", "Upload a letter", type="file"),
        Field("x", "Signature"),
        Field("x", "Card number"),
        Field("x", "Password", type="password"),
        Field("x", "Mobile advertising ID"),
        Field("x", "Job title", required=True),
    ):
        assert read(more).blockers and not read(more).values


# Forms a script sends -----------------------------------------------------------------------------

SCRIPT = """<script>f.addEventListener('submit',e=>{e.preventDefault();
const d=new FormData(f); fetch('%s',{method:'POST',headers:{'Content-Type':'%s'},body:%s})
 .then(r=>r.text()).then(t=>{document.body.textContent=t})})</script>"""
FIELDS, JSON = "application/x-www-form-urlencoded", "application/json"
SCRIPTED = {
    "the same boxes to the form's own address": ("/submit", FIELDS, "new URLSearchParams(d)", True),
    "to an address of its own": ("/api/v1/requests", FIELDS, "new URLSearchParams(d)", False),
    "with something added": (
        "/submit",
        FIELDS,
        "new URLSearchParams([...d,['source','web']])",
        False,
    ),
    "in a shape of its own": (
        "/api/v1/requests",
        JSON,
        "JSON.stringify({person:Object.fromEntries(d),type:'delete'})",
        False,
    ),
}


@pytest.mark.parametrize("name", SCRIPTED)
def test_what_a_script_may_send(profile, site, setup, window, name):  # noqa: F811
    """Only what the person saw, to the address read off the form. A form that names no address
    for its script can't meet that, which is why such forms are still left to the person."""
    to, kind, body, goes = SCRIPTED[name]
    site.pages["/"] = removal(more=SCRIPT % (to, kind, body))
    _item, out = go(profile, setup, window)
    assert out.sent is goes and len(site.posts) == goes


def test_a_form_with_no_method_of_its_own_is_left_alone(profile, site, setup, window):  # noqa: F811
    site.pages["/"] = removal().replace(' method="post"', "")
    item, _ = go(profile, setup, window)
    assert "privately by POST" in " ".join(item.plan.blockers) and not site.posts
