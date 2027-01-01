"""Try a published privacy contact once before asking someone to fill in a form.

Never while a form for the company is waiting for the person, on its way, or may have gone: they
would get two requests, and the question about the form would be lost."""

import time
from dataclasses import dataclass, field

from stealth import addresses, autopilot
from stealth.cases import engine
from stealth.cases.fence import keep_to
from stealth.cases.state import Case, MovedOnError, Status, all_cases, transition
from stealth.core import clock
from stealth.core.errors import StealthError
from stealth.core.watch import Stopped, Watch
from stealth.db import events
from stealth.db.connection import one_step
from stealth.forms import flow
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker

EVENT = "email_first"


@dataclass
class Report:
    switched: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)


def _due(profile: Profile, case: Case) -> bool:
    if not (
        case.status is Status.AWAITING_FORM
        and case.tier == "core"
        and case.method == "form"
        and case.category != "people-search"
    ):
        return False
    history = events.for_case(profile.conn, case.id)
    return not (any(e["type"] == EVENT for e in history) or flow.pending(profile, case, history))


def due(profile: Profile) -> list[Case]:
    """Cases a live check would look up. A preview never reads a website.

    Only companies in the main list: a letter to an optional (extended) one is the person's
    to send, as with a draft (`autopilot.handles_draft`)."""
    today = clock.local_date(engine.jurisdiction_of(profile).tz)
    if not autopilot.sends_letters(profile.settings(), today):
        return []
    return [case for case in all_cases(profile.conn) if _due(profile, case)]


def _try_email(
    profile: Profile, case: Case, brokers: dict[str, Broker], lookups: addresses.Lookups
) -> bool | None:
    """Whether a letter is on its way to them instead. None if they no longer need one."""
    try:
        verdict, fetched_at = addresses.privacy_contact(
            case, brokers, lookups, addresses.bounced_before(profile, case)
        )
    except Stopped:
        raise
    except StealthError as exc:
        reason = exc.message
    else:
        if verdict.send and verdict.address:
            evidence = {
                "address": verdict.address,
                "source": verdict.page,
                "fetched_at": fetched_at,
            }
            try:
                with one_step(profile.conn):
                    if flow.pending(profile, case):
                        return None  # a form was filled in while their website was being read
                    events.append(
                        profile.conn, EVENT, case_id=case.id, actor=autopilot.ACTOR, **evidence
                    )
                    queued = transition(
                        profile.conn,
                        case,
                        Status.QUEUED,
                        actor=autopilot.ACTOR,
                        reason="Found a privacy address for the request",
                        method="email",
                        contact=verdict.address,
                    )
                    autopilot.record(
                        profile,
                        queued,
                        EVENT,
                        f"Found {verdict.address} on {verdict.page}",
                        page=verdict.page,
                        **evidence,
                    )
            except MovedOnError:
                return None  # dealt with another way while their website was being read
            return True
        reason = verdict.reason or "No privacy address passed every check."
    events.append(profile.conn, EVENT, case_id=case.id, actor=autopilot.ACTOR, reason=reason)
    return False


def run(
    profile: Profile,
    brokers: dict[str, Broker],
    lookups: addresses.Lookups,
    watch: Watch | None = None,
) -> Report:
    report = Report()
    watch = watch or Watch()
    end = time.monotonic() + addresses.STEP_WITHIN
    for listed in due(profile):
        if time.monotonic() > end or not watch.step():
            break  # any others are looked for at the next check
        case = next((c for c in due(profile) if c.id == listed.id), None)
        if case is None:
            continue  # the person has dealt with it since the list was made
        try:
            switched = _try_email(profile, case, brokers, lookups)
        except Exception as exc:  # it still counts as the one try: see `addresses.run`
            keep_to(exc, "an address for a web form couldn't be looked for")
            events.append(
                profile.conn,
                EVENT,
                case_id=case.id,
                actor=autopilot.ACTOR,
                reason=addresses.FAILED,
            )
            switched = False
        if switched:
            report.switched.append(case.broker_name)
        elif switched is not None:
            report.held.append(case.broker_name)
    return report
