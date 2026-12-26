"""Autopilot finding a company's address by itself: after a bounce, or when a reply names another.

Two cases, both only on Autopilot (and from its start date, if one is set):

- **A letter bounced** because the privacy address no longer works. Stealth reads the company's
  own website, as it does for a company the person adds, and writes again to an address that
  passes all four checks in `custom.autosend` (found on their own privacy or contact page, on
  their own or a known parent's domain, a privacy contact, not on a scam list). The old address
  and any that bounced before are never used. One try per address that bounced: if nothing
  passes, or the new one bounces too, the person decides.
- **A reply says another company controls the data** ("we're a processor: contact the
  controller") and names that company's email address. Stealth looks up that company's website
  and writes to it as a company the person added: only if all four checks pass, and with the
  name and email only. The first case is then recorded as held nothing (they only process data
  for someone else). If the reply names no company, or names more than one, the person decides.

Every attempt is in the audit trail, with the reason, whether or not a letter went.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlsplit

from stealth import autopilot
from stealth.cases import engine
from stealth.cases.fence import keep_to
from stealth.cases.state import Case, MovedOnError, Status, all_cases, get_case, transition
from stealth.core import clock
from stealth.core.errors import StealthError
from stealth.core.watch import Stopped, Watch
from stealth.custom import autosend
from stealth.custom import store as custom
from stealth.custom.blocklist import Blocklist
from stealth.custom.email_extract import EMAIL_RE, registrable
from stealth.custom.policy_fetch import (
    LOOK_UP_WITHIN,
    Fetch,
    Lookup,
    Page,
    look_up,
    may_read,
    read_robots,
)
from stealth.db import events
from stealth.db.connection import one_step
from stealth.inbox import classifier, responses
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker

SEARCH_EVENT = "address_search"
REDIRECT_EVENT = "controller_named"


@dataclass(frozen=True)
class Lookups:
    """How Autopilot reads a company's website and checks it against the scam lists."""

    fetch: Fetch
    blocklist: Blocklist


@dataclass
class Report:
    readdressed: list[str] = field(default_factory=list)  # bounced, written to at a new address
    redirected: list[str] = field(default_factory=list)  # a reply named them: written to
    passed_on: list[str] = field(default_factory=list)  # ...and whose reply it was that did
    held: list[str] = field(default_factory=list)  # left for the person, with the reason logged


def _tried(profile: Profile, case: Case, event_type: str, key: str, value: str) -> bool:
    return any(
        e["type"] == event_type and e["payload"].get(key) == value
        for e in events.for_case(profile.conn, case.id)
    )


def looked_for(profile: Profile, case: Case, log: list[dict[str, Any]] | None = None) -> str | None:
    """What came of Autopilot's look for another address than the one that bounced, in words
    ("" if it found one), or None if it hasn't looked. `log`: the case's events, if already read."""
    for event in reversed(events.for_case(profile.conn, case.id) if log is None else log):
        payload = event["payload"]
        if event["type"] == SEARCH_EVENT and payload.get("contact") == (case.contact or "").lower():
            return str(payload.get("reason") or "")
    return None


def bounced_before(profile: Profile, case: Case) -> set[str]:
    """Every address of this company's that has bounced: the flag keeps only the latest, so the
    earlier ones come from Autopilot's own searches."""
    rows = profile.conn.execute(
        "SELECT contact FROM broker_contact_flag WHERE broker_id = ?", (case.broker_id,)
    ).fetchall()
    bounced = {str(r["contact"]).lower() for r in rows if r["contact"]}
    for event in events.for_case(profile.conn, case.id):
        if event["type"] == SEARCH_EVENT and event["payload"].get("contact"):
            bounced.add(str(event["payload"]["contact"]).lower())
    return bounced


