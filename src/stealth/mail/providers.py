"""Local mailbox recognition and provider-specific instructions."""

from dataclasses import dataclass
from typing import Literal

from stealth.profiles.models import (
    GOOGLE_PROVIDER,
    MICROSOFT_DOMAINS,
    PROVIDERS,
    MailAccount,
    Provider,
)


@dataclass(frozen=True)
class Detected:
    kind: Literal["google", "password", "microsoft", "other"]
    provider: Provider | None
    name: str


# Whole domains only: "live.example.org" or "yahoo.example.org" is somebody's own domain.
YAHOO_DOMAINS = frozenset(
    {"ymail.com", "rocketmail.com"}
    | {f"yahoo.{tld}" for tld in ("com", "co.uk", "ie", "fr", "de", "es", "it", "ca", "com.au")}
)
MORE_MICROSOFT_DOMAINS = frozenset(
    {f"outlook.{tld}" for tld in ("co.uk", "ie", "fr", "de", "es", "it", "com.au")}
    | {f"hotmail.{tld}" for tld in ("fr", "de", "es", "it", "ca", "com.au")}
    | {f"live.{tld}" for tld in ("ie", "fr", "de", "it", "ca", "com.au")}
    | {"windowslive.com", "passport.com"}
)


def detect(address: str) -> Detected:
    _, sep, domain = address.lower().rpartition("@")
    if not sep:
        return Detected("other", None, "")
    if domain in {"gmail.com", "googlemail.com"}:
        return Detected("google", PROVIDERS["gmail"], "Gmail")
    if domain in {"icloud.com", "me.com", "mac.com"}:
        return Detected("password", PROVIDERS["icloud"], "iCloud Mail")
    if domain in YAHOO_DOMAINS:
        return Detected("password", PROVIDERS["yahoo"], "Yahoo Mail")
    if domain in MICROSOFT_DOMAINS or domain in MORE_MICROSOFT_DOMAINS:
        return Detected("microsoft", None, "Outlook or Hotmail")
    return Detected("other", None, "")


def authserv_ids(account: MailAccount | None) -> frozenset[str]:
    """The name this mailbox's provider signs its sender checks with (the first word of the
    Authentication-Results header it adds). A header under any other name could be the sender's.

    Gmail stamps `mx.google.com` on top of every message, over the API and IMAP alike. iCloud and
    Yahoo aren't here: iCloud splits its checks over several headers and names, and Yahoo's name
    changes from server to server, so neither can be told from a forged one with certainty.
    """
    if account is None:
        return frozenset()
    gmail = {GOOGLE_PROVIDER, f"{PROVIDERS['gmail'].key}-password"}
    # Set up from the command line, a Gmail account is an ordinary one with Gmail's server.
    if account.provider in gmail or account.imap_host == PROVIDERS["gmail"].imap_host:
        return frozenset({"mx.google.com"})
    return frozenset()


def steps(provider_key: str) -> list[str]:
    return {
        "gmail": [
            "Turn on 2-Step Verification in your Google Account.",
            "Open myaccount.google.com/apppasswords.",
        ],
        "icloud": [
            "Sign in at account.apple.com.",
            "Choose Sign-In and Security, then App-Specific Passwords.",
        ],
        "yahoo": [
            "Open Account security in Yahoo Mail.",
            "Turn on two-step verification.",
            "Choose Generate app password.",
        ],
    }[provider_key] + ['Make an app password called "Stealth", copy it and paste it above.']
