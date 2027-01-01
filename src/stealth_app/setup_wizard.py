"""First-run setup and the People page.

The wizard follows the brief's order: who this is for, their details, connecting email, the
recovery code, choosing companies, then letters written and waiting for approval. Nothing is saved
until the email connection has been proved, and the recovery code is held only until the person
says they've kept it.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from starlette.responses import Response

from stealth import autopilot, backup, emails
from stealth.cases import engine
from stealth.core import clock
from stealth.core.errors import DatabaseKeyError, ProfileError, StealthError
from stealth.core.jurisdictions import choices
from stealth.db import events
from stealth.db.connection import one_step
from stealth.mail import gmail_api, google_oauth, providers
from stealth.mail.google_drive import Drive
from stealth.mail.smtp_imap import check_connection
from stealth.profiles.models import (
    PROVIDERS,
    MailAccount,
    Person,
    Settings,
    google_account,
    provider_account,
)
from stealth.profiles.store import HALF_DELETED, DatabaseAwayError, Profile
from stealth.registry.loader import counts, select_brokers
from stealth.setup import Consent, new_profile
from stealth_app import autostart
from stealth_app.dashboard import (
    Posted,
    State,
    can_write,
    changing,
    first,
    numbers_now,
    opened,
    read_form,
    redirect,
    render,
    the_profile,
)
from stealth_app.turn import BusyError, Hold
from stealth_app.workspace import hint_for

log = logging.getLogger("stealth.app")

STEPS = ["Who it's for", "Your details", "Sending mailbox", "Recovery code", "Companies", "Review"]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CONSENT_METHODS = [
    "They told me in person",
    "They agreed in writing (a letter, email or message)",
    "They agreed on the phone",
]


@dataclass
class Draft:
    """What the wizard has collected so far. Lives in memory only, for one launch."""

    for_self: bool = True
    helper_name: str = ""
    consent_method: str = ""
    person: Person | None = None
    profile_id: str | None = None
    recovery_code: str | None = None
    values: dict[str, str] = field(default_factory=dict)  # last form, to refill after an error
    google_address: str = ""
    google_whose: str = ""
    google: google_oauth.SignIn | None = None  # a Google sign-in waiting for the browser
    # Restoring from a backup: the Google account signed in to, and its refresh token, held
    # only until the backup is opened.
    restore_address: str = ""
    restore_token: str = ""


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _flat(form: dict[str, list[str]]) -> dict[str, str]:
    return {k: v[0] for k, v in form.items() if k != "csrf"}


def install(app: FastAPI, state: State) -> None:
    drafts: dict[str, Draft] = {}
    app.state.setup_drafts = drafts  # for tests that play the browser's part

    def draft() -> Draft:
        if state.workspace.demo:
            raise StealthError(
                "You're in the demo, which has its own made-up person.",
                hint="Leave the demo first, then set up Stealth for real.",
            )
        return drafts.setdefault("current", Draft())

    def step(request: Request, name: str, number: int, **context: Any) -> HTMLResponse:
        return render(
            request,
            name,
            title=f"Set up Stealth: {STEPS[number - 1]}",
            step=number,
            steps=STEPS,
            draft=drafts.get("current"),
            **context,
        )

    def profile_made() -> Draft:
        current = draft()
        if current.profile_id is None:
            # After a restart only the profile remains. The recovery code is gone.
            with opened(state) as profile:
                if profile is not None and profile.settings().setting_up:
                    current.profile_id = profile.id
                    return current
            raise ProfileError("Start setting up from the beginning.", hint="Go to Set up Stealth.")
        return current

    # 1. Who it's for -----------------------------------------------------------------------

    @app.get("/setup", response_class=HTMLResponse)
    def who_page(request: Request) -> Response:
        current = draft()
        if current.profile_id is not None:
            drafts.pop("current")  # a finished or abandoned run: start again cleanly
            current = draft()
        return step(
            request,
            "setup_who.html",
            1,
            methods=CONSENT_METHODS,
            errors={},
            values={},
            google=google_oauth.client() is not None,
        )

    @app.post("/setup/who")
    async def who(request: Request) -> Response:
        form = _flat(await read_form(request))
        current = draft()
        errors = {}
        current.for_self = form.get("for") != "someone"
        if not current.for_self:
            if not form.get("helper_name", "").strip():
                errors["helper_name"] = "Enter your own name, so the record says who set this up."
            if form.get("consent_method") not in CONSENT_METHODS:
                errors["consent_method"] = "Choose how they agreed."
            if form.get("agreed") != "yes":
                errors["agreed"] = "Stealth can only write for someone who has agreed to it."
        if errors:
            return step(
                request,
                "setup_who.html",
                1,
                methods=CONSENT_METHODS,
                errors=errors,
                values=form,
                google=google_oauth.client() is not None,
            )
        current.helper_name = form.get("helper_name", "").strip()
        current.consent_method = form.get("consent_method", "")
        return redirect("/setup/details")

    # 2. Details ----------------------------------------------------------------------------

    @app.get("/setup/details", response_class=HTMLResponse)
    def details_page(request: Request) -> Response:
        draft()
        return step(
            request,
            "setup_details.html",
            2,
            errors={},
            values={},
            countries=choices(),
            email_rows=[""],
            added_row=False,
        )

    @app.post("/setup/details")
    async def details(request: Request) -> Response:
        posted = await read_form(request)
        form = _flat(posted)
        current = draft()
        name = form.get("name", "").strip()
        typed = [" ".join(e.split()) for e in posted.get("email", [])]
        # The old one-box form, still posted by a page left open across an update.
        typed += _lines(form.get("emails", ""))
        first_spelling: dict[str, str] = {}
        for entry in typed:
            if entry:
                first_spelling.setdefault(entry.casefold(), entry)
        emails = list(first_spelling.values())
        if form.get("more") == "email":
            return step(
                request,
                "setup_details.html",
                2,
                errors={},
                values=form,
                countries=choices(),
                email_rows=[*emails, ""],
                added_row=True,
            )
        errors = {}
        if not name:
            errors["name"] = "Enter a full name."
        if not emails:
            errors["emails"] = "Enter at least one email address."
        elif bad := [e for e in emails if not EMAIL_RE.match(e)]:
            errors["emails"] = f"This doesn't look like an email address: {bad[0]}"
        country = form.get("country", "GB").upper()
        if country not in dict(choices()):
            errors["country"] = "Choose where they live from the list."
        if errors:
            return step(
                request,
                "setup_details.html",
                2,
                errors=errors,
                values=form,
                countries=choices(),
                email_rows=emails or [""],
                added_row=False,
            )
        current.person = Person(
            display_name=name,
            country=country,
            names=[name, *_lines(form.get("other_names", ""))],
            emails=emails,
            addresses=_lines(form.get("addresses", "")),
            phones=_lines(form.get("phones", "")),
        )
        return redirect("/setup/email")

    # 3. Email ------------------------------------------------------------------------------

    def email_step(
        request: Request,
        errors: dict[str, str],
        values: dict[str, str],
        *,
        settings: bool = False,
        password_mode: bool = False,
    ) -> Response:
        address = values.get("address", "").strip()
        found = providers.detect(address) if EMAIL_RE.match(address) else None
        values.pop("password", None)
        values["address"] = address
        context: dict[str, Any] = {
            "errors": errors,
            "values": values,
            "found": found,
            "base": "/settings/mailbox" if settings else "/setup/email",
            "instructions": providers.steps(found.provider.key) if found and found.provider else [],
            "google": bool(
                found
                and found.kind == "google"
                and not password_mode
                and google_oauth.client() is not None
            ),
        }
        if settings:
            account = current_mailbox()
            return render(
                request,
                "setup_email.html",
                title="Sending mailbox",
                changing_address=bool(found and address.lower() != account.address.lower()),
                **context,
            )
        current = draft()
        if current.person is None:
            return redirect("/setup/details")
        if not address and not errors:
            values["address"] = current.person.emails[0]
        return step(request, "setup_email.html", 3, **context)

    @app.get("/setup/email", response_class=HTMLResponse)
    def email_page(request: Request) -> Response:
        return email_step(request, {}, {})

    @app.post("/setup/email/address")
    @app.post("/settings/mailbox/address")
    async def choose_address(request: Request) -> Response:
        form = _flat(await read_form(request))
        errors = {}
        if not EMAIL_RE.match(form.get("address", "").strip()):
            errors["address"] = "Enter the email address the letters will come from."
        return email_step(
            request,
            errors,
            form,
            settings=request.url.path.startswith("/settings/"),
            password_mode=form.get("mode") == "password",
        )

    @app.post("/setup/email")
    def email(request: Request, posted: Posted) -> Response:
        form = _flat(posted)
        current = draft()
        if current.person is None:
            return redirect("/setup/details")
        errors: dict[str, str] = {}
        own = current.for_self or form.get("whose") == "theirs"
        account, password = _account_from(form, own=own, errors=errors)
        if errors or account is None:
            return email_step(request, errors, form, password_mode=True)
        consent = None
        if not current.for_self:
            consent = Consent(
                given_by=current.person.display_name,
                method=current.consent_method,
                recorded_by=current.helper_name,
            )
        with state.workspace.lock.claim():
            try:
                profile_id, code = new_profile(
                    state.workspace.store,
                    current.person,
                    account,
                    password,
                    consent=consent,
                    setting_up=True,
                )
            except StealthError as exc:
                # The most common failure is the password: keep the form and say why, beside it.
                errors["password"] = _connection_message(exc, account)
                return email_step(request, errors, form, password_mode=True)
        current.profile_id, current.recovery_code = profile_id, code
        return redirect("/setup/recovery")

    # 3b. Or sign in with Google ------------------------------------------------------------

    def our_turn() -> Hold | None:
        """For Google's answer, which can be used only once. If something else is going on, the
        answer is kept, the page goes on waiting, and whatever is running gives way soon."""
        try:
            return state.workspace.lock.claim()
        except BusyError:
            return None

    @app.post("/setup/email/google")
    async def google_start(request: Request) -> Response:
        form = _flat(await read_form(request))
        current = draft()
        client = google_oauth.client()
        if current.person is None or client is None:
            return redirect("/setup/email")
        if current.google is not None:
            current.google.close()
        # The mailbox they chose, kept with this sign-in: Google must come back with the same one.
        current.google_address = form.get("address", "").strip() or current.person.emails[0]
        current.google_whose = form.get("whose", "")
        current.google = google_oauth.start(client, hint=current.google_address)
        await asyncio.to_thread(google_oauth.open_browser, current.google.url)
        return redirect("/setup/email/google")

    @app.get("/setup/email/google", response_class=HTMLResponse)
    def google_wait(request: Request) -> Response:
        current = draft()
        sign_in = current.google
        if sign_in is None or current.person is None:
            return redirect("/setup/email")
        answer = sign_in.poll()
        turn = our_turn() if answer is not None else None
        if answer is None or turn is None:
            return step(
                request,
                "setup_google.html",
                3,
                url=sign_in.url,
                cancel_url="/setup/email/google/cancel",
                cancel_label="Cancel and use an app password instead",
            )
        with turn:
            return google_answered(request, current, sign_in, answer)

    def google_answered(
        request: Request,
        current: Draft,
        sign_in: google_oauth.SignIn,
        answer: google_oauth.Callback,
    ) -> Response:
        assert current.person is not None
        current.google = None
        try:
            address, token = gmail_api.finish_sign_in(sign_in, answer)
        except StealthError as exc:
            message = exc.message + (f" {exc.hint}" if exc.hint else "")
            return email_step(request, {"google": message}, {})
        if current.google_address.lower() != address.lower():
            return email_step(request, {"google": "Sign in with the mailbox you chose."}, {})
        own = (
            current.for_self
            or current.google_whose == "theirs"
            or (
                not current.google_whose
                and address.lower() in {e.lower() for e in current.person.emails}
            )
        )
        consent = None
        if not current.for_self:
            consent = Consent(
                given_by=current.person.display_name,
                method=current.consent_method,
                recorded_by=current.helper_name,
            )
        profile_id, code = new_profile(
            state.workspace.store,
            current.person,
            google_account(address, is_own_mailbox=own),
            token,
            consent=consent,
            setting_up=True,
            check_mail=False,  # finish_sign_in has just proved Gmail works
        )
        current.profile_id, current.recovery_code = profile_id, code
        return redirect("/setup/recovery")

    @app.post("/setup/email/google/cancel")
    async def google_cancel(request: Request) -> Response:
        await read_form(request)
        current = draft()
        if current.google is not None:
            current.google.close()
            current.google = None
        return redirect("/setup/email")

    # Signing in to Google again, from Settings ----------------------------------------------
    # Needed when Google stops honouring the sign-in (a password change, access removed, six
    # months unused), and to move an app-password Gmail profile over to Google sign-in.

    def current_mailbox() -> MailAccount:
        if state.workspace.demo:
            raise StealthError("Leave the demo first to change your mailbox.")
        with opened(state) as profile:
            account = profile.mail_account() if profile else None
        if not account:
            raise ProfileError("Set up a sending mailbox first.")
        return account

    @app.get("/settings/mailbox")
    def mailbox(request: Request, action: str = "") -> Response:
        account = current_mailbox()
        if action == "change":
            return email_step(request, {}, {}, settings=True)
        if action == "reconnect":
            values = {key: str(value) for key, value in vars(account).items() if value is not None}
            return email_step(request, {}, values, settings=True)
        return render(
            request, "mailbox.html", title="Sending mailbox", account=account, action=action
        )

    @app.post("/settings/mailbox")
    def save_mailbox(request: Request, posted: Posted) -> Response:
        form = _flat(posted)
        previous = current_mailbox()
        errors: dict[str, str] = {}
        account, password = _account_from(form, own=previous.is_own_mailbox, errors=errors)
        if account and not errors:
            with changing(state) as profile:
                try:
                    check_connection(account, password)
                except StealthError as exc:
                    errors["password"] = _connection_message(exc, account)
                else:
                    return save_connection(profile, account, password)
        return email_step(request, errors, form, settings=True, password_mode=True)

    def save_connection(profile: Profile, account: MailAccount, password: str) -> Response:
        previous = profile.mail_account()
        if state.workspace.demo or not previous:
            raise ProfileError("Set up a sending mailbox first.")
        changed = previous.address.lower() != account.address.lower()
        # One step: if the password store refuses the new password, the old mailbox stays, so
        # the old password is never offered to the new mailbox's server.
        profile.conn.execute("BEGIN IMMEDIATE")
        try:
            profile.save_mail_account(account, password=password)
        except BaseException:
            profile.conn.execute("ROLLBACK")
            raise
        profile.conn.execute("COMMIT")
        # Only the person's own mailbox is one of their addresses. A helper's mailbox never is.
        if changed and account.is_own_mailbox and previous.is_own_mailbox:
            known = {e.lower() for e in profile.person().emails}
            for address in (previous.address, account.address):
                if address.lower() not in known:
                    profile.conn.execute(
                        "INSERT INTO identifier (kind, value) VALUES ('email', ?)", (address,)
                    )
            emails.sync(profile)
        action = "changed" if changed else "reconnected"
        events.append(profile.conn, "mailbox_" + action, actor="you")
        return redirect("/settings/mailbox?action=" + action)

    google_target: tuple[str, str] | None = None
    reconnecting: dict[str, google_oauth.SignIn] = {}
    app.state.google_reconnecting = reconnecting

    @app.post("/settings/google")
    async def reconnect_start(request: Request) -> Response:
        nonlocal google_target
        form = _flat(await read_form(request))
        client = google_oauth.client()
        if client is None or state.workspace.demo:
            return redirect("/settings")
        with opened(state) as profile:
            account = profile.mail_account() if profile else None
            google_target = (
                (profile.id, form.get("address") or account.address)
                if profile and account
                else None
            )
        if account is None or google_target is None:
            return redirect("/settings")
        if "current" in reconnecting:
            reconnecting.pop("current").close()
        sign_in = google_oauth.start(client, hint=google_target[1])
        reconnecting["current"] = sign_in
        await asyncio.to_thread(google_oauth.open_browser, sign_in.url)
        return redirect("/settings/google")

    @app.get("/settings/google", response_class=HTMLResponse)
    def reconnect_wait(request: Request) -> Response:
        sign_in = reconnecting.get("current")
        if sign_in is None:
            return redirect("/settings")
        answer = sign_in.poll()
        turn = our_turn() if answer is not None else None

        def not_yet() -> Response:
            return render(
                request,
                "setup_google.html",
                title="Sign in with Google",
                url=sign_in.url,
                cancel_url="/settings/google/cancel",
                cancel_label="Cancel",
            )

        if answer is None or turn is None:
            return not_yet()
        with turn, the_profile(state) as profile:
            try:
                can_write(profile)  # before using up Google's answer, which works only once
            except BusyError:
                return not_yet()  # and the page looks again by itself
            reconnecting.pop("current", None)
            address, token = gmail_api.finish_sign_in(sign_in, answer)  # errors show as a page
            previous = profile.mail_account()
            if (
                not previous
                or not google_target
                or google_target[0] != profile.id
                or google_target[1].lower() != address.lower()
            ):
                raise ProfileError("Sign in with the mailbox you chose. Nothing has changed.")
            return save_connection(
                profile, google_account(address, is_own_mailbox=previous.is_own_mailbox), token
            )

    @app.post("/settings/google/cancel")
    async def reconnect_cancel(request: Request) -> Response:
        await read_form(request)
        if "current" in reconnecting:
            reconnecting.pop("current").close()
        return redirect("/settings")

    # Or restore from a backup in Google Drive (stealth.backup) ------------------------------

    def restore_page(request: Request, errors: dict[str, str]) -> Response:
        current = draft()
        backups = None
        if current.restore_token:
            client = google_oauth.client()
            assert client is not None
            drive = Drive(gmail_api.GmailSession(client, current.restore_token))
            backups = backup.newest_per_profile(drive)
        return render(
            request,
            "setup_restore.html",
            title="Restore from a backup",
            backups=backups,
            address=current.restore_address,
            errors=errors,
        )

    @app.get("/setup/restore", response_class=HTMLResponse)
    def restore_start_page(request: Request) -> Response:
        if google_oauth.client() is None:
            return redirect("/setup")
        return restore_page(request, {})

    @app.post("/setup/restore/google")
    async def restore_sign_in(request: Request) -> Response:
        await read_form(request)
        current = draft()
        client = google_oauth.client()
        if client is None:
            return redirect("/setup")
        if current.google is not None:
            current.google.close()
        current.google = google_oauth.start(client)
        await asyncio.to_thread(google_oauth.open_browser, current.google.url)
        return redirect("/setup/restore/google")

    @app.get("/setup/restore/google", response_class=HTMLResponse)
    def restore_wait(request: Request) -> Response:
        current = draft()
        sign_in = current.google
        if sign_in is None:
            return redirect("/setup/restore")
        answer = sign_in.poll()
        if answer is None:
            return render(
                request,
                "setup_google.html",
                title="Sign in with Google",
                url=sign_in.url,
                cancel_url="/setup/restore/google/cancel",
                cancel_label="Cancel",
            )
        current.google = None
        try:
            current.restore_address, current.restore_token = gmail_api.finish_sign_in(
                sign_in, answer
            )
        except StealthError as exc:
            return restore_page(request, {"google": exc.message + (f" {exc.hint or ''}")})
        return redirect("/setup/restore")

    @app.post("/setup/restore/google/cancel")
    async def restore_cancel(request: Request) -> Response:
        await read_form(request)
        current = draft()
        if current.google is not None:
            current.google.close()
            current.google = None
        return redirect("/setup/restore")

    @app.post("/setup/restore")
    def restore_open(request: Request, posted: Posted) -> Response:
        form = _flat(posted)
        current = draft()
        client = google_oauth.client()
        if not current.restore_token or client is None:
            return redirect("/setup/restore")
        if not form.get("code", "").strip():
            return restore_page(request, {"code": "Enter your recovery code."})
        drive = Drive(gmail_api.GmailSession(client, current.restore_token))
        chosen = form.get("backup", "")
        if chosen not in {f.file.id for f in backup.newest_per_profile(drive)}:
            return restore_page(request, {"backup": "Choose one of the backups listed."})
        data = drive.download(chosen)
        with state.workspace.lock.claim(alone=True):
            store = state.workspace.store
            try:
                restored = backup.open_backup(store, data, form["code"])
            except StealthError as exc:
                return restore_page(request, {"code": exc.message + (f" {exc.hint or ''}")})
            with store.open(restored) as profile:
                previous = profile.mail_account()
                own = previous.is_own_mailbox if previous else True
                profile.save_mail_account(
                    google_account(current.restore_address, is_own_mailbox=own),
                    password=current.restore_token,
                )
        drafts.pop("current", None)  # forget the token held for this
        return redirect("/")

    # 4. Recovery code -----------------------------------------------------------------------

    @app.get("/setup/recovery", response_class=HTMLResponse)
    def recovery_page(request: Request) -> Response:
        current = profile_made()
        if current.recovery_code is None:
            return redirect("/setup/companies")
        return step(request, "setup_recovery.html", 4, code=current.recovery_code, errors={})

    @app.post("/setup/recovery")
    async def recovery(request: Request) -> Response:
        form = _flat(await read_form(request))
        current = profile_made()
        if form.get("kept") != "yes" and current.recovery_code is not None:
            return step(
                request,
                "setup_recovery.html",
                4,
                code=current.recovery_code,
                errors={"kept": "Tick the box once you've written the code down or printed it."},
            )
        current.recovery_code = None  # never shown again
        return redirect("/setup/companies")

    # 5. Companies ---------------------------------------------------------------------------

    @app.get("/setup/companies", response_class=HTMLResponse)
    def companies_page(request: Request) -> Response:
        profile_made()
        with the_profile(state) as profile:
            brokers = state.workspace.brokers()
            jurisdiction = engine.jurisdiction_of(profile)
            settings = profile.settings()
            core = [s.broker for s in select_brokers(brokers, jurisdiction, _everything(settings))]
            return step(
                request,
                "setup_companies.html",
                5,
                numbers=counts(brokers, jurisdiction),
                core=sorted(core, key=lambda b: b.name.lower()),
                settings=settings,
                profile=profile,
            )

    @app.post("/setup/companies")
    async def companies(request: Request) -> Response:
        form = await read_form(request)
        profile_made()
        with changing(state) as profile:
            brokers = state.workspace.brokers()
            jurisdiction = engine.jurisdiction_of(profile)
            everything = _everything(profile.settings())
            offered = {s.broker.id for s in select_brokers(brokers, jurisdiction, everything)}
            kept = set(form.get("broker", []))
            profile.save_settings(
                include_extended=first(form, "extended") == "yes",
                skip_brokers=sorted(offered - kept),
            )
        return redirect("/setup/finish")

    # 6. Finish ------------------------------------------------------------------------------

    @app.get("/setup/finish", response_class=HTMLResponse)
    def finish_page(request: Request) -> Response:
        profile_made()
        with the_profile(state) as profile:
            brokers = state.workspace.brokers()
            due = engine.due_selections(
                profile,
                select_brokers(brokers, engine.jurisdiction_of(profile), profile.settings()),
            )
            by_email = sum(1 for s in due if s.broker.method == "email" and s.broker.email)
            return step(
                request,
                "setup_finish.html",
                6,
                by_email=by_email,
                by_form=len(due) - by_email,
                person=profile.person(),
                account=profile.mail_account(),
                autostart_available=autostart.available(),
                autopilot_on=autopilot.is_on(profile.settings()),
                hour=profile.settings().auto_run_hour,
            )

    @app.post("/setup/finish")
    async def finish(request: Request) -> Response:
        form = await read_form(request)
        profile_made()
        with changing(state) as profile, one_step(profile.conn):
            engine.open_cases(profile, state.workspace.brokers(), hold=True)
            settings = profile.settings()
            start = settings.autopilot_from
            if autopilot.is_on(settings):
                tomorrow = clock.local_date(engine.jurisdiction_of(profile).tz) + timedelta(days=1)
                start = max(tomorrow, autopilot.starts_on(settings) or tomorrow).isoformat()
            profile.save_settings(setting_up=False, autopilot_from=start)
        if first(form, "autostart") == "yes":
            autostart.set_enabled(True)
        drafts.pop("current", None)
        return redirect("/approve?start=1")

    # People -------------------------------------------------------------------------------

    @app.get("/people", response_class=HTMLResponse)
    def people(request: Request) -> Response:
        store = state.workspace.store
        active = store.active_id() if store.list_ids() else None
        people, numbers = [], {}
        for profile_id in store.list_ids():
            shown: dict[str, Any]
            folder = store.root / profile_id
            has_data = (folder / "stealth.db").exists()
            opened_it = False
            try:
                with store.open(profile_id) as profile:
                    opened_it = True
                    shown = {
                        "name": profile.person().display_name,
                        "account": profile.mail_account(),
                        "consents": profile.consents(),
                        "broken": "",
                    }
                    if profile_id == active:
                        numbers = numbers_now(state, profile)
            except Exception as exc:
                # One profile that won't open mustn't take the page, and its Delete, with it:
                # whatever went wrong, the password store's own kinds of error included.
                if not isinstance(exc, StealthError):
                    log.warning("People: a profile wouldn't open", exc_info=exc)
                half = store.half_deleted(profile_id)
                # What deleting it would lose, for the row and the Delete sheet to say.
                # Nothing when its files have gone or setup stopped before anything was saved.
                # A profile that opens and has no details in it was either never set up or
                # has lost its database: its letters, kept as files of their own, tell which.
                blank = opened_it and isinstance(exc, ProfileError)
                if half:
                    left = ""
                elif isinstance(exc, DatabaseAwayError):
                    # The database is missing or empty, and wasn't opened. Its letters may be
                    # there still; if not, deleting would at least take the key it would need
                    # if it was only moved.
                    left = "letters" if _has_letters(folder) else "key"
                elif has_data and not blank:
                    left = "information"
                else:
                    left = "letters" if _has_letters(folder) else ""
                shown = {
                    "name": "Unknown person",
                    "account": None,
                    "consents": [],
                    "broken": _why_not(half, exc, left, folder),
                    "left": left,
                    "letters_left": LETTERS_LEFT,
                }
            people.append({"id": profile_id, "active": profile_id == active, **shown})
        return render(request, "people.html", title="People", people=people, nav_counts=numbers)

    @app.post("/people/switch")
    async def switch(request: Request) -> Response:
        form = await read_form(request)
        state.workspace.store.set_active(first(form, "profile"))
        return redirect("/")

    @app.post("/people/delete")
    def delete(form: Posted) -> Response:
        if first(form, "confirm").strip().upper() != "DELETE":
            raise ProfileError(
                "Nothing was deleted.", hint="To delete someone, type DELETE in the box first."
            )
        # Not in a gap in a check: that check has their files open.
        try:
            with state.workspace.lock.claim(alone=True):
                state.workspace.store.delete(first(form, "profile"))
        finally:
            # Nothing about their letters stays in memory: also when some of their files were
            # still in use and go later.
            emails.forget()
        return redirect("/people")


LETTERS_LEFT = (
    "Stealth can't find this person's details, but their letters and replies are still on "
    "this computer."
)


def _has_letters(folder: Path) -> bool:
    """Whether any letter or reply is kept for this profile. They are files of their own
    beside the database, and outlive it."""

    def stop(error: OSError) -> None:
        raise error  # left alone, a folder that can't be read looks like an empty one

    try:
        return any(files for _root, _folders, files in os.walk(folder / "evidence", onerror=stop))
    except FileNotFoundError:
        return False
    except OSError:
        return True  # can't tell: say they may be there before anything is deleted


def _why_not(half_deleted: bool, exc: Exception, left: str, folder: Path) -> str:
    """Why a profile won't open and what can be done, for the row beside its Delete button."""
    if half_deleted:
        return f"{HALF_DELETED} Delete them again to finish."
    if not folder.exists():
        return "This person's files are missing from this computer."
    away = isinstance(exc, DatabaseAwayError)
    back = f" If their stealth.db file was moved, put it back in {folder}." if away else ""
    if left == "letters":
        said = f"{exc.message} " if isinstance(exc, DatabaseKeyError) else ""
        return f"{said}{LETTERS_LEFT} Don't delete them if you want to keep those.{back}"
    if away:
        return (
            "This person's information isn't in its folder, so Stealth can't open it."
            f"{back} Don't delete them unless the file is lost for good: its key would go too."
        )
    if isinstance(exc, DatabaseKeyError):
        said = exc.message  # not its hint: see CANT_UNLOCK_HERE
    elif isinstance(exc, StealthError):
        said = " ".join(part for part in (exc.message, exc.hint) if part)
    else:
        said = "Stealth can't open this person's information."
    if not left:
        return said
    # Delete is the only button beside this, and it is not the way out.
    said += " Their information is still on this computer."
    if isinstance(exc, DatabaseKeyError):
        return f"{said} {hint_for(folder)[:-1]}, and don't delete them if you want to keep it."
    return f"{said} Don't delete them if you want to keep it."


