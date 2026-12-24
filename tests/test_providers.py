import pytest

from stealth.mail.providers import detect
from stealth.profiles.models import PROVIDERS


@pytest.mark.parametrize(
    ("address", "kind", "key"),
    [
        ("sam@" + domain, kind, key)
        for kind, key, domains in [
            ("google", "gmail", "gmail.com googlemail.com"),
            ("password", "icloud", "me.com mac.com icloud.com"),
            ("password", "yahoo", "yahoo.co.uk yahoo.com ymail.com rocketmail.com yahoo.fr"),
            (
                "microsoft",
                None,
                "outlook.com hotmail.co.uk live.com msn.com live.fr outlook.de hotmail.it",
            ),
            ("other", None, "example.test notgmail.com"),
        ]
        for domain in domains.split()
    ]
    + [
        ("S.AM+work@GMAIL.COM", "google", "gmail"),
        ("not-an-address", "other", None),
        ("gmail.com", "other", None),
    ],
)
def test_detect(address, kind, key):
    found = detect(address)
    assert found.kind == kind
    assert found.provider is (PROVIDERS[key] if key else None)
    assert bool(found.name) == (kind != "other")


@pytest.mark.parametrize(
    "address",
    [
        "sam@live.example.org",
        "sam@outlook.company.test",
        "sam@yahoo.example.org",
        "sam@me.com.test",
    ],
)
def test_somebody_elses_domain_is_never_taken_for_a_big_provider(address):
    assert detect(address).kind == "other"
