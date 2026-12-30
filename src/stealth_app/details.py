"""The "Your details" page: the names, emails, addresses and phone numbers letters may use."""

from __future__ import annotations

import re
from dataclasses import dataclass
from email.message import EmailMessage
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from starlette.responses import Response

from stealth import emails, senders, unsure
from stealth.cases.engine import jurisdiction_of, sent_today
from stealth.cases.fence import keep_to
from stealth.core.errors import ProfileError, StealthError
from stealth.mail import providers
from stealth.mail.smtp_imap import check_connection
from stealth.profiles import details as person_details
from stealth.profiles.models import Person
from stealth.profiles.store import Profile
from stealth_app import setup_wizard
from stealth_app.dashboard import (
    Posted,
    State,
    approved_and_waiting,
    changing,
    first,
    letters_watch,
    not_set_up,
    opened,
    read_form,
    redirect,
    render,
    saying_who_was_written_to,
    start_job,
)
from stealth_app.workspace import Job


def _preview(profile: Profile, item: emails.Missing) -> EmailMessage | None:
    """The note as it would go to one company, to read first."""
    try:
        return emails.message_for(profile, item.case, item.addresses)
    except Exception as exc:  # the page is still wanted without it
        keep_to(exc, "a note couldn't be written")
        return None


@dataclass(frozen=True)
class Kind:
    key: str
    title: str
    one: str  # "an email address"
    label: str  # the add field's label
    hint: str
    input_type: str = "text"
    autocomplete: str = "off"


KINDS = {
    k.key: k
    for k in [
        Kind(
            "email",
            "Email addresses",
            "an email address",
            "Add another email",
            "Every address companies might have for you, old ones too.",
            "email",
            "email",
        ),
        Kind(
            "name",
            "Names",
            "a name",
            "Add another name",
            "A maiden name, or any name you've used in the past.",
            autocomplete="name",
        ),
        Kind(
            "address",
            "Home addresses",
            "a home address",
            "Add another address",
            "Where you live now or lived in the last six years, with the postcode, on one line.",
            autocomplete="street-address",
        ),
        Kind(
            "phone",
            "Phone numbers",
            "a phone number",
            "Add another number",
            "Mobile or landline.",
            "tel",
            "tel",
        ),
    ]
}

# What the page says after a change. Chosen by a short code in the address, never by its text.
NOTES = {
    "added": ("good", "Added. Letters not yet sent will use it."),
    "changed": ("good", "Changed. Letters not yet sent will use the new details."),
    "removed": (
        "",
        "Removed. Letters already sent can't be unsent: companies Stealth has written to still "
        "have it in those letters.",
    ),
    "code-sent": ("good", "Stealth has sent a code to that address. Enter it below."),
    "code-maybe": (
        "problem",
        "Stealth can't tell whether the code went. If it arrives, enter it below. If it doesn't, "
        "send a new one.",
    ),
    "verified": ("good", "Verified. That address is yours."),
    "wrong-code": (
        "problem",
        "That code didn't work. Check the newest email from Stealth, or send a new code.",
    ),
    "kept": ("", "Kept as it is, marked Not verified. Companies are still asked to search for it."),
    "no-follow-up": (
        "",
        "No follow-up will be sent. Any later letter to those companies still lists every "
        "address in your details.",
    ),
}


def _values(person: Person, kind: str) -> list[str]:
    return {
        "email": person.emails,
        "name": [n for n in person.names if n != person.display_name],
        "address": person.addresses,
        "phone": person.phones,
    }[kind]


def _with(person: Person, kind: str, values: list[str]) -> Person:
    """The person with one list replaced, checked by the same rules as `stealth details`."""
    clear = {"name": "other-names", "address": "addresses", "phone": "phones"}
    if not values and kind in clear:
        return person_details.changed_person(
            person, name=None, other_names=None, emails=None, addresses=None, phones=None,
            clear=[clear[kind]],
        )  # fmt: skip
    return person_details.changed_person(
        person,
        name=None,
        other_names=values if kind == "name" else None,
        emails=values if kind == "email" else None,
        addresses=values if kind == "address" else None,
        phones=values if kind == "phone" else None,
        clear=[],
    )


