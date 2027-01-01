"""The `stealth` command. Only prompts and printing live here; all logic is in the engine."""

from __future__ import annotations

import csv
import dataclasses
import functools
import logging
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from typing import Annotated, Any, ParamSpec, TypeVar

import sqlcipher3
import typer

from stealth import __version__, autopilot, backup, checklist, cycle, emails, unsure
from stealth import rebuild as rebuild_mod
from stealth.cases import engine
from stealth.cases.state import TRANSITIONS, Case, Status, all_cases
from stealth.core import paths
from stealth.core.errors import StealthError
from stealth.core.jurisdictions import for_country
from stealth.core.logging_scrub import setup_logging
from stealth.core.secrets import KeyringStore, SecretStore
from stealth.demo import run_demo
from stealth.mail import gmail_api, google_oauth
from stealth.mail.factory import open_mail
from stealth.mail.smtp_imap import check_connection
from stealth.profiles.details import CLEARABLE as CLEARABLE
from stealth.profiles.details import EMAIL_RE as EMAIL_RE
from stealth.profiles.details import _cleaned as _cleaned
from stealth.profiles.details import changed_person as changed_person
from stealth.profiles.models import (
    GMAIL_DEFAULTS,
    GOOGLE_PROVIDER,
    MailAccount,
    Person,
    google_account,
)
from stealth.profiles.store import Profile, ProfileStore
from stealth.registry.loader import Broker, counts, load_registry, select_brokers