def _company_from(found: Lookup, case: Case, skip: set[str]) -> custom.CustomCompany:
    """The lookup as `autosend.judge` reads it, without any address that has bounced."""
    candidates: list[dict[str, object]] = [
        {**asdict(c), "reasons": c.reasons}
        for c in found.candidates
        if c.address.lower() not in skip
    ]
    return custom.CustomCompany(
        id=case.broker_id,
        name=case.broker_name,
        domain=case.broker_domain,
        email=None,
        policy_url=found.policy_url,
        candidates=candidates,
        category=case.category,
        listing_url=None,
        added_at=clock.now().isoformat(),
    )


def source_of(profile: Profile, case: Case) -> tuple[str, str] | None:
    """Where Autopilot found the current contact, including older readdress records."""
    for event in reversed(events.for_case(profile.conn, case.id)):
        payload = event["payload"]
        if event["type"] != autopilot.EVENT or payload.get("what") not in (
            "readdress",
            "email_first",
        ):
            continue
        source = payload.get("source") or payload.get("page")
        if case.contact and case.contact == payload.get("address") and isinstance(source, str):
            return case.contact, source
        break
    return None


def privacy_contact(
    case: Case, brokers: dict[str, Broker], lookups: Lookups, skip: set[str]
) -> tuple[autosend.Verdict, str | None]:
    """Judge only addresses printed literally on a page read during this attempt."""
    reads: dict[tuple[str, str], str] = {}

    robots = read_robots("")

    def fetch(url: str) -> Page:
        nonlocal robots
        page = lookups.fetch(url)
        if not 200 <= page.status < 300:
            return Page(page.url, 404, "")
        if url.endswith("/robots.txt"):
            robots = read_robots(page.text)
        elif not may_read(robots, page.url):
            # look_up checks the requested URL. A redirect can land on a blocked page.
            return Page(page.url, 403, "")
        else:
            at = clock.now().isoformat()
            for match in EMAIL_RE.finditer(page.text):
                reads[page.url, match.group().lower()] = at
        return page

    found = look_up(case.broker_domain, fetch=fetch)
    # The interactive extractor also decodes e.g. "privacy [at] example [dot] test".
    found.candidates = [c for c in found.candidates if (c.page, c.address) in reads]
    if not found.candidates and found.blocked:
        raise StealthError("The site's robots.txt blocked the search for a privacy address.")
    verdict = autosend.judge(
        _company_from(found, case, skip),
        parents=autosend.parent_groups(brokers.values()),
        blocklist=lookups.blocklist,
    )
    return verdict, reads.get((verdict.page or "", verdict.address or ""))


# A letter bounced ---------------------------------------------------------------------------


def bounced_due(profile: Profile) -> list[Case]:
    """Bounced letters Autopilot hasn't yet looked for a new address for."""
    due = []
    for case in all_cases(profile.conn):
        if case.status is not Status.BOUNCED or not case.broker_domain or not case.contact:
            continue
        if _tried(profile, case, SEARCH_EVENT, "contact", case.contact.lower()):
            continue  # one try per address that bounced
        due.append(case)
    return due


def readdress(
    profile: Profile, case: Case, brokers: dict[str, Broker], lookups: Lookups
) -> autosend.Verdict | None:
    """Look for a working privacy address on the company's own site, and queue the letter to it
    if every check passes. Returns the verdict, or None if the site couldn't be read."""
    old = (case.contact or "").lower()
    skip = bounced_before(profile, case) | {old}
    try:
        verdict, fetched_at = privacy_contact(case, brokers, lookups, skip)
    except Stopped:
        raise
    except StealthError as exc:
        _log(profile, case, SEARCH_EVENT, contact=old, sent=False, reason=exc.message)
        return None
    if not verdict.send or verdict.address is None:
        reason = verdict.reason or "No working privacy address was found on their website."
        _log(profile, case, SEARCH_EVENT, contact=old, sent=False, reason=reason)
        return verdict
    try:
        with one_step(profile.conn):
            _log(
                profile,
                case,
                SEARCH_EVENT,
                contact=old,
                sent=True,
                address=verdict.address,
                source=verdict.page,
                fetched_at=fetched_at,
                reason=f"found {verdict.address} on {verdict.page}",
            )
            queued = transition(
                profile.conn,
                case,
                Status.QUEUED,
                actor=autopilot.ACTOR,
                reason=f"{old} bounced; writing again to {verdict.address}",
                contact=verdict.address,
            )
            autopilot.record(
                profile,
                queued,
                "readdress",
                f"{old} bounced; {verdict.address} was found on {verdict.page} "
                "and passed every check",
                address=verdict.address,
                page=verdict.page,
                source=verdict.page,
                fetched_at=fetched_at,
            )
    except MovedOnError:
        return None  # dealt with another way while their website was being read: that stands
    return verdict


