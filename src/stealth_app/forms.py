"""Review a single live company form in the active workspace."""

from urllib.parse import quote

from fastapi import FastAPI, Request
from starlette.responses import Response

from stealth.core.errors import StealthError
from stealth.db import events
from stealth.forms import flow
from stealth.profiles.store import Profile
from stealth_app.dashboard import (
    State,
    _case,
    changing,
    first,
    not_set_up,
    opened,
    read_form,
    redirect,
    render,
    saving,
    start_job,
)
from stealth_app.workspace import Job, Review, Workspace

LABELS = {
    "name": "Your name",
    "first": "Your first name",
    "last": "Your surname",
    "email": "Your email address",
    "phone": "Your phone number",
    "address": "Your address",
    "line1": "Your first address line",
    "line2": "Your second address line",
    "town": "Your town or city",
    "postcode": "Your postcode",
    "country": "Your country",
    "message": "Your message",
    "request": "Type of request",
    "declaration": "Declaration",
}


def current(ws: Workspace, profile: Profile, broker_id: str) -> Review | None:
    review = ws.review
    if review and review.profile_id == profile.id and review.item.case.broker_id == broker_id:
        return review
    return None


def forget(ws: Workspace) -> None:
    previous, ws.review = ws.review, None
    if previous:
        previous.item.window.close()


def install(app: FastAPI, state: State) -> None:
    @app.post("/settings/forms")
    async def settings(request: Request) -> Response:
        mode = first(await read_form(request), "forms")
        with saving(state) as profile:
            s = profile.settings()
            if mode not in ("off", "show", "auto"):
                raise StealthError("Choose how to handle web forms.")
            if mode != "off" and not flow.AVAILABLE:
                raise StealthError(flow.HELD_BACK)
            if mode == "auto" and s.forms != "auto" and not flow.can_offer_auto(s):
                raise StealthError("Approve 3 forms before switching on automatic sending.")
            if mode != s.forms:
                profile.save_settings(forms=mode)
                forget(state.workspace)
        during = state.workspace.lock.status(alone=True).busy
        return redirect(f"/settings?saved=forms{'&then=now' if during else ''}#forms-h")

    @app.post("/cases/{broker_id}/forms")
    async def toggle(request: Request, broker_id: str) -> Response:
        await read_form(request)
        with saving(state) as profile:
            case = _case(profile, broker_id)
            s = profile.settings()
            if flow.mode(s) == "off" or case.method != "form":
                raise StealthError("Form filling isn't available for this company.")
            profile.save_settings(forms_off=sorted(set(s.forms_off) ^ {broker_id}))
            if current(state.workspace, profile, broker_id):
                forget(state.workspace)
        return redirect(f"/cases/{quote(broker_id)}")

    @app.post("/forms/{broker_id}/fill")
    async def fill(request: Request, broker_id: str) -> Response:
        await read_form(request)
        ws = state.workspace

        def work(profile: Profile, job: Job) -> None:
            if ws is not state.workspace:
                raise StealthError("Please open the company again.")
            case = _case(profile, broker_id)
            forget(ws)
            window = ws.form_window()
            try:
                item = flow.prepare(profile, case, window, ws.brokers())
                if item.plan.blockers or item.plan.robot_check:
                    reason = (
                        " ".join(item.plan.blockers)
                        or "Complete the robot check and send the form yourself."
                    )
                    events.append(profile.conn, "form_blocked", case_id=case.id, reason=reason)
                ws.review = Review(profile.id, item)
            except Exception:
                window.close()
                raise

        job = start_job(state, "Filling in the form", work, f"/forms/{quote(broker_id)}")
        return redirect(f"/jobs/{job.id}")

    @app.get("/forms/{broker_id}")
    def review(request: Request, broker_id: str) -> Response:
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            case = _case(profile, broker_id)
            live = current(state.workspace, profile, broker_id)
            if live:
                try:
                    live.item.window.result()
                except StealthError:
                    live = None
            return render(
                request,
                "form_review.html",
                profile=profile,
                title="Check the form",
                case=case,
                live=live,
                labels=LABELS,
            )

    @app.get("/forms/{broker_id}/picture")
    def picture(broker_id: str, token: str = "") -> Response:
        with opened(state) as profile:
            live = current(state.workspace, profile, broker_id) if profile else None
            if not live or not live.item.picture or (token and live.token != token):
                return Response(status_code=404)
            return Response(
                live.item.picture, media_type="image/png", headers={"Cache-Control": "no-store"}
            )

    @app.post("/forms/{broker_id}/cancel")
    @app.post("/forms/{broker_id}/sent")
    @app.post("/forms/{broker_id}/send")
    async def finish(request: Request, broker_id: str) -> Response:
        form = await read_form(request)
        action = request.url.path.rsplit("/", 1)[1]
        with changing(state) as profile:
            ws = state.workspace
            live = current(ws, profile, broker_id)
            if not live or live.token != first(form, "review"):
                return redirect(f"/forms/{quote(broker_id)}")
            item = live.item
            try:
                if action == "cancel":
                    return redirect(f"/cases/{quote(broker_id)}")
                if action == "sent" and not item.plan.robot_check:
                    raise StealthError("This form has no robot check.")
                if action == "sent":
                    outcome = flow.sent_by_person(profile, item, item.window)
                else:
                    outcome = flow.send(profile, item, item.window, actor="you")
            except StealthError as exc:
                outcome = flow.Outcome(False, exc.message)
            finally:
                forget(ws)
            if not outcome.sent:
                return render(
                    request,
                    "form_review.html",
                    profile=profile,
                    title="Check the form",
                    case=item.case,
                    error=outcome.reason,
                )
            state.form_confirmation = (profile.id, broker_id)
            return redirect(f"/cases/{quote(broker_id)}")