app = typer.Typer(
    help="Stealth: remove your personal data from data brokers, from your own computer.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)
log = logging.getLogger("stealth.cli")

P = ParamSpec("P")
R = TypeVar("R")
ProfileOption = Annotated[str | None, typer.Option(help="Profile id, if you have more than one.")]
LiveOption = Annotated[bool, typer.Option("--live", help="Really send. Without it, only preview.")]
NoteOption = Annotated[str, typer.Option(help="A note to keep in the company's history.")]


def _secrets() -> SecretStore:
    return KeyringStore()


def _store() -> ProfileStore:
    return ProfileStore(_secrets())


def _iso_date(text: str) -> str:
    try:
        return date.fromisoformat(text.strip()).isoformat()
    except ValueError as exc:
        raise StealthError(f"{text} isn't a date. Use YYYY-MM-DD, for example 2026-12-01.") from exc


@contextmanager
def _profile(profile_id: str | None) -> Iterator[Profile]:
    with _store().open(profile_id) as profile:
        yield profile


def _brokers() -> dict[str, Broker]:
    return load_registry()


def guarded(function: Callable[P, R]) -> Callable[P, R]:
    """Show plain English for failures we expect, and never a traceback for ones we don't."""

    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return function(*args, **kwargs)
        except StealthError as exc:
            typer.secho(exc.message, fg=typer.colors.RED, err=True)
            if exc.hint:
                typer.echo(exc.hint, err=True)
            raise typer.Exit(1) from exc
        except (typer.Exit, typer.Abort):
            raise
        except Exception as exc:
            log.exception("unexpected error")
            typer.secho("Something went wrong inside Stealth.", fg=typer.colors.RED, err=True)
            typer.echo(f"Details were saved to the log in {paths.logs_dir()}", err=True)
            raise typer.Exit(2) from exc

    return wrapper


def _show_version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit


@app.callback()
def _startup(
    version: Annotated[
        bool,
        typer.Option("--version", help="Show the version.", callback=_show_version, is_eager=True),
    ] = False,
) -> None:
    setup_logging(paths.logs_dir())


def _ask_email(label: str, default: str | None = None) -> str:
    while True:
        value = str(typer.prompt(label, default=default)).strip()
        if EMAIL_RE.match(value):
            return value
        typer.secho(f"{value!r} isn't an email address. Try again.", fg="red")


def _ask_password(account: MailAccount) -> str:
    """An app password the provider accepts, or one the person chose to save unchecked.

    Proving it works here, before anything is saved, is what the desktop app does too. Without
    it, a mistyped password is only discovered when the first letter fails to send.
    """
    while True:
        password = typer.prompt(
            "App password (stored in your computer's keychain)", hide_input=True
        )
        password = str(password).replace(" ", "")  # Google shows app passwords in groups of four
        if account.smtp_host == GMAIL_DEFAULTS["smtp_host"] and len(password) != 16:
            typer.secho(
                f"That's {len(password)} characters, but a Gmail app password is 16 letters. "
                "Make one at https://myaccount.google.com/apppasswords",
                fg="red",
            )
            continue
        typer.echo("Checking Stealth can send and read mail...")
        try:
            check_connection(account, password)
        except StealthError as exc:
            typer.secho(exc.message, fg="red")
            if exc.hint:
                typer.echo(exc.hint)
            if typer.confirm("Save it anyway and fix this later?", default=False):
                return password
            continue
        typer.secho("It works.", fg="green")
        return password


def _google_sign_in(hint: str = "") -> tuple[str, str]:
    """Sign in with Google in the browser. Returns (address, refresh token)."""
    client = google_oauth.client()
    if client is None:
        raise StealthError("Google sign-in isn't set up in this copy of Stealth.")
    sign_in = google_oauth.start(client, hint=hint)
    typer.echo("\nYour browser will open so you can sign in to Google. If it doesn't, open:")
    typer.echo(sign_in.url)
    google_oauth.open_browser(sign_in.url)
    typer.echo(f"Waiting up to {google_oauth.SIGN_IN_MINUTES} minutes for you to finish...")
    address, token = gmail_api.finish_sign_in(sign_in, sign_in.wait())
    typer.secho(f"Signed in as {address}.", fg="green")
    return address, token


def _ask_list(label: str, first: str | None = None) -> list[str]:
    """Ask for any number of values, one per line, ending with a blank."""
    items = [first] if first else []
    while True:
        value = typer.prompt(f"{label} (press Enter to finish)", default="", show_default=False)
        if not value.strip():
            return items
        items.append(value.strip())


def _ask_app_password_account(
    email_address: str, for_someone_else: bool
) -> tuple[MailAccount, str]:
    """The mail servers and app password, for providers other than Google sign-in."""
    typer.echo("These defaults are for Gmail.")
    typer.echo("Gmail needs an app password: https://myaccount.google.com/apppasswords\n")
    sender = _ask_email("Send from this address", default=email_address)
    smtp_host = typer.prompt("SMTP server", default=GMAIL_DEFAULTS["smtp_host"])
    smtp_port = typer.prompt("SMTP port", default=GMAIL_DEFAULTS["smtp_port"], type=int)
    imap_host = typer.prompt("IMAP server", default=GMAIL_DEFAULTS["imap_host"])
    imap_port = typer.prompt("IMAP port", default=GMAIL_DEFAULTS["imap_port"], type=int)
    account = MailAccount(
        provider="smtp",
        address=sender,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_security="ssl" if smtp_port == 465 else "starttls",
        imap_host=imap_host,
        imap_port=imap_port,
        imap_security="ssl",
        username=sender,
        is_own_mailbox=not for_someone_else,
    )
    return account, _ask_password(account)


@app.command()
@guarded
def init() -> None:
    """Set up a new profile: your details, email account and sending preferences."""
    typer.echo("Stealth keeps everything on this computer. Let's set up your profile.\n")
    name = typer.prompt("Your full name")
    names = _ask_list("Any other names you've used", first=name)
    email_address = _ask_email("Your main email address")
    emails = _ask_list("Any other email addresses", first=email_address)
    addresses = _ask_list("Home address, past or present")
    phones = _ask_list("Phone number")
    for_someone_else = typer.confirm("Are you setting this up for someone else?", default=False)

    typer.echo("\nStealth sends from your own mailbox.")
    use_google = google_oauth.client() is not None and typer.confirm(
        "Sign in with Google? (For Gmail. No app password needed)", default=True
    )
    if use_google:
        sender, password = _google_sign_in(hint=email_address)
        account = google_account(sender, is_own_mailbox=not for_someone_else)
    else:
        account, password = _ask_app_password_account(email_address, for_someone_else)

    typer.echo("")
    people_search = typer.prompt("Days before repeating people-search requests", default=60)
    other = typer.prompt("Days before repeating other requests", default=90)
    delay = typer.prompt("Seconds between emails", default=20)
    limit = typer.prompt("Most emails to send in a day", default=40)
    skip = typer.prompt("Broker ids to skip, comma separated", default="", show_default=False)

    store = _store()
    profile_id, recovery_code = store.create()
    with store.open(profile_id) as profile:
        profile.save_person(
            Person(
                display_name=name,
                names=names,
                emails=emails,
                addresses=addresses,
                phones=phones,
            )
        )
        profile.save_mail_account(account, password=password)
        profile.save_settings(
            resend_days_people_search=int(people_search),
            resend_days_other=int(other),
            send_delay_seconds=int(delay),
            daily_send_limit=int(limit),
            skip_brokers=[s.strip() for s in skip.split(",") if s.strip()],
            autopilot=True,  # for the desktop app's daily check; see `stealth autopilot`
        )
        if for_someone_else:
            given_by = typer.prompt("Who agreed to this? (their name)", default=name)
            method = typer.prompt("How did they agree? (for example: in person)")
            profile.record_consent(name, given_by=given_by, method=method)

    typer.echo(f"\nProfile created: {profile_id}")
    typer.secho(f"Your recovery code: {recovery_code}", bold=True)
    typer.echo("Write this down and keep it safe. It's the only way back in if this computer's")
    typer.echo("keychain is lost, and Stealth can't show it again. It also opens your backups.")
    typer.echo("\nNext: `stealth send` to preview your letters.")
    if use_google:
        typer.echo("Lost an earlier profile? `stealth rebuild` puts its cases back from Gmail.")


def _show_person(person: Person) -> None:
    rows = [
        ("Full name", [person.display_name]),
        (
            "Other names",
            person.names[1:] if person.names[:1] == [person.display_name] else person.names,
        ),
        ("Emails", person.emails),
        ("Addresses", person.addresses),
        ("Phones", person.phones),
    ]
    for label, values in rows:
        typer.echo(f"  {label + ':':<13} {', '.join(values) if values else '(none)'}")


@app.command()
@guarded
def details(
    name: Annotated[
        str | None, typer.Option(help="Your full name, as companies would have it.")
    ] = None,
    other_name: Annotated[
        list[str] | None, typer.Option(help="Another name you've used. Repeat for more.")
    ] = None,
    email: Annotated[
        list[str] | None, typer.Option(help="An email address. Repeat for more; replaces the list.")
    ] = None,
    address: Annotated[
        list[str] | None,
        typer.Option(help="A home address, now or in the last six years. Repeat for more."),
    ] = None,
    phone: Annotated[
        list[str] | None, typer.Option(help="A phone number. Repeat for more.")
    ] = None,
    clear: Annotated[
        list[str] | None,
        typer.Option(help="Empty a list: other-names, addresses or phones. Repeat for more."),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Skip the confirmation.")] = False,
    profile_id: ProfileOption = None,
) -> None:
    """See or change the details your letters use. Each option you give replaces that list."""
    with _profile(profile_id) as profile:
        person = profile.person()
        asked = any(v is not None for v in (name, other_name, email, address, phone, clear))
        if not asked:
            typer.echo("Your letters use these details:")
            _show_person(person)
            typer.echo(
                '\nChange them with options, for example: stealth details --name "Sam Smith"'
            )
            return
        updated = changed_person(
            person,
            name=name,
            other_names=other_name,
            emails=email,
            addresses=address,
            phones=phone,
            clear=clear or [],
        )
        if updated == person:
            typer.echo("Nothing to change.")
            return
        typer.echo("Now:")
        _show_person(person)
        typer.echo("\nAfter the change:")
        _show_person(updated)
        if not yes and not typer.confirm("\nSave these details?", default=True):
            typer.echo("Nothing was changed.")
            return
        profile.save_person(updated)
        emails.sync(profile)
    typer.echo(
        "Saved. Letters not yet sent will use the new details; letters already sent don't change."
    )
    typer.echo("Check one with `stealth send` (a preview: nothing is sent).")


@app.command()
@guarded
def password(profile_id: ProfileOption = None, address: str | None = None) -> None:
    """Replace the app password (and optionally the sending address), checking it works first."""
    with _profile(profile_id) as profile:
        account = profile.mail_account()
        if account is None:
            raise StealthError("This profile has no email account yet.", hint="Run `stealth init`.")
        if account.provider == GOOGLE_PROVIDER:
            raise StealthError(
                "This profile signs in with Google, so it has no app password.",
                hint="Run `stealth google` to sign in again.",
            )
        if address:
            if not EMAIL_RE.match(address):
                raise StealthError(f"{address!r} isn't an email address.")
            account = dataclasses.replace(account, address=address, username=address)
        typer.echo(f"Sending from: {account.address}")
        new = _ask_password(account)
        profile.save_mail_account(account, password=new)
    typer.echo("Saved.")


@app.command()
@guarded
def google(profile_id: ProfileOption = None) -> None:
    """Sign in with Google (again), so mail goes over the Gmail API instead of an app password."""
    with _profile(profile_id) as profile:
        current = profile.mail_account()
        address, token = _google_sign_in(hint=current.address if current else "")
        own = current.is_own_mailbox if current else True
        profile.save_mail_account(google_account(address, is_own_mailbox=own), password=token)
    typer.echo("Saved. Stealth will send and read mail through Google from now on.")


def _print_preview(report: engine.SendReport, profile: Profile) -> None:
    typer.echo(f"Preview: {len(report.written)} letters written to {profile.outbox}")
    if report.forms:
        typer.echo(f"{len(report.forms)} companies use web forms: see `stealth forms`.")


def _confirm_send(brokers: dict[str, Broker], profile: Profile) -> None:
    jurisdiction = engine.jurisdiction_of(profile)
    settings = profile.settings()
    due = engine.due_selections(profile, select_brokers(brokers, jurisdiction, settings))
    emails = [s for s in due if s.broker.method == "email"]
    account = profile.mail_account()
    assert account
    typer.echo(f"From: {account.address}")
    typer.echo(f"Companies due a letter: {len(emails)} by email, {len(due) - len(emails)} by form")
    limit = settings.daily_send_limit - engine.sent_today(profile, jurisdiction)
    typer.echo(f"Sending up to {max(0, limit)} today, {settings.send_delay_seconds}s apart.")
    if account.provider == GOOGLE_PROVIDER:
        typer.echo("The rest go on later days. A copy of each goes in your Gmail Sent folder.")
    else:
        typer.echo(f"The rest go on later days. A copy of each is BCCed to {account.address}.")
    if not typer.confirm("Send these now?", default=False):
        raise typer.Abort


def _only(brokers: dict[str, Broker], broker_id: str, profile: Profile) -> dict[str, Broker]:
    """Narrow the list to one broker, refusing anything that would quietly send nothing."""
    if broker_id not in brokers:
        raise StealthError(f"There's no broker with the id {broker_id}.")
    narrowed = {broker_id: brokers[broker_id]}
    jurisdiction = engine.jurisdiction_of(profile)
    if not select_brokers(narrowed, jurisdiction, profile.settings()):
        raise StealthError(
            f"{narrowed[broker_id].name} isn't on your list.",
            hint="It may be an optional company, or on your skip list.",
        )
    return narrowed


@app.command()
@guarded
def send(
    live: LiveOption = False,
    yes: Annotated[bool, typer.Option("--yes", help="Skip the confirmation.")] = False,
    only: Annotated[str | None, typer.Option(help="Send to this one broker id only.")] = None,
    profile_id: ProfileOption = None,
) -> None:
    """Preview your letters, or send them with --live."""
    brokers = _brokers()
    with _profile(profile_id) as profile:
        if only:
            brokers = _only(brokers, only, profile)
        if not live:
            _print_preview(engine.preview_requests(profile, brokers), profile)
            typer.echo("Nothing was sent. Add --live to send for real.")
            typer.echo("References are made when a letter is really sent, so they'll differ.")
            return
        if not yes:
            _confirm_send(brokers, profile)
        transport, _ = open_mail(profile)
        report = engine.send_requests(profile, brokers, transport, sleep=time.sleep, only=only)
        typer.echo(f"Sent {len(report.sent)}.")
        if report.held_back:
            typer.echo(f"{report.held_back} held back by your daily limit, for later runs.")
        if report.failed:
            typer.secho(f"Failed: {', '.join(report.failed)}", fg=typer.colors.YELLOW)


@app.command()
@guarded
def inbox(
    looked: Annotated[
        bool,
        typer.Option(
            "--looked", help="You have looked yourself at the emails Stealth couldn't read."
        ),
    ] = False,
    profile_id: ProfileOption = None,
) -> None:
    """Check your mailbox for replies. Your mailbox is only ever read, never changed."""
    from stealth.inbox import stuck
    from stealth.inbox.processor import MORE_MAIL, SPAM_UNREAD, process_inbox

    with _profile(profile_id) as profile:
        if looked:
            stuck.looked(profile, [n for mail in stuck.to_look_at(profile) for n in mail.ids])
        _, mailbox = open_mail(profile)
        report = process_inbox(profile, mailbox, _brokers())
        cases = {case.broker_name: case for case in all_cases(profile.conn)}
        names = {case.id: name for name, case in cases.items()}
        couldnt = [m.said(names.get(m.case_id or 0, "")) for m in stuck.to_look_at(profile)]
    # Every reply Stealth matched counts, including the ones it settled by itself: printing only
    # those left for a person said "0 replies" right after a case was closed as removed.
    total = len(report.resolved) + len(report.acknowledged) + len(report.replies)
    typer.echo(f"{total} {'reply' if total == 1 else 'replies'}, {len(report.bounces)} bounces.")
    for name, meaning in report.resolved:
        typer.secho(f"  {name}: {meaning}. Recorded.", fg=typer.colors.GREEN)
    for name in report.acknowledged:
        typer.echo(f"  {name}: acknowledged your request. The deadline still stands.")
    for name in report.replies:
        case = cases.get(name)
        if (
            case
            and case.status is not Status.BOUNCED
            and Status.REMOVED not in TRANSITIONS[case.status]
        ):
            # Settled, or not written to yet: `confirm` has nothing to record.
            typer.echo(f"  Reply from {name}: read it in your mailbox. There's nothing to confirm.")
        else:
            typer.echo(f"  Reply from {name}: read it, then run `stealth confirm`.")
    for name in report.bounces:
        typer.secho(f"  {name}: the address bounced.", fg=typer.colors.YELLOW)
    for name in report.doubtful:
        typer.echo(
            f"  An email says your letter to {name} didn't arrive, but Stealth couldn't match it "
            "to your letter. Nothing more goes to them until you say whether it's right: "
            f"`stealth bounce {cases[name].broker_id} --yes` or `--no`."
        )
    if report.unreadable:
        typer.secho(
            f"{report.unreadable} email{'' if report.unreadable == 1 else 's'} couldn't be read. "
            "Look in your own mailbox.",
            fg=typer.colors.YELLOW,
        )
    if report.unfinished:
        typer.secho(
            f"{report.unfinished} email{'' if report.unfinished == 1 else 's'} will be tried "
            "again next time.",
            fg=typer.colors.YELLOW,
        )
    for said in couldnt:
        typer.secho(said, fg=typer.colors.YELLOW)
    if couldnt:
        typer.echo("When you have looked, run `stealth inbox --looked`.")
    if report.left:
        typer.secho(MORE_MAIL, fg=typer.colors.YELLOW)
    if report.spam_unread:
        typer.secho(SPAM_UNREAD, fg=typer.colors.YELLOW)


@app.command()
@guarded
def confirm(
    broker: str,
    outcome: Annotated[
        str,
        typer.Argument(
            help="removed, no_data, cant_find, refused, id_requested, extended, info_supplied, "
            "link_confirmed or escalated"
        ),
    ],
    note: NoteOption = "",
    profile_id: ProfileOption = None,
) -> None:
    """Record what a company's reply meant (or what you found), with an optional note."""
    with _profile(profile_id) as profile:
        case = engine.confirm(profile, broker, outcome)
        engine.add_note(profile, case, note)
    typer.echo(f"{case.broker_name}: now {case.status.value}.")
    if outcome == "link_confirmed" and case.reply_by:
        typer.echo(f"They must reply by {case.reply_by}.")
    if case.status in (Status.REMOVED, Status.NO_DATA) and case.next_action_on:
        typer.echo(
            f"Stealth will ask them again on {case.next_action_on}, in case they re-list you."
        )


@app.command()
@guarded
def bounce(
    broker: str,
    bounced: Annotated[
        bool, typer.Option("--yes/--no", help="Yes, it bounced, or no, ignore that email.")
    ],
    profile_id: ProfileOption = None,
) -> None:
    """Say whether an email is right that your letter to a company didn't arrive."""
    from stealth.inbox.processor import answer_bounce

    with _profile(profile_id) as profile:
        case = answer_bounce(profile, broker, bounced=bounced)
    if bounced:
        typer.echo(f"{case.broker_name}: the address bounced.")
    else:
        typer.echo(f"{case.broker_name}: ignored. Stealth carries on as before.")


@app.command()
@guarded
def complain(broker: str, profile_id: ProfileOption = None) -> None:
    """Send a formal complaint now, after a refusal or a missed deadline. This is your OK."""
    from stealth.cases.state import find_case

    with _profile(profile_id) as profile:
        case = find_case(profile.conn, broker)
        transport, _ = open_mail(profile)
        grievance = engine.REFUSED if case.status is Status.REFUSED else engine.NO_REPLY
        updated = engine.send_complaint(profile, case, transport, grievance=grievance)
    typer.echo(f"Complaint sent to {updated.broker_name}.")


@app.command()
@guarded
def ico(broker: str, profile_id: ProfileOption = None) -> None:
    """Draft a complaint to the ICO about a company."""
    with _profile(profile_id) as profile:
        path = engine.draft_ico_complaint(profile, broker)
    typer.echo(f"Draft written to {path}")
    typer.echo("Once you've submitted it: stealth confirm <broker> escalated")


@app.command("autopilot")
@guarded
def autopilot_command(
    turn: Annotated[str | None, typer.Argument(help="on or off. Leave out to see it.")] = None,
    start: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="No first letters or repeats before this date (YYYY-MM-DD), or 'now'.",
        ),
    ] = None,
    profile_id: ProfileOption = None,
) -> None:
    """See or change Autopilot, and what it has sent. It runs in the desktop app's daily check."""
    with _profile(profile_id) as profile:
        if turn is not None:
            if turn not in ("on", "off"):
                raise StealthError("Say `stealth autopilot on` or `stealth autopilot off`.")
            if turn == "off":
                profile.hold_autopilot_off()  # at once, whatever the app is writing right now
            try:
                profile.save_settings(autopilot=turn == "on", autopilot_explained=True)
            except sqlcipher3.OperationalError:
                if turn == "on":
                    raise
        if start is not None:
            profile.save_settings(autopilot_from=None if start == "now" else _iso_date(start))
        settings = profile.settings()
        on = settings.autopilot
        begins = autopilot.starts_on(settings)
        done = autopilot.sent_automatically(profile, limit=10)
    typer.echo(f"Autopilot is {'on' if on else 'off'}.")
    if begins:
        typer.echo(f"First letters and repeats start on {begins.isoformat()}.")
    if on:
        typer.echo("The desktop app's daily check sends first letters, repeats and complaints.")
    if done:
        typer.echo("\nSent automatically (latest first):")
        for item in done:
            when = item.at.astimezone().strftime("%Y-%m-%d %H:%M")
            typer.echo(f"  {when}  {item.case.broker_name}: {item.label.lower()} ({item.detail})")


