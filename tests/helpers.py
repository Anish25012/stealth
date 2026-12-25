from dataclasses import replace

from stealth.registry.loader import Broker

GMAIL = frozenset({"mx.google.com"})  # what Gmail signs its own checks with


def email_broker(id_="acme", *, category="data-aggregator", tier="core", laws=("uk-gdpr",)):
    return Broker(
        id=id_,
        name=f"{id_} Ltd",
        domain=f"{id_}.example",
        region="UK",
        category=category,
        method="email",
        email=f"privacy@{id_}.example",
        form_url=None,
        notes="",
        source="test",
        last_verified="2026-11-01",
        laws=laws,
        tier=tier,
        confidence=1.0 if tier == "core" else 0.5,
    )


def form_broker(id_="formco"):
    return Broker(
        id=id_,
        name=f"{id_} Ltd",
        domain=f"{id_}.example",
        region="UK",
        category="people-search",
        method="form",
        email=None,
        form_url=f"https://{id_}.example/remove",
        notes="note",
        source="test",
        last_verified="2026-11-01",
        laws=("uk-gdpr",),
        tier="core",
        confidence=1.0,
    )


def registry(*brokers):
    return {b.id: b for b in brokers}


def gmail_checks(domain, result="pass", *, quoted=True):
    """The header Gmail puts on top of a message, as it lays one out: folded over several lines,
    with its comments. `quoted`: as it is when the signature's tag has a "/" or "+" in it and
    the bounce address an "=", which Gmail puts in quotes."""
    if quoted:
        return (
            f"Authentication-Results: mx.google.com;\r\n"
            f'       dkim={result} header.i=@{domain} header.s=s1 header.b="b/VhAh3a";\r\n'
            f"       spf={result} (google.com: domain of bounce=1@{domain} designates 192.0.2.7 "
            f'as permitted sender) smtp.mailfrom="bounce=1@{domain}";\r\n'
            f"       dmarc={result} (p=REJECT sp=REJECT dis=NONE) header.from={domain}\r\n"
        )
    return (
        f"Authentication-Results: mx.google.com;\r\n"
        f"       dkim={result} header.i=@{domain} header.s=s1 header.b=bVhAh3a1;\r\n"
        f"       spf={result} (google.com: domain of bounce@{domain} designates 192.0.2.7 as "
        f"permitted sender) smtp.mailfrom=bounce@{domain};\r\n"
        f"       dmarc={result} (p=REJECT sp=REJECT dis=NONE) header.from={domain}\r\n"
    )


def checked_by_gmail(raw, domain, result="pass"):
    """`raw` as Gmail would hand it over, with its own checks on top."""
    return gmail_checks(domain, result).encode() + raw


def read_with_gmail(profile):
    """The sending mailbox becomes a Gmail one, so what Gmail says about a sender counts."""
    account = replace(profile.mail_account(), provider="gmail-password")
    profile.save_mail_account(account, password="pw")
