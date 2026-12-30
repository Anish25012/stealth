"""Pages for finding more of the person: "Add a company" and the assisted scan."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar
from urllib.parse import quote, urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from starlette.responses import Response

from stealth import autopilot
from stealth.cases import engine
from stealth.cases.state import all_cases
from stealth.core.errors import MayHaveGoneError, ProfileError, StealthError
from stealth.core.watch import Stopped
from stealth.custom import autosend
from stealth.custom import store as custom
from stealth.custom.email_extract import registrable
from stealth.custom.policy_fetch import look_up, normalise_domain
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker
from stealth.scan import results as scans
from stealth_app import views
from stealth_app.dashboard import (
    MAY_HAVE_GONE_TO,
    State,
    changing,
    first,
    letters_watch,
    not_set_up,
    opened,
    read_form,
    redirect,
    render,
    start_job,
)
from stealth_app.workspace import Job

T = TypeVar("T")


def known_broker(state: State, domain: str) -> Broker | None:
    """A company already on Stealth's list with this website, so nobody writes to it twice."""
    own = registrable(domain)
    for broker in state.workspace.brokers().values():
        if registrable(broker.domain) == own:
            return broker
    return None


def start_lookup(state: State, domain: str, *, listing: str | None, category: str) -> Job:
    """Read a company's website for its privacy contact, as a job. Its page then offers the
    addresses found, and choosing one drafts a letter that waits for approval."""

    def work(profile: Profile, job: Job) -> None:
        job.lines.append(f"Reading {domain}'s website for its privacy policy...")
        found = look_up(domain, fetch=state.workspace.fetch)
        company = custom.save_lookup(profile, found, listing_url=listing, category=category)
        job.next_url = f"/companies/add/{quote(company.id)}"
        job.lines.append(f"Checked {views.plural(len(found.pages_checked), 'page')} on {domain}.")
        if found.blocked:
            job.lines.append(
                views.plural(len(found.blocked), "page")
                + " skipped: the site asks programs not to read them."
            )
        if found.best:
            job.lines.append(f"The likeliest privacy address is {found.best.address}.")
        else:
            job.lines.append("No email address was found. You can type one in.")
        settings = profile.settings()
        if autopilot.sends_letters(settings, views.today_for(profile)):
            _auto_send(state, profile, company, job)
        elif autopilot.is_on(settings):
            job.lines.append(
                "Autopilot hasn't reached its start date, so this letter waits for your OK."
            )

    return start_job(state, f"Looking up {domain}", work, "/companies/add")


def _auto_send(state: State, profile: Profile, company: custom.CustomCompany, job: Job) -> None:
    """Autopilot is on: write to the company now if every check passes, or say why not."""
    verdict = autosend.judge(
        company,
        parents=autosend.parent_groups(state.workspace.brokers().values()),
        blocklist=state.workspace.blocklist(),
    )
    company, case = autosend.apply(profile, company, verdict)
    if case is None:
        job.lines.append(f"Not sent automatically: {verdict.reason}")
        job.lines.append("It's waiting for you under Needs you, to check and choose an address.")
        return
    job.next_url = f"/cases/{quote(company.id)}"
    job.lines.append(
        f"All four checks passed, so Stealth is sending the letter to {verdict.address} by "
        "itself, with your name and email only."
    )
    watch = letters_watch(state, profile, job)
    try:
        transport, _mailbox = state.workspace.mail(profile)
        report = engine.send_requests(
            profile,
            state.workspace.brokers(),
            transport,
            sleep=state.workspace.sleep,
            only=company.id,
            hold_for_approval=True,
            watch=watch,
        )
    except Stopped:
        raise
    except MayHaveGoneError:
        job.lines.append(MAY_HAVE_GONE_TO.format(company.name))
        return
    except StealthError as exc:
        job.lines.append(f"It couldn't go just now ({exc.message}). It'll go with the next check.")
        return
    if company.name in report.sent:
        job.lines.append("Sent. It's listed under Sent automatically.")
    elif watch.stopped:
        job.lines.append(f"{watch.stopped} The letter waits for your OK.")
    elif report.held_back:
        job.lines.append("Today's sending limit is reached, so it'll go tomorrow.")
    else:
        job.lines.append("It couldn't go just now. It'll go with the next check.")


def _search_anywhere(profile: Profile) -> str:
    person = profile.person()
    town = next((a.split(",")[-1].strip() for a in person.addresses if "," in a), "")
    query = f'"{person.display_name}" {town}'.strip()
    return "https://duckduckgo.com/?" + urlencode({"q": query})