@app.command("unsure")
@guarded
def unsure_command(
    broker: Annotated[str | None, typer.Argument(help="Broker id. Leave out to list.")] = None,
    went: Annotated[
        bool | None,
        typer.Option("--went/--again", help="It went, or send it again."),
    ] = None,
    profile_id: ProfileOption = None,
) -> None:
    """Emails that may or may not have gone, because sending stopped partway."""
    with _profile(profile_id) as profile:
        found = unsure.find(profile)
        if broker is not None:
            found = [u for u in found if u.case.broker_id == broker]
            if not found:
                raise StealthError(f"No email to '{broker}' is in doubt.")
        if broker is not None and went is not None:
            if went:
                unsure.it_went(profile, found[0])
                typer.echo(f"Recorded: it went to {found[0].case.broker_name}.")
            else:
                unsure.send_again(profile, found[0])
                typer.echo(f"{found[0].case.broker_name} can be sent it again.")
            return
    if not found:
        typer.echo("No email is in doubt.")
    for item in found:
        typer.echo(f"{item.case.broker_name}: {item.what} may or may not have gone.")
        typer.echo(f"  stealth unsure {item.case.broker_id} --went   (or --again)")


@app.command("cycle")
@guarded
def cycle_command(live: LiveOption = False, profile_id: ProfileOption = None) -> None:
    """Do everything due: replies, follow-ups, new and repeat requests. For scheduling."""
    brokers = _brokers()
    with _profile(profile_id) as profile:
        if not live:
            preview = cycle.preview_cycle(profile, brokers)
            _print_preview(preview.send, profile)
            typer.echo(f"{len(preview.complaints)} formal complaints are due.")
            _print_complaints_waiting(
                cycle.complaints_awaiting_approval(profile) if preview.complaints_waiting else []
            )
            typer.echo("Nothing was sent. Add --live to send for real.")
            return
        transport, mailbox = open_mail(profile)
        report = cycle.run_cycle(profile, brokers, transport, mailbox)
        to_approve = (
            cycle.complaints_awaiting_approval(profile) if report.complaints_waiting else []
        )
    typer.echo(f"Replies: {len(report.inbox.replies)}  Bounces: {len(report.inbox.bounces)}")
    typer.echo(f"Complaints sent: {len(report.complaints)}  ICO-ready: {len(report.ico_ready)}")
    typer.echo(f"Requests sent: {len(report.send.sent)}  Repeats due: {len(report.resends)}")
    if report.send.held_back or report.complaints_held:
        waiting = report.send.held_back + report.complaints_held
        typer.echo(f"{waiting} held back by your daily limit, for later runs.")
    if report.needs_you:
        typer.secho(f"Needs you: {', '.join(report.needs_you)}", fg=typer.colors.YELLOW)
    for line in report.warnings():
        typer.secho(line, fg=typer.colors.YELLOW)
    _print_complaints_waiting(to_approve)