# A reply names the controller ---------------------------------------------------------------


def _own_domains(profile: Profile, case: Case, brokers: dict[str, Broker]) -> set[str]:
    domains = {registrable(case.broker_domain)} if case.broker_domain else set()
    if case.contact:
        domains.add(registrable(case.contact.rsplit("@", 1)[-1]))
    broker = brokers.get(case.broker_id)
    if broker:
        domains |= {registrable(d) for d in broker.all_domains if d}
    parents = autosend.parent_groups(brokers.values())
    for domain in list(domains):
        domains |= set(parents.get(domain, frozenset()))
    account = profile.mail_account()
    person = profile.person()
    for address in [*(person.emails or []), account.address if account else ""]:
        if "@" in address:
            domains.add(registrable(address.rsplit("@", 1)[-1]))
    return domains


def named_controller(profile: Profile, case: Case, brokers: dict[str, Broker]) -> str | None:
    """The one other company's website a "we're a processor" reply names, if it names one."""
    if case.status is not Status.REPLIED:
        return None
    reading = responses.latest_reading(profile, case)
    if reading is None or not reading.origin.counts or reading.kind != classifier.PROCESSOR:
        return None
    if not reading.confident:
        return None  # a mixed or doubtful reply is the person's to read, like any other
    own = _own_domains(profile, case, brokers)

    def others(found: Iterable[str]) -> set[str]:
        return {registrable(name) for name in found if name} - own

    # Exactly one other company in the whole reply, whether by email address or by website, and
    # its address given where the reply says who the controller is. An address in the small
    # print (a help-desk service, a complaints line) belongs to somebody else; and with two
    # other companies to choose from, choosing is the person's job.
    named = others(a.rsplit("@", 1)[-1] for a in reading.controllers)
    everyone = others([a.rsplit("@", 1)[-1] for a in reading.addresses] + _hosts(reading.urls))
    return named.pop() if len(named) == 1 and everyone == named else None


def _hosts(urls: Iterable[str]) -> list[str]:
    hosts = []
    for url in urls:
        try:
            hosts.append(urlsplit(url).hostname or url)
        except ValueError:
            hosts.append(url)  # unreadable: some other company's, so nothing is sent
    return hosts


def controllers_due(profile: Profile, brokers: dict[str, Broker]) -> list[tuple[Case, str]]:
    due = []
    for case in all_cases(profile.conn):
        try:
            domain = named_controller(profile, case, brokers)
        except Exception as exc:  # the reply stays with the person
            keep_to(exc, "a reply naming another company couldn't be read")
            continue
        if domain and not _tried(profile, case, REDIRECT_EVENT, "domain", domain):
            due.append((case, domain))
    return due


def _known(brokers: Iterable[Broker], domain: str) -> Broker | None:
    for broker in brokers:
        if domain in {registrable(d) for d in broker.all_domains if d}:
            return broker
    return None