def install(app: FastAPI, state: State) -> None:
    # Add a company ----------------------------------------------------------------------------

    @app.get("/companies/add", response_class=HTMLResponse)
    def add_company(request: Request, site: str = "", listing: str = "") -> Response:
        with opened(state) as profile:
            if profile is None:
                return redirect("/")
            return render(
                request,
                "add_company.html",
                profile=profile,
                title="Add a company",
                site=site,
                listing=listing,
                categories=custom.CATEGORIES,
                companies=custom.all_companies(profile),
                sends=autopilot.sends_letters(profile.settings(), views.today_for(profile)),
            )

    @app.post("/companies/add")
    async def add_company_lookup(request: Request) -> Response:
        form = await read_form(request)
        domain = normalise_domain(first(form, "site"))
        listing = first(form, "listing").strip() or None
        category = first(form, "category", "other")
        known = known_broker(state, domain)
        if known:
            raise ProfileError(
                f"{known.name} is already on Stealth's list.",
                hint="Find it under Companies. Stealth writes to it already.",
            )
        job = start_lookup(state, domain, listing=listing, category=category)
        return redirect(f"/jobs/{job.id}")

    @app.get("/companies/add/{company_id}", response_class=HTMLResponse)
    def choose_address(request: Request, company_id: str) -> Response:
        with opened(state) as profile:
            if profile is None:
                return redirect("/")
            company = custom.get(profile, company_id)
            return render(
                request,
                "choose_address.html",
                profile=profile,
                title=f"Add {company.name}",
                company=company,
                categories=custom.CATEGORIES,
            )

    @app.post("/companies/add/{company_id}")
    async def save_address(request: Request, company_id: str) -> Response:
        form = await read_form(request)
        picked = first(form, "email")
        if picked == "other":
            picked = first(form, "other_email")
        if not picked.strip():
            raise ProfileError("Choose an address, or type one in.")
        with changing(state) as profile:
            custom.choose(
                profile,
                company_id,
                email=picked,
                name=first(form, "name") or None,
                category=first(form, "category") or None,
                listing_url=first(form, "listing") or None,
            )
            engine.open_cases(profile, state.workspace.brokers(), hold=True)
        return redirect(f"/cases/{quote(company_id)}")

    @app.post("/companies/add/{company_id}/forget")
    async def forget_company(request: Request, company_id: str) -> Response:
        await read_form(request)
        with changing(state) as profile:
            case = next((c for c in all_cases(profile.conn) if c.broker_id == company_id), None)
            if case is not None:
                if case.status.value != "draft":
                    raise ProfileError(
                        "Stealth has already written to them, so their record stays."
                    )
                engine.skip(profile, company_id)
            custom.forget(profile, company_id)
        return redirect("/companies/add")

    # The assisted scan -------------------------------------------------------------------------

    @app.get("/scan", response_class=HTMLResponse)
    def scan(request: Request) -> Response:
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            sites = state.workspace.scan_sites()
            all_results = scans.all_results(profile)
            return render(
                request,
                "scan.html",
                profile=profile,
                title="Exposure",
                sites=list(
                    zip(sites, scans.statuses(profile, [s.broker_id for s in sites]), strict=True)
                ),
                pending=[r for r in all_results if r.outcome == scans.PENDING],
                decided=[r for r in all_results if r.outcome != scans.PENDING][:20],
                score=views.exposure(profile),
                brokers=state.workspace.brokers(),
                opened=bool(request.query_params.get("opened")),
            )

    @app.post("/scan/open")
    async def scan_open(request: Request) -> Response:
        form = await read_form(request)
        chosen = first(form, "site")
        with opened(state) as profile:
            if profile is None:
                return redirect("/")
            sites = {s.broker_id: s for s in state.workspace.scan_sites()}
            if chosen in sites:
                url = sites[chosen].start_url
            elif chosen == "web" and not state.workspace.demo:
                url = _search_anywhere(profile)
            else:
                raise ProfileError("Choose a site from the list.")
        await _in_thread(state.workspace.search_window().open, url)
        return redirect("/scan?opened=1")

    @app.post("/scan/capture")
    async def scan_capture(request: Request) -> Response:
        await read_form(request)
        capture = await _in_thread(state.workspace.search_window().capture)
        brokers = _all_brokers(state)
        with changing(state) as profile:
            brokers = custom.with_custom(profile, brokers)
            company = scans.company_for(capture.url, brokers, state.workspace.scan_sites())
            result = scans.record(profile, capture, company)
        return redirect(f"/scan/{result.id}")

    @app.get("/scan/{result_id}", response_class=HTMLResponse)
    def scan_result(request: Request, result_id: int) -> Response:
        with opened(state) as profile:
            if profile is None:
                return redirect("/")
            result = scans.get(profile, result_id)
            brokers = custom.with_custom(profile, _all_brokers(state))
            broker = brokers.get(result.broker_id or "")
            case = next(
                (c for c in all_cases(profile.conn) if c.broker_id == result.broker_id), None
            )
            host = (urlsplit(result.url).hostname or "").removeprefix("www.")
            return render(
                request,
                "scan_result.html",
                profile=profile,
                title="Capture",
                result=result,
                broker=broker,
                case=case,
                add_url="/companies/add?" + urlencode({"site": host, "listing": result.url}),
            )

    @app.get("/scan/{result_id}/image")
    def scan_image(result_id: int) -> Response:
        with opened(state) as profile:
            if profile is None:
                raise ProfileError("There's no profile yet.")
            result = scans.get(profile, result_id)
            path = views.evidence_file(profile, scans.image_path(profile, result))
            return Response(Path(path).read_bytes(), media_type="image/png")

    @app.post("/scan/{result_id}")
    async def scan_decide(request: Request, result_id: int) -> Response:
        form = await read_form(request)
        with changing(state) as profile:
            brokers = custom.with_custom(profile, _all_brokers(state))
            scans.decide(profile, result_id, first(form, "outcome"), brokers)
        return redirect(f"/scan/{result_id}")


def _all_brokers(state: State) -> dict[str, Broker]:
    return dict(state.workspace.brokers())


async def _in_thread(function: Callable[..., T], *args: object) -> T:
    """The search window can take a while to start; keep the server answering meanwhile."""
    try:
        return await asyncio.to_thread(function, *args)
    except StealthError:
        raise
    except Exception as exc:  # the browser was closed mid-way, or failed to start
        raise StealthError(
            "The search window stopped responding.",
            hint="Close it if it's still open, then open it again from the Exposure page.",
        ) from exc