def _everything(settings: Settings) -> Settings:
    """The default companies with nothing skipped, so the list can show what's been unticked."""
    return replace(settings, skip_brokers=[], include_extended=False)


def _connection_message(exc: StealthError, account: MailAccount) -> str:
    if exc.hint and "myaccount.google.com" in exc.hint and account.provider != "gmail-password":
        return exc.message + " Check the app password and try again."
    return exc.message + (f" {exc.hint}" if exc.hint else "")


def _account_from(
    form: dict[str, str], *, own: bool, errors: dict[str, str]
) -> tuple[MailAccount | None, str]:
    """Turn the email form into account settings, filling `errors` with anything wrong."""
    address = form.get("address", "").strip()
    password = form.get("password", "")
    choice = form.get("provider", "")
    if not EMAIL_RE.match(address):
        errors["address"] = "Enter the email address the letters will come from."
    found = providers.detect(address)
    if found.kind == "microsoft":
        errors["provider"] = "Stealth doesn't have Microsoft sign-in."
        return None, ""
    if choice != (found.provider.key if found.provider else "other"):
        errors["provider"] = "The provider doesn't match this address."
        return None, ""
    if not password.strip():
        errors["password"] = "Enter the app password."  # noqa: S105 - a message, not a password
    if choice in PROVIDERS:
        if choice == "gmail":
            password = password.replace(" ", "")  # Google shows app passwords in groups of four
        preset = provider_account(PROVIDERS[choice], address, is_own_mailbox=own)
        return (None if errors else preset), password
    if choice != "other":
        errors["provider"] = "Choose your email provider."
        return None, ""
    account = _manual_account(form, address, own=own, errors=errors)
    return (None if errors else account), password