def redirect(
    profile: Profile, case: Case, domain: str, brokers: dict[str, Broker], lookups: Lookups
) -> Case | None:
    """Write to the company a processor named, if it's safe. Returns its new case, if any."""
    known = _known(custom.with_custom(profile, brokers).values(), domain)
    if known is not None:
        # Already on Stealth's list, or already added: it gets its letter the usual way.
        _log(
            profile,
            case,
            REDIRECT_EVENT,
            domain=domain,
            sent=False,
            reason=f"{known.name} is already on Stealth's list",
        )
        _settle(profile, case, f"they only process data for {known.name}, on Stealth's list")
        return None
    try:
        found = look_up(domain, fetch=lookups.fetch)
        company = custom.save_lookup(profile, found, category="other")
    except Stopped:
        raise
    except StealthError as exc:
        _log(profile, case, REDIRECT_EVENT, domain=domain, sent=False, reason=exc.message)
        return None
    verdict = autosend.judge(
        company, parents=autosend.parent_groups(brokers.values()), blocklist=lookups.blocklist
    )
    with one_step(profile.conn):
        company, new_case = autosend.apply(profile, company, verdict)
        if new_case is None:
            why = verdict.reason or ""
            _log(profile, case, REDIRECT_EVENT, domain=domain, sent=False, reason=why)
            return None
        _log(
            profile,
            case,
            REDIRECT_EVENT,
            domain=domain,
            sent=True,
            reason=f"wrote to {company.name} at {verdict.address}",
        )
        _settle(profile, case, f"they only process data for {company.name}; Stealth wrote to them")
    return new_case


def _settle(profile: Profile, case: Case, reason: str) -> None:
    current = get_case(profile.conn, case.id)
    if current.status is Status.REPLIED and current.last_request_on:
        engine.apply_outcome(profile, current, "no_data", actor=autopilot.ACTOR, reason=reason)


def _log(profile: Profile, case: Case, event_type: str, **payload: object) -> None:
    events.append(profile.conn, event_type, case_id=case.id, actor=autopilot.ACTOR, **payload)


# The daily check ------------------------------------------------------------------------------


FAILED = "Stealth couldn't look for an address."
STEP_WITHIN = 5 * LOOK_UP_WITHIN  # seconds of reading websites in one check, for each kind


def run(
    profile: Profile,
    brokers: dict[str, Broker],
    lookups: Lookups,
    watch: Watch | None = None,
    leave: Callable[[Case], bool] = lambda _case: False,
) -> Report:
    """Both kinds, for today's check. Only on Autopilot, from its start date, and not for
    companies to `leave`. Whatever goes wrong with a company counts as its one try, so nothing
    on its website can hold up the check, or be met again tomorrow."""
    report = Report()
    watch = watch or Watch()
    end = time.monotonic() + STEP_WITHIN

    def allowed() -> bool:
        today = clock.local_date(engine.jurisdiction_of(profile).tz)
        return autopilot.sends_letters(profile.settings(), today)

    if not allowed():
        return report
    # The person may deal with a company between one and the next, so each is looked at again.
    for listed in bounced_due(profile):
        if leave(listed):
            continue
        if time.monotonic() > end or not watch.step() or not allowed():
            return report  # any others are looked for at the next check
        case = next((c for c in bounced_due(profile) if c.id == listed.id), None)
        if case is None:
            continue
        try:
            verdict = readdress(profile, case, brokers, lookups)
        except Exception as exc:
            keep_to(exc, "a new address couldn't be looked for")
            old = (case.contact or "").lower()
            _log(profile, case, SEARCH_EVENT, contact=old, sent=False, reason=FAILED)
            verdict = None
        if verdict is not None and verdict.send:
            report.readdressed.append(case.broker_name)
        else:
            report.held.append(case.broker_name)
    for listed, domain in controllers_due(profile, brokers):
        if leave(listed):
            continue
        if time.monotonic() > end or not watch.step() or not allowed():
            return report
        case = next(
            (c for c, d in controllers_due(profile, brokers) if (c.id, d) == (listed.id, domain)),
            None,
        )
        if case is None:
            continue
        try:
            new_case = redirect(profile, case, domain, brokers, lookups)
        except MovedOnError:
            continue
        except Exception as exc:
            keep_to(exc, "a company named in a reply couldn't be looked up")
            _log(profile, case, REDIRECT_EVENT, domain=domain, sent=False, reason=FAILED)
            new_case = None
        if new_case is not None:
            report.redirected.append(new_case.broker_name)
            report.passed_on.append(case.broker_name)
        else:
            report.held.append(case.broker_name)
    return report