def _print_complaints_waiting(cases: list[Case]) -> None:
    """Complaints for missed deadlines that wait for the person's OK, and how to give it."""
    if not cases:
        return
    names = ", ".join(c.broker_name for c in cases)
    typer.secho(f"Deadline passed, complaint waiting for your OK: {names}", fg="yellow")
    typer.echo("Send each one when you're happy to:")
    for case in cases:
        typer.echo(f"  stealth complain {case.broker_id}")


@app.command()
@guarded
def forms(
    done: Annotated[str | None, typer.Option(help="Broker id whose form you've sent.")] = None,
    on: Annotated[
        str | None,
        typer.Option(help="With --done: the day you sent it (YYYY-MM-DD), if not today."),
    ] = None,
    note: NoteOption = "",
    profile_id: ProfileOption = None,
) -> None:
    """List companies that need a web form, and record when you've done one."""
    sent_on = date.fromisoformat(_iso_date(on)) if on else None
    if sent_on and not done:
        raise StealthError("--on goes with --done, to say when you sent that company's form.")
    brokers = _brokers()
    with _profile(profile_id) as profile:
        if done:
            if not any(c.broker_id == done for c in all_cases(profile.conn)):
                # Stealth opens cases as it sends, so a form done first has none yet.
                narrowed = _only(brokers, done, profile)
                if narrowed[done].method != "form":
                    raise StealthError(f"{narrowed[done].name} is written to by email, not a form.")
                engine.open_cases(profile, narrowed)  # this company only; sends nothing
            case = engine.form_done(profile, done, on=sent_on)
            engine.add_note(profile, case, note)
            typer.echo(f"{case.broker_name}: clock started, reply due {case.deadline_on}.")
            return
        jurisdiction = engine.jurisdiction_of(profile)
        started = {c.broker_id for c in all_cases(profile.conn)}
        waiting = {c.broker_id for c in all_cases(profile.conn) if c.status is Status.AWAITING_FORM}
        chosen = select_brokers(brokers, jurisdiction, profile.settings())
    rows = [
        s.broker
        for s in chosen
        if s.broker.method == "form" and (s.broker.id in waiting or s.broker.id not in started)
    ]
    if not rows:
        typer.echo("No web forms waiting.")
    for broker in rows:
        typer.echo(f"{broker.id}: {broker.name}\n  {broker.form_url}")
        if broker.notes:
            typer.echo(f"  {broker.notes}")