def _kind(form: dict[str, list[str]]) -> Kind:
    try:
        return KINDS[first(form, "kind")]
    except KeyError:
        raise ProfileError("Stealth doesn't keep that kind of detail.") from None


def _sensible(kind: str, value: str) -> None:
    """Catch a slip of the keyboard before it reaches a letter. Not a check that it's real."""
    if kind == "phone" and not (
        7 <= sum(c.isdigit() for c in value) <= 15 and re.fullmatch(r"[+()\d\s.-]+", value)
    ):
        raise ProfileError(
            "That doesn't look like a phone number.",
            hint="Enter the whole number, for example 07700 900123.",
        )
    if kind == "address" and (len(value) < 8 or " " not in value):
        raise ProfileError(
            "That doesn't look like a whole address.",
            hint="Enter the house number, street, town and postcode on one line.",
        )


def _save(profile: Profile, person: Person) -> None:
    profile.save_person(person)
    emails.sync(profile)


def _back(note: str = "", **extra: str) -> Response:
    query = urlencode({k: v for k, v in {"note": note, **extra}.items() if v})
    return redirect("/details" + (f"?{query}" if query else ""))


def _to_offer(profile: Profile) -> list[emails.Missing]:
    """Companies not yet told about an address, leaving out follow-ups already waiting to go."""
    waiting = {
        (item.case.id, address.casefold())
        for item in emails.queued(profile)
        for address in item.addresses
    }
    offer = []
    for item in emails.missing(profile):
        left = [a for a in item.addresses if (item.case.id, a.casefold()) not in waiting]
        if left:
            offer.append(emails.Missing(item.case, left))
    return offer


def _digits(phone: str) -> str:
    """A number however it was typed: "07700 900123" and "+44 7700 900123" are one number."""
    digits = "".join(c for c in phone if c.isdigit())
    return digits[2:] if digits.startswith("44") else digits.lstrip("0")


