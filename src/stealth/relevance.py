"""Hints for grouping forms in the app. No case is closed or skipped."""

from collections.abc import Mapping

from stealth.cases.state import Case, Status
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker
from stealth.scan import results

# What the person has said about each company's captures (`results.decided_by_company`). A caller
# asking about many companies passes it, so that it's read once.
Decided = Mapping[str, list[results.ScanResult]]


def unlikely(profile: Profile, case: Case, broker: Broker, decided: Decided | None = None) -> bool:
    if (
        case.status is not Status.AWAITING_FORM
        or broker.category != "people-search"
        or broker.region != "US"
        or case.custom_url
        or profile.person().country.upper() == "US"
    ):
        return False
    decided = results.decided_by_company(profile) if decided is None else decided
    found = decided.get(broker.id)
    return not found or found[0].outcome != results.LISTED


def reason(profile: Profile, case: Case, broker: Broker, decided: Decided | None = None) -> str:
    if not unlikely(profile, case, broker, decided):
        return ""
    return (
        "Nothing suggests this US-only people-search site lists you, "
        "but you can run a scan to check or fill in the form anyway."
    )