STATUS_COLUMNS = ("broker", "status", "sent", "deadline", "next_action", "reference")


def _status_rows(profile: Profile) -> list[tuple[Any, ...]]:
    return [
        (
            c.broker_name,
            c.status.value,
            c.last_request_on or "",
            c.reply_by or "",
            c.next_action_on or "",
            c.ref,
        )
        for c in all_cases(profile.conn)
    ]


@app.command()
@guarded
def status(
    as_csv: Annotated[bool, typer.Option("--csv", help="Output CSV.")] = False,
    profile_id: ProfileOption = None,
) -> None:
    """Show every case."""
    brokers = _brokers()
    with _profile(profile_id) as profile:
        rows = _status_rows(profile)
        numbers = counts(brokers, engine.jurisdiction_of(profile))
    if as_csv:
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(STATUS_COLUMNS)
        writer.writerows(rows)
        return
    typer.echo(
        f"Broker list: {numbers['default']} companies by default for you "
        f"({numbers['default_email']} email, {numbers['default_form']} form), "
        f"{numbers['optional']} more optional."
    )
    tally: dict[str, int] = {}
    for row in rows:
        tally[str(row[1])] = tally.get(str(row[1]), 0) + 1
    typer.echo("  ".join(f"{k}: {v}" for k, v in sorted(tally.items())) or "No cases yet.")
    for row in rows:
        typer.echo(f"{row[0]:<40.40} {row[1]:<15} sent {row[2]!s:<11} due {row[3]}")