def _same(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


TELLING = "Telling companies about your other address"


class _NothingToSendError(StealthError):
    """What was ticked no longer needs a letter."""


def install(app: FastAPI, state: State) -> None:
    def _send(profile: Profile, job: Job) -> None:
        transport, _mailbox = state.workspace.mail(profile)
        watch = letters_watch(state, profile, job)
        already = {case.id for case in unsure.everywhere(profile)}
        with saying_who_was_written_to(profile, job):
            sent, failed, waiting = emails.send_queued(profile, transport, watch.pause, watch)
        doubt = [c.broker_name for c in unsure.everywhere(profile) if c.id not in already]
        for name in sent:
            job.lines.append(f"Told {name} about your other address.")
        for name in doubt:
            job.lines.append(
                f"Sending to {name} failed partway, so it may or may not have gone. Stealth will "
                "ask you about it, and won't send it again unless you say so."
            )
        for name in failed:
            job.lines.append(
                f"The email to {name} was turned away, so it didn't go. Stealth will try again at "
                "the next check."
            )
        if watch.stopped:
            job.lines.append(f"{watch.stopped} {approved_and_waiting(profile)}".strip())
        elif waiting > len(failed) and doubt:
            job.lines.append(f"{waiting} more will go at the next check, within your daily limit.")
        elif waiting > len(failed):
            job.lines.append(
                f"{waiting - len(failed)} more will go on the following days, within your daily "
                "limit."
            )
        elif not sent and not failed and not doubt:
            job.lines.append("Nothing needed sending.")

    @app.get("/details", response_class=HTMLResponse)
    def details_page(request: Request, note: str = "") -> Response:
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            person = profile.person()
            account = profile.mail_account()
            statuses = {s.address: s for s in emails.statuses(profile)}
            waiting = _to_offer(profile)
            return render(
                request,
                "details.html",
                profile=profile,
                title="Your details",
                person=person,
                kinds=KINDS,
                lists={key: _values(person, key) for key in KINDS},
                statuses=statuses,
                connected={a.address.lower() for a in senders.connected(profile)},
                supported={a for a in person.emails if providers.detect(a).kind == "password"},
                mailbox=account.address if account else "",
                note=NOTES.get(note),
                missing_cases=len(waiting),
                missing_addresses=sorted({a for item in waiting for a in item.addresses}),
                queued=len(emails.queued(profile)),
                unsure=[u for u in unsure.every(profile) if u.kind == unsure.EXTRA_ADDRESS],
            )

    @app.get("/details/sender")
    def choose_sender() -> Response:
        return _back()

    @app.post("/details/sender")
    def sender(request: Request, form: Posted) -> Response:
        address = first(form, "address")
        with changing(state) as profile:
            if state.workspace.demo:
                raise ProfileError("Leave the demo to connect a mailbox.")
            if first(form, "action") == "disconnect":
                senders.disconnect(profile, address)
                return _back()
            senders.check_address(profile, address)
            found = providers.detect(address)
            assert found.provider
            errors: dict[str, str] = {}
            if "password" in form:
                account, password = setup_wizard._account_from(
                    setup_wizard._flat(form), own=True, errors=errors
                )
                if account:
                    try:
                        check_connection(account, password)
                    except StealthError:
                        errors["password"] = (
                            "Stealth couldn't connect. Check the app password and try again."  # noqa: S105
                        )
                    else:
                        senders.connect(profile, account, password)
                        return _back()
                if not errors.get("password"):
                    errors["password"] = "Check the address and try again."  # noqa: S105
            return render(
                request,
                "details_sender.html",
                profile=profile,
                title="Send from this address too",
                base="/details/sender",
                found=found,
                instructions=providers.steps(found.provider.key),
                values={"address": address},
                errors=errors,
                steps=False,
                changing_address=False,
                google=False,
            )

    @app.post("/details/name")
    async def rename(request: Request) -> Response:
        form = await read_form(request)
        with changing(state) as profile:
            person = profile.person()
            updated = person_details.changed_person(
                person,
                name=first(form, "value"),
                other_names=None,
                emails=None,
                addresses=None,
                phones=None,
                clear=[],
            )
            _save(profile, updated)
        return _back("changed")

    @app.post("/details/add")
    async def add(request: Request) -> Response:
        form = await read_form(request)
        kind = _kind(form)
        value = " ".join(first(form, "value").split())
        if not value:
            raise ProfileError(f"Enter {kind.one} first.")
        _sensible(kind.key, value)
        with changing(state) as profile:
            person = profile.person()
            current = _values(person, kind.key)
            mine = kind.key == "name" and _same(value, person.display_name)
            if (
                mine
                or any(_same(value, v) for v in current)
                or (kind.key == "phone" and any(_digits(value) == _digits(v) for v in current))
            ):
                raise ProfileError("That's already in your details.")
            _save(profile, _with(person, kind.key, [*current, value]))
            if kind.key == "email" and _to_offer(profile):
                return redirect("/details/follow-up?note=added")
        return _back("added")

    @app.post("/details/change")
    async def change(request: Request) -> Response:
        form = await read_form(request)
        kind = _kind(form)
        old = first(form, "old")
        value = " ".join(first(form, "value").split())
        if not value:
            raise ProfileError(f"Enter {kind.one}, or remove this one.")
        _sensible(kind.key, value)
        with changing(state) as profile:
            person = profile.person()
            current = _values(person, kind.key)
            if old not in current:
                raise ProfileError("That detail has changed since this page was opened.")
            account = profile.mail_account()
            if kind.key == "email" and account and _same(old, account.address):
                raise ProfileError(
                    "Letters are sent from this address, so it stays in your details.",
                    hint="To send from a different mailbox, change it in Settings.",
                )
            if any(_same(value, v) for v in current if v != old):
                raise ProfileError("That's already in your details.")
            _save(profile, _with(person, kind.key, [value if v == old else v for v in current]))
        return _back("changed")

    @app.post("/details/remove")
    async def remove(request: Request) -> Response:
        form = await read_form(request)
        kind = _kind(form)
        old = first(form, "old")
        with changing(state) as profile:
            person = profile.person()
            current = _values(person, kind.key)
            if old not in current:
                raise ProfileError("That detail has changed since this page was opened.")
            account = profile.mail_account()
            if kind.key == "email" and account and _same(old, account.address):
                raise ProfileError(
                    "Letters are sent from this address, so it stays in your details.",
                    hint="To send from a different mailbox, change it in Settings.",
                )
            _save(profile, _with(person, kind.key, [v for v in current if v != old]))
        return _back("removed")

    # Checking an address is theirs ------------------------------------------------------------

    @app.post("/details/email/code")
    def send_code(form: Posted) -> Response:
        with changing(state) as profile:
            transport, _mailbox = state.workspace.mail(profile)
            sent = emails.start_check(profile, first(form, "address"), transport)
        return _back("code-sent" if sent else "code-maybe")

    @app.post("/details/email/confirm")
    async def confirm_code(request: Request) -> Response:
        form = await read_form(request)
        with changing(state) as profile:
            ok = emails.confirm(profile, first(form, "address"), first(form, "code"))
        return _back("verified" if ok else "wrong-code")

    @app.post("/details/follow-up/again")
    async def send_again(request: Request) -> Response:
        """A follow-up cut short may or may not have gone: only the person can say "send it"."""
        form = await read_form(request)
        chosen = set(form.get("email", []))

        def retry(profile: Profile) -> None:
            for item in unsure.every(profile):
                if item.kind == unsure.EXTRA_ADDRESS and item.mark in chosen:
                    unsure.send_again(profile, item)

        job = start_job(state, TELLING, _send, "/details", alone=True, first=retry)
        return redirect(f"/jobs/{job.id}")

    # Telling companies already written to -----------------------------------------------------

    @app.get("/details/follow-up", response_class=HTMLResponse)
    def follow_up_page(request: Request, note: str = "") -> Response:
        with opened(state) as profile:
            if profile is None:
                return not_set_up(request)
            waiting = _to_offer(profile)
            if not waiting:
                return _back("added")
            settings = profile.settings()
            left = max(0, settings.daily_send_limit - sent_today(profile, jurisdiction_of(profile)))
            return render(
                request,
                "details_follow_up.html",
                profile=profile,
                title="Tell companies about your other address",
                added=NOTES["added"][1] if note == "added" else "",
                waiting=waiting,
                settled=emails.settled_without(profile),
                addresses=sorted({a for item in waiting for a in item.addresses}),
                daily_limit=settings.daily_send_limit,
                left_today=left,
                preview=_preview(profile, waiting[0]),
            )

    @app.post("/details/follow-up")
    async def follow_up(request: Request) -> Response:
        form = await read_form(request)
        # Only what this page showed: the ticked pairs are approved, the other pairs it listed
        # are turned down, and anything added since is left to be asked about.
        ticked, shown = (
            {
                (int(case_id), address.casefold())
                for case_id, _, address in (v.partition("|") for v in form.get(name, []))
                if case_id.isdigit() and address
            }
            for name in ("pair", "shown")
        )

        def decide(profile: Profile) -> None:
            offered = {
                (item.case.id, a.casefold()) for item in _to_offer(profile) for a in item.addresses
            }
            approved = ticked & shown & offered if first(form, "choice") == "send" else set()
            emails.skip_pairs(profile, sorted((shown & offered) - approved))
            if approved:
                emails.queue_pairs(profile, sorted(approved), actor="you")
            elif sending:
                raise _NothingToSendError("Those companies have been dealt with since.")

        sending = first(form, "choice") == "send" and bool(ticked & shown)
        if not sending:
            with changing(state) as profile:
                decide(profile)
            return _back("no-follow-up")
        try:
            job = start_job(state, TELLING, _send, "/details", alone=True, first=decide)
        except _NothingToSendError:
            return _back("no-follow-up")
        return redirect(f"/jobs/{job.id}")
