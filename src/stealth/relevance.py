"""Hints for grouping forms in the app. No case is closed or skipped."""

from stealth.cases.state import Case, Status
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker
from stealth.scan import results


def unlikely(profile: Profile, case: Case, broker: Broker) -> bool:
    if (
        case.status is not Status.AWAITING_FORM
        or broker.category != "people-search"
        or broker.region != "US"
        or case.custom_url
        or profile.person().country.upper() == "US"
    ):
        return False
    last = results.status_of(profile, broker.id).last
    return last is None or last.outcome != results.LISTED


def reason(profile: Profile, case: Case, broker: Broker) -> str:
    if not unlikely(profile, case, broker):
        return ""
    return (
        "Nothing suggests this US-only people-search site lists you, "
        "but you can run a scan to check or fill in the form anyway."
    )
