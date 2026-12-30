"""Review a single live company form in the active workspace."""

import logging
from urllib.parse import quote

from fastapi import FastAPI, Request
from starlette.responses import Response

from stealth.core.errors import StealthError
from stealth.forms import flow
from stealth.profiles.store import Profile
from stealth_app.dashboard import (
    Posted,
    State,
    _case,
    after,
    changing,
    first,
    opened,
    read_form,
    redirect,
    render,
    saving,
    start_job,
)
from stealth_app.workspace import Job, Review, Workspace, forget

log = logging.getLogger("stealth.app.forms")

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
    "county": "Your county",
    "postcode": "Your postcode",
    "country": "Your country",
    "message": "Your message",
    "request": "Type of request",
    "declaration": "Declaration",
    "whose": "Who the request is for",
    "state": "US state",
    "law": "Which law applies",
    "hidden": "Already set on their form",
}


def current(ws: Workspace, profile: Profile, broker_id: str) -> Review | None:
    review = ws.review
    if review and review.profile_id == profile.id and review.item.case.broker_id == broker_id:
        return review
    return None


def install(app: FastAPI, state: State) -> None:
    @app.post("/settings/forms")
    def settings(form: Posted) -> Response:  # closing an open form's window can take a while
        mode = first(form, "forms")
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
                forget(state.workspace, profile)
        during = state.workspace.lock.status(alone=True).busy
        return redirect(f"/settings?saved=forms{'&then=now' if during else ''}#forms-h")

    @app.post("/cases/{broker_id}/forms")
    def toggle(broker_id: str, _form: Posted) -> Response:
        with saving(state) as profile:
            case = _case(profile, broker_id)
            s = profile.settings()
            if flow.mode(s) == "off" or case.method != "form":
                raise StealthError("Form filling isn't available for this company.")
            profile.save_settings(forms_off=sorted(set(s.forms_off) ^ {broker_id}))
            if current(state.workspace, profile, broker_id):
                forget(state.workspace, profile)
        return redirect(f"/cases/{quote(broker_id)}")

    @app.post("/forms/{broker_id}/fill")
    async def fill(request: Request, broker_id: str) -> Response:
        await read_form(request)
        ws = state.workspace

        def work(profile: Profile, job: Job) -> None:
            if ws is not state.workspace:
                raise StealthError("Please open the company again.")
            case = _case(profile, broker_id)
            forget(ws, profile)
            window = ws.form_window()
            try:
                item = flow.prepare(profile, case, window, ws.brokers())
                flow.wait_for_person(profile, item)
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
                return redirect("/")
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
                maybe=flow.may_have_gone(profile, case) and not live,
                pressed=live is not None and live.item.window.pressed and not live.item.handed,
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

    @app.post("/forms/{broker_id}/went")
    @app.post("/forms/{broker_id}/not-gone")
    def settle(request: Request, broker_id: str, form: Posted) -> Response:
        """The person says whether a form that may have gone did."""
        with changing(state) as profile:
            case = _case(profile, broker_id)
            if current(state.workspace, profile, broker_id):
                forget(state.workspace, profile)
            if request.url.path.endswith("/went"):
                flow.it_went(profile, case)
            else:
                flow.it_did_not_go(profile, case)
        return redirect(after(form, broker_id))

    @app.post("/forms/{broker_id}/robot")
    @app.post("/forms/{broker_id}/cancel")
    @app.post("/forms/{broker_id}/sent")
    @app.post("/forms/{broker_id}/send")
    def finish(request: Request, broker_id: str, form: Posted) -> Response:
        # A company can take half a minute to answer: the rest of the app carries on meanwhile.
        action, token = request.url.path.rsplit("/", 1)[1], first(form, "review")
        with changing(state) as profile:
            ws = state.workspace
            live = current(ws, profile, broker_id)
            if not live or live.token != token:
                return redirect(f"/forms/{quote(broker_id)}")
            item, keep = live.item, False
            try:
                if action == "cancel":
                    return redirect(f"/cases/{quote(broker_id)}")
                if action in ("robot", "sent") and not item.plan.robot_check:
                    raise StealthError("This form has no robot check.")
                if action == "robot":
                    flow.hand_over(profile, item, item.window)
                    keep = True
                    return redirect(f"/forms/{quote(broker_id)}")
                if action == "sent":
                    outcome = flow.sent_by_person(profile, item, item.window)
                else:
                    outcome = flow.send(profile, item, item.window, actor="you")
                keep = outcome.again
            except StealthError as exc:
                outcome = flow.Outcome(False, exc.message)
            except Exception:
                # Never the app's own error page, which says that nothing was sent.
                log.exception("sending a web form failed")
                outcome = flow.Outcome(False, "Something went wrong inside Stealth.")
            finally:
                if not keep:
                    forget(ws, profile)
            if not outcome.sent:
                case = _case(profile, broker_id)
                return render(
                    request,
                    "form_review.html",
                    profile=profile,
                    title="Check the form",
                    case=case,
                    error=outcome.reason,
                    live=live if keep else None,
                    maybe=not keep and flow.may_have_gone(profile, case),
                    labels=LABELS,
                )
            state.form_confirmation = (profile.id, broker_id)
            return redirect(f"/cases/{quote(broker_id)}")