@app.command("checklist")
@guarded
def checklist_command(
    done: Annotated[str | None, typer.Option(help="Step id to mark as done.")] = None,
    profile_id: ProfileOption = None,
) -> None:
    """UK steps only you can do."""
    with _profile(profile_id) as profile:
        finished = set(profile.settings().checklist_done)
        if done:
            if done not in {s.id for s in checklist.UK_STEPS}:
                raise StealthError(f"There's no checklist step called {done}.")
            finished.add(done)
            profile.save_settings(checklist_done=sorted(finished))
    for step in checklist.UK_STEPS:
        mark = "x" if step.id in finished else " "
        typer.echo(f"[{mark}] {step.title} ({step.id})\n    {step.why}\n    {step.url}")


recovery_app = typer.Typer(help="Your recovery code: the way back in, and into your backups.")
app.add_typer(recovery_app, name="recovery")


@recovery_app.command("rotate")
@guarded
def recovery_rotate(
    yes: Annotated[bool, typer.Option("--yes", help="Skip the confirmation.")] = False,
    profile_id: ProfileOption = None,
) -> None:
    """Make a new recovery code (and database key), so the old code opens nothing any more.

    Use it if someone may have seen your code. On Google sign-in, your old backups are deleted
    and a fresh one is made, because each backup opens with the code from when it was made.
    """
    from stealth.mail.factory import open_drive

    store = _store()
    pid = profile_id or store.active_id()
    typer.echo("This makes a new recovery code and re-encrypts your profile under a new key.")
    typer.echo("Your old code will stop working, here and for your backups.")
    if not yes and not typer.confirm("Make a new recovery code now?", default=False):
        raise typer.Abort
    code = store.rotate_recovery(pid)
    typer.secho(f"\nYour new recovery code: {code}", bold=True)
    typer.echo(
        "Write it down or save it in your password manager now. Stealth can't show it again."
    )

    # The new code is on the screen. Whatever goes wrong from here, the person is told what is
    # left to do: an old backup that outlives this still opens with the old code.
    try:
        with store.open(pid) as profile:
            if not backup.can_back_up(profile):
                return
            deleted = backup.replace_all(profile, open_drive(profile))
    except Exception as exc:
        expected = isinstance(exc, StealthError)
        reason = exc.message if isinstance(exc, StealthError) else "something unexpected happened"
        typer.secho(
            f"\nCouldn't replace your Google Drive backups: {reason}", fg=typer.colors.YELLOW
        )
        typer.echo(
            "If you keep backups in Google Drive, the old ones are still there. Old backups "
            "still open with the old code (but not anything newer). Run "
            "`stealth recovery rotate` again when you're online to remove them."
        )
        if expected:
            return
        raise  # reported as any unexpected error is, and written to the log
    typer.echo(f"\nDeleted {deleted} old backup(s) from Google Drive and made a fresh one.")