def _manual_account(
    form: dict[str, str], address: str, *, own: bool, errors: dict[str, str]
) -> MailAccount | None:
    values: dict[str, Any] = {}
    for prefix, default_port in (("smtp", 587), ("imap", 993)):
        host = form.get(f"{prefix}_host", "").strip()
        security = form.get(f"{prefix}_security", "")
        port_text = form.get(f"{prefix}_port", "").strip() or str(default_port)
        if not host:
            errors[f"{prefix}_host"] = "Enter the server name, from your provider's help pages."
        if not port_text.isdigit() or not 0 < int(port_text) < 65536:
            errors[f"{prefix}_port"] = "Enter a port number, such as 587 or 993."
        allowed = ("starttls", "ssl", "none") if prefix == "smtp" else ("ssl", "none")
        if security not in allowed:
            errors[f"{prefix}_security"] = "Choose how the connection is protected."
        elif security == "none" and host and not _is_loopback(host):
            # An unprotected connection would send the password across the network as plain text.
            errors[f"{prefix}_security"] = "Choose a protected connection (SSL or STARTTLS)."
        values[prefix] = (host, int(port_text) if port_text.isdigit() else 0, security)
    if errors:
        return None
    (smtp_host, smtp_port, smtp_security), (imap_host, imap_port, imap_security) = (
        values["smtp"],
        values["imap"],
    )
    return MailAccount(
        provider="smtp",
        address=address,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_security=smtp_security,
        imap_host=imap_host,
        imap_port=imap_port,
        imap_security=imap_security,
        username=form.get("username", "").strip() or address,
        is_own_mailbox=own,
    )
