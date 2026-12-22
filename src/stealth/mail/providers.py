"""Local mailbox recognition and provider-specific instructions."""

from dataclasses import dataclass
from typing import Literal

from stealth.profiles.models import MICROSOFT_DOMAINS, PROVIDERS, Provider


@dataclass(frozen=True)
class Detected:
    kind: Literal["google", "password", "microsoft", "other"]
    provider: Provider | None
    name: str


def detect(address: str) -> Detected:
    _, sep, domain = address.lower().rpartition("@")
    if not sep:
        return Detected("other", None, "")
    if domain in {"gmail.com", "googlemail.com"}:
        return Detected("google", PROVIDERS["gmail"], "Gmail")
    if domain in {"icloud.com", "me.com", "mac.com"}:
        return Detected("password", PROVIDERS["icloud"], "iCloud Mail")
    if domain in {"ymail.com", "rocketmail.com"} or domain.startswith("yahoo."):
        return Detected("password", PROVIDERS["yahoo"], "Yahoo Mail")
    if domain in MICROSOFT_DOMAINS or domain.startswith(("outlook.", "hotmail.", "live.")):
        return Detected("microsoft", None, "Outlook or Hotmail")
    return Detected("other", None, "")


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