@app.command()
@guarded
def recover(profile_id: str, code: str) -> None:
    """Restore a profile on this computer using its recovery code."""
    store = _store()
    store.restore_key(profile_id, code)
    store.set_active(profile_id)
    typer.echo("Restored.")


def _gmail(profile: Profile) -> gmail_api.GmailApiMailbox:
    _transport, mailbox = open_mail(profile)
    if not isinstance(mailbox, gmail_api.GmailApiMailbox):
        raise StealthError(
            "Rebuilding from Gmail needs Google sign-in.",
            hint="Run `stealth google` to sign in with Google, then try again.",
        )
    return mailbox


def _print_rebuild(report: rebuild_mod.Report, *, live: bool) -> None:
    verb = "Recreated" if live else "Would recreate"
    typer.secho(f"{verb} {len(report.cases)} cases.", bold=True)
    tally: dict[str, int] = {}
    for item in report.cases:
        tally[item.status] = tally.get(item.status, 0) + 1
    if tally:
        typer.echo("  " + "  ".join(f"{k}: {v}" for k, v in sorted(tally.items())))
    for item in sorted(report.cases, key=lambda c: c.first_sent):
        letters = f"{item.requests} letter{'s' if item.requests != 1 else ''}"
        if item.complaints:
            letters += f", {item.complaints} complaint{'s' if item.complaints != 1 else ''}"
        if item.follow_ups:
            letters += f", {item.follow_ups} follow-up{'s' if item.follow_ups != 1 else ''}"
        due = f" due {item.deadline}" if item.deadline else ""
        nxt = f" next {item.next_action}" if item.next_action else ""
        typer.echo(
            f"  {item.company:<34.34} {item.ref}  first sent {item.first_sent}  {letters}, "
            f"{item.replies} repl{'y' if item.replies == 1 else 'ies'} -> {item.status}{due}{nxt}"
        )
    typer.echo(
        f"Replies read: {report.replies_read}. Mail from those companies not tied to a letter: "
        f"{report.replies_unmatched}."
    )
    if report.unmatched:
        typer.secho(
            f"{len(report.unmatched)} references aren't in the broker list (usually companies you "
            "added yourself), so they're left out. Add those companies again to write to them:",
            fg=typer.colors.YELLOW,
        )
        for planned in report.unmatched:
            domain = planned.to.rsplit("@", 1)[-1]
            typer.echo(
                f"  {planned.ref}  to someone at {domain}, first sent {planned.first_sent.date()}"
            )
    if report.to_self:
        typer.echo(f"Left out {report.to_self} test letters to your own address.")
    if report.already:
        typer.echo(f"Already written to on this profile, left alone: {', '.join(report.already)}")
    for step in report.skipped_steps:
        typer.secho(f"  Didn't fit the history, left out: {step}", fg=typer.colors.YELLOW)


