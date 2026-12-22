"""Nothing of the person's may survive blanking, in any field. All details here are made up."""

import json

import pytest

from stealth.core import redact
from stealth.profiles.models import Person

PERSON = Person(
    display_name="Sam Sample",
    names=["Samantha Q. Sample-Jones"],
    emails=["sam.sample99@example.test", "s_sample@example.org"],
    addresses=["2 Sample Street, Leeds, LS1 1AA", "Flat 4, 19 Made-Up Road\nYork YO1 9ZZ"],
    phones=["07700 900123", "+44 20 7946 0958"],
    date_of_birth="1990-02-03",
)
SECRETS = [
    "Sam", "Sample", "Samantha", "Jones", "sam.sample99@example.test", "s_sample@example.org",
    "sam.sample99", "s_sample", "Sample Street", "Leeds", "LS1 1AA", "LS11AA", "Made-Up Road",
    "York", "YO1 9ZZ", "07700 900123", "07700900123", "7700 900123", "+44 7700 900123",
    "+44 20 7946 0958", "020 7946 0958", "1990-02-03",
]  # fmt: skip
EXTRA = ["helper@example.net"]

# One piece of text per place a detail has turned up in real replies.
FIELDS = {
    "greeting": "Dear Mr. Sample,\nHi Sam, thank you.\nHello SAMANTHA SAMPLE-JONES",
    "greeting, a spelling Stealth doesn't hold": "Dear Mr. Sampel,\nwe have your request.",
    "a surname Stealth doesn't hold": "Case 7 : Right of Erasure - Sam Unheldname\nMr Unheldname,"
    " Sam Middle Unheldname wrote",
    "body": "We hold sam.sample99@example.test and S_Sample@Example.org at 2 sample street, LEEDS.",
    "phone": "We don't have 07700900123 or +44 7700 900123 or (020) 7946-0958 on file.",
    "postcode": "Records for ls1 1aa and YO19ZZ were checked.",
    "mailto": "<mailto:sam.sample99@example.test> and sam.sample99@example.test<mailto:x>",
    "quoted header": 'On Mon, 7 Dec 2026 "Sam Sample" <sam.sample99@example.test> wrote:',
    "subject": "Case 00123 : Right of Erasure - Sam Sample [Ref STL-2458BD4F]",
    "sender": "Sam Sample <s_sample@example.org>",
    "link": "https://portal.example.com/verify?email=sam.sample99%40example.test&name=Sam",
    "date of birth": "Born 1990-02-03.",
    "helper": "Copied to helper@example.net as asked.",
    "stored reading": json.dumps(
        {
            "kind": "unknown",
            "quote": "Dear Sam, we deleted s_sample@example.org",
            "addresses": ["sam.sample99@example.test", "privacy@company.test"],
            "urls": ["https://company.test/c/sam.sample99@example.test"],
            "nested": [{"sam.sample99@example.test": ["Leeds", {"deep": "07700 900123"}]}],
        }
    ),
}


def _readable(text: str) -> list[str]:
    lowered = text.lower()
    squeezed = "".join(c for c in text if c.isdigit())
    found = [s for s in [*SECRETS, *EXTRA] if s.lower() in lowered]
    found += [n for n in ("7700900123", "2079460958") if n in squeezed]
    return found


@pytest.mark.parametrize("field", FIELDS)
def test_nothing_of_the_person_survives_in_any_field(field):
    text = FIELDS[field]
    if field == "stored reading":
        cleaned = redact.safe(json.loads(text), PERSON, ["company.test"], EXTRA)
    else:
        cleaned = redact.safe(text, PERSON, ["company.test"], EXTRA)
    assert _readable(cleaned) == [], field
    for unheld in ("Sampel", "Unheldname", "Middle"):
        assert unheld not in cleaned


def test_the_companys_own_address_and_site_are_kept():
    cleaned = redact.safe(
        "Write to privacy@company.test or dpo@mail.company.test, "
        "see https://company.test/privacy/x (not other@elsewhere.test).",
        PERSON,
        ["company.test"],
    )
    assert "privacy@company.test" in cleaned and "dpo@mail.company.test" in cleaned
    assert "https://company.test/…" in cleaned and "elsewhere" not in cleaned


def test_the_check_names_the_kind_of_leak_and_never_the_detail():
    assert redact.leaks("call 07700 900 123 now", PERSON) == ["a number"]
    assert redact.leaks("for sam.sample99@example.test", PERSON) == [
        "a name or address",
        "an email address",
    ]
    assert redact.leaks("nothing of theirs here, on 12 March", PERSON) == []


def test_safe_refuses_to_return_a_leak(monkeypatch):
    monkeypatch.setattr(redact, "blank", lambda text, *_a, **_k: text)  # a blanking that misses
    with pytest.raises(redact.LeakError) as caught:
        redact.safe("Dear Sam Sample of Leeds", PERSON)
    assert "Sam" not in str(caught.value) and "Leeds" not in str(caught.value)


def test_short_words_are_not_treated_as_details():
    person = Person(display_name="Jo Li", emails=["jo@example.test"])
    assert "to you" in redact.safe("We wrote to you in July.", person)