@app.command("reread")
@guarded
def reread_command(
    live: Annotated[bool, typer.Option("--live", help="Save the changes.")] = False,
    profile_id: ProfileOption = None,
) -> None:
    """Read stored replies again with Stealth's newer rules. Sends nothing.

    That is the replies waiting for you, and any reply Stealth filed by itself as an
    acknowledgement and hasn't written about since.

    Without --live, it only lists what would change.
    """
    from stealth.inbox import reread as reread_mod

    with _profile(profile_id) as profile:
        report = reread_mod.reread(profile, live=live)
    typer.echo(f"Read again: {report.read} replies.")
    if not report.changes:
        typer.echo("Nothing would change." if not live else "Nothing changed.")
        return
    moves: dict[tuple[str, str], int] = {}
    for change in report.changes:
        key = (change.before.value, change.after.value)
        moves[key] = moves.get(key, 0) + 1
    for (before, after), count in sorted(moves.items()):
        typer.echo(f"  {before} -> {after}: {count}")
    for change in report.changes:
        typer.echo(
            f"  {change.case.broker_name}: {change.before.value} -> {change.after.value} "
            f"({change.reading})"
        )
    if not live:
        typer.echo("Nothing was changed. Add --live to save these.")


@app.command("rebuild")
@guarded
def rebuild_command(live: LiveOption = False, profile_id: ProfileOption = None) -> None:
    """Recreate lost cases from the Stealth letters in your Gmail. Preview first; --live to save.

    Reads your mailbox only. Nothing is sent.
    """
    brokers = _brokers()
    with _profile(profile_id) as profile:
        from stealth.custom import store as custom

        brokers = custom.with_custom(profile, brokers)
        mailbox = _gmail(profile)
        typer.echo("Reading the Stealth letters in your Gmail. This can take a few minutes...")
        if not live:
            report = rebuild_mod.preview(profile, mailbox, brokers)
            _print_rebuild(report, live=False)
            typer.echo("Nothing was changed. Add --live to recreate these cases for real.")
            return
        report = rebuild_mod.rebuild(profile, mailbox, brokers)
    _print_rebuild(report, live=True)
    if report.cases:
        typer.secho(
            "Autopilot is paused so you can check these first. "
            "Turn it back on with `stealth autopilot on`.",
            fg=typer.colors.YELLOW,
        )


@app.command("backup")
@guarded
def backup_command(profile_id: ProfileOption = None) -> None:
    """Back up this profile, encrypted, to your Google Drive now. The app does it weekly."""
    from stealth.mail.factory import open_drive

    with _profile(profile_id) as profile:
        stored = backup.back_up(profile, open_drive(profile))
    typer.echo(f"Backed up ({stored.size // 1024 + 1} KB) to Stealth's own folder in your Drive.")
    typer.echo("To restore it on another computer: `stealth restore`, with your recovery code.")


@app.command()
@guarded
def restore() -> None:
    """Put a profile back from its Google Drive backup, using your recovery code."""
    from stealth.mail.google_drive import Drive

    address, token = _google_sign_in()
    client = google_oauth.client()
    assert client is not None  # _google_sign_in checked
    drive = Drive(gmail_api.GmailSession(client, token))
    found = backup.newest_per_profile(drive)
    if not found:
        raise StealthError(
            f"There are no Stealth backups in the Google Drive of {address}.",
            hint="Backups are made weekly by the desktop app, or with `stealth backup`.",
        )
    for number, item in enumerate(found, 1):
        when = item.file.created.astimezone().strftime("%Y-%m-%d %H:%M")
        typer.echo(f"  {number}. Profile {item.profile_id}, backed up {when}")
    choice = typer.prompt("Which one", default=1, type=int) if len(found) > 1 else 1
    if not 1 <= choice <= len(found):
        raise StealthError("Choose one of the numbers listed.")
    data = drive.download(found[choice - 1].file.id)
    code = str(typer.prompt("Your recovery code", hide_input=True))
    store = _store()
    restored = backup.open_backup(store, data, code)
    with store.open(restored) as profile:
        previous = profile.mail_account()
        own = previous.is_own_mailbox if previous else True
        profile.save_mail_account(google_account(address, is_own_mailbox=own), password=token)
    typer.secho(f"Restored profile {restored}, signed in as {address}.", fg=typer.colors.GREEN)


@app.command()
@guarded
def demo() -> None:
    """Run a full fake cycle against a local test mail server. No real emails."""
    result = run_demo(typer.echo)
    typer.secho("\nDemo finished. Nothing left this computer.", fg=typer.colors.GREEN)
    for broker_id, state in sorted(result.statuses.items()):
        typer.echo(f"  {broker_id:<20} {state}")


@app.command()
@guarded
def brokers(country: str = "GB") -> None:
    """Show how many companies Stealth knows about."""
    numbers = counts(_brokers(), for_country(country))
    typer.echo(f"Total in the list:      {numbers['total']}")
    typer.echo(f"Written to by default:  {numbers['default']}")
    typer.echo(f"  by email:             {numbers['default_email']}")
    typer.echo(f"  by web form:          {numbers['default_form']}")
    typer.echo(f"Optional (opt-in):      {numbers['optional']}")


def run() -> None:
    app()
