"""Needs you, as a to-do list anyone can follow.

Each thing waiting on the person becomes one `Task`: a plain sentence saying what to do, how
long it takes, and one main button. Tasks fall into three groups:

- **Quick clicks**: a minute each. Confirm what a reply says, open a confirmation link, check a
  form Stealth filled in, send a complaint that's already written.
- **Needs a decision**: only the person can judge. A request for ID, a reply Stealth couldn't
  read, a refusal, a form that asks for something Stealth won't give.
- **Optional**: nothing is lost by leaving these. A site that probably doesn't list the person,
  an address that stopped working with no replacement on the company's website, an email that
  came after a company had already deleted the data.

The technical detail (the status, Stealth's reading, the sentence that decided it) stays
behind "Why am I seeing this?".
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote, urlsplit

from stealth import addresses, autopilot, relevance, senders
from stealth.cases import waiting
from stealth.cases.state import Case, Status, get_case
from stealth.custom import store as custom
from stealth.db import events
from stealth.forms import flow
from stealth.inbox import classifier, responses, sender, stuck, verify
from stealth.profiles.store import Profile
from stealth.registry.loader import Broker, load_registry
from stealth.scan import results
from stealth_app import snapshot, views

QUICK, DECISION, OPTIONAL = "quick", "decision", "optional"
GROUPS: dict[str, tuple[str, str]] = {
    QUICK: ("Quick clicks", "Stealth has done the work and needs your OK."),
    DECISION: ("Needs a decision", "Only you can judge these."),
    OPTIONAL: ("Optional", "Nothing is lost if you leave these."),
}


@dataclass(frozen=True)
class Task:
    key: str  # stable for this task, for links and the one-by-one mode
    company: str
    group: str
    text: str  # what to do, in one sentence
    minutes: int
    button: str
    href: str  # where the main button goes...
    post: dict[str, str] = field(default_factory=dict)  # ...or the form it posts, if any
    external: bool = False  # the button opens a website in the person's browser
    why: list[str] = field(default_factory=list)  # behind "Why am I seeing this?"
    more: str = ""  # a second, quieter link: the company's page
    other: str = ""  # a second button, for the other answer to a question...
    other_post: dict[str, str] = field(default_factory=dict)  # ...what it posts...
    other_href: str = ""  # ...and where, if not to the same place

    @property
    def time(self) -> str:
        return "1 minute" if self.minutes == 1 else f"{self.minutes} minutes"


# What a confident reading means for the person, and the answer one click records.
READINGS: dict[str, tuple[str, str]] = {
    classifier.REMOVED: ("says it has deleted your data", "removed"),
    classifier.NO_DATA: ("says it holds nothing about you", "no_data"),
    classifier.CANT_IDENTIFY: ("says it can't find anyone by name or email", "cant_find"),
    classifier.EXTENDED: ("says it needs more time, which the law allows", "extended"),
    classifier.REFUSED: ("has refused", "refused"),
}

Skip = Callable[[Case], str | None]


def _case_url(case: Case) -> str:
    return f"/cases/{quote(case.broker_id)}"


# Held back in this version, for everyone: a button that opens a link from an email. As
# written it could offer the link from a forged email (one that arrives while a real reply
# is waiting to be read, for one), so it waits for the safety review with the other
# held-back features. Nothing in the app sets this. With it off, no link from an email is
# ever on a button: the person reads the reply and decides.
LINK_BUTTON = False


def _history(profile: Profile, case: Case) -> list[dict[str, Any]]:
    """`events.for_case`, read at once for every company whose task turns on them."""
    snap = snapshot.of(profile)
    found = snap.mail.events.get(case.id)
    return events.for_case(snap.conn, case.id) if found is None else found


def _link_left(profile: Profile, case: Case, reading: responses.Reading | None) -> str | None:
    """The confirmation link Autopilot left for the person, if that's the latest word on the
    case. It comes from the reply itself (the audit trail keeps no link, since links carry
    tokens), and only when there is exactly one candidate, over HTTPS."""
    if not LINK_BUTTON or reading is None:
        return None
    for event in reversed(_history(profile, case)):
        if event["type"] == "verify_skipped":
            break
        if event["type"] in ("reply_received", "status_changed", "autopilot"):
            return None
    else:
        return None
    domains = {case.broker_domain.lower()} if case.broker_domain else set()
    try:
        links = verify._candidates(reading.urls, domains, confident=True)
    except ValueError:
        return None
    if len(links) != 1:
        return None
    parts = urlsplit(links[0])
    return links[0] if parts.scheme == "https" and parts.hostname else None


def _confirm_form(profile: Profile, case: Case, latest: responses.Reading, why: list[str]) -> Task:
    """The web-form task once a "click to confirm" email is waiting. It never carries its link."""
    name = case.broker_name
    if latest.origin.trusted:
        text = f"{name} emailed you a link to confirm its web form. Read the email and decide."
    elif latest.origin.sender == sender.CONFIRMED:
        text = f"{name} emailed you a link to confirm its web form. Read it before you use it."
    else:
        text = (
            f"An email that says it's from {name} asks you to confirm its web form with a link. "
            "Read it before you do anything."
        )
        why = [*why, "Stealth couldn't confirm who sent the email."]
    text = _warned(text, latest)
    why = [*why, *_link_notes(profile, case, latest)]
    return Task(
        f"form-{case.id}",
        name,
        DECISION,
        text,
        2,
        "Read the email",
        f"{_case_url(case)}/messages/{latest.message_id}",
        more=_case_url(case),
        why=why,
    )


def _warned(text: str, reading: responses.Reading | None) -> str:
    """What to do, with a warning when nothing vouches for the email it's about."""
    warning = reading.origin.warning if reading else ""
    return f"{text} {warning}" if warning else text


def _link_notes(profile: Profile, case: Case, reading: responses.Reading) -> list[str]:
    """Why Stealth left the email's link, and how to use it."""
    note, link = views.link_to_use(case, reading)
    lines = [f"{note} {link}".strip()] if note else []
    for event in reversed(_history(profile, case)):
        if event["type"] == "verify_skipped":
            return [f"Why Stealth left the link for you: {event['payload'].get('reason')}.", *lines]
        if event["type"] == "reply_received":
            break
    return lines


def _why(row: views.Row, reading: responses.Reading | None) -> list[str]:
    lines = [f"Status: {row.info.label}.", row.explanation]
    if reading is not None:
        lines.append(f"Stealth's reading of their last reply: {reading.label.lower()}.")
        if reading.quote:
            says = "The sentence that decided it" if reading.origin.counts else "The email says"
            lines.append(f"{says}: \u201c{reading.quote}\u201d")
        if not reading.origin.proven and reading.origin.sender in ("", sender.UNCHECKED):
            lines.append(
                "The email wasn't in the same conversation as your letter, so Stealth can't be "
                "sure who sent it."
            )
    return lines


def _place_of(profile: Profile, address: str) -> str:
    """Where an address is on Your details, by its place in the list: never the address itself."""
    return f"/details#email-{profile.person().emails.index(address) + 1}"


def _who(name: str, reading: responses.Reading | None) -> str:
    """Whose words these are: the company's only when something says so."""
    if reading is None or reading.origin.counts or reading.origin.sender == sender.CONFIRMED:
        return name
    return f"Someone who says they're {name}"


def _reply(profile: Profile, row: views.Row) -> Task:
    mail = snapshot.of(profile).mail
    reading = responses.reading_to_show(profile, row.case, mail)
    task = _about(profile, row, reading)
    link = responses.link_to_confirm(profile, row.case, mail)
    if link and reading and reading.kind != classifier.VERIFY_LINK:
        also = "An earlier email of theirs asks you to click a link, and is waiting too."
        task = replace(task, why=[*task.why, also])
    if reading is None:
        return task
    notes = (
        _link_notes(profile, row.case, reading) if reading.kind == classifier.VERIFY_LINK else []
    )
    return replace(task, text=_warned(task.text, reading), why=[*task.why, *notes])


def _about(profile: Profile, row: views.Row, reading: responses.Reading | None) -> Task:
    case, name = row.case, row.case.broker_name
    mail = snapshot.of(profile).mail
    who = _who(name, reading)
    why = _why(row, reading)
    link = _link_left(profile, case, reading)
    if link:
        host = urlsplit(link).hostname or "their website"
        return Task(
            f"link-{case.id}",
            name,
            QUICK,
            f"{name} emailed you a link. Click it to finish.",
            1,
            "Open the link",
            link,
            external=True,
            more=_case_url(case),
            why=[*why, f"The link goes to {host}. Stealth didn't open it by itself."],
        )
    if reading and reading.kind == classifier.SENDER_ONLY and reading.confident:
        # Never "holds nothing": they looked for one address only. With no other address in
        # the person's details there is nothing to write from, so it is theirs to decide.
        return Task(
            f"sender-{case.id}",
            name,
            DECISION,
            f"{who} only searched the address your letter came from. If you use other "
            "email addresses, add them to Your details so Stealth can ask about those too.",
            3,
            "Add an address",
            "/details#add-email",
            more=_case_url(case),
            why=why,
        )
    if reading and reading.only_marketing:
        return Task(
            f"read-{case.id}",
            name,
            DECISION,
            f"{who} only says it has stopped marketing emails. Read it and say what happened."
            if reading.marketing_only
            else f"{who} says it has stopped marketing emails. Read it and say what happened.",
            2,
            "Read the reply",
            _case_url(case),
            why=why,
        )
    if reading and reading.kind in READINGS and reading.kind != classifier.REFUSED:
        says, outcome = READINGS[reading.kind]
        allowed = {value for value, _label in views.outcomes_for(case)}
        # Nor to one from an address mail systems write from: it may be about something else.
        sure = (reading.confident or reading.kind == classifier.REMOVED) and not reading.notice
        # One click is too easy an answer to an email that may not be from them.
        if outcome in allowed and sure and reading.origin.counts:
            return Task(
                f"confirm-{case.id}",
                name,
                QUICK,
                f"{name} {says}. Check that's right.",
                1,
                "Yes, that's right",
                f"{_case_url(case)}/outcome",
                {
                    "outcome": outcome,
                    "about": responses.question(profile, case, snapshot.of(profile).mail),
                },
                more=_case_url(case),
                why=why,
            )
    if reading and reading.kind == classifier.SUPPRESSED:
        return Task(
            f"read-{case.id}",
            name,
            DECISION,
            f"{who} says your data is suppressed, which isn't the same as deleted. Read it and "
            "say what happened.",
            2,
            "Read the reply",
            _case_url(case),
            why=why,
        )
    if reading and reading.kind == classifier.ID_REQUESTED:
        return _identity(row, reading)
    if reading and reading.kind == classifier.FORM_REQUIRED:
        return Task(
            f"form-{case.id}",
            name,
            DECISION,
            f"{who} wants you to use a web form instead of email."
            if who != name
            else f"{name} wants you to use its web form instead of email.",
            5,
            "See what they said",
            _case_url(case),
            why=why,
        )
    if reading and reading.kind == classifier.REFUSED:
        return Task(
            f"refused-{case.id}",
            name,
            DECISION,
            f"{who} has refused. Decide whether to complain.",
            3,
            "Read their reply",
            _case_url(case),
            why=why,
        )
    if responses.message_to_read(profile, case, mail) is None:
        # Nothing arrived: it is here for another reason (a missed deadline with no address
        # to chase, say), so don't send the person looking for a reply.
        silent = waiting.silent(profile.conn, case, mail)
        return Task(
            f"stuck-{case.id}",
            name,
            DECISION,
            f"{name} hasn't answered in time."
            if silent
            else f"{name} needs you: {row.explanation[0].lower()}{row.explanation[1:]}",
            3,
            "See what to do",
            _case_url(case),
            why=why,
        )
    if reading and reading.unreadable:
        text = f"{who} replied, but Stealth couldn't read the email."
    elif reading and reading.kind != classifier.UNKNOWN:
        text = f"{who} replied. Stealth's reading: {reading.label.lower()}"
        text += "." if reading.confident else ", but it isn't sure."
    else:
        text = f"{who} replied and Stealth couldn't tell what it means."
    return Task(
        f"read-{case.id}",
        name,
        DECISION,
        f"{text} Read it and say what happened.",
        2,
        "Read the reply",
        _case_url(case),
        why=why,
    )


def _identity(row: views.Row, reading: responses.Reading | None) -> Task:
    case, name = row.case, row.case.broker_name
    if reading and reading.kind == classifier.INFO_REQUESTED:
        wants, decide = "more details", "See what it asked for."
    elif reading and reading.documents:
        wants, decide = "a copy of your ID or another document", "Decide whether to send it."
    else:
        wants, decide = "proof of who you are", "Decide whether to send it."
    return Task(
        f"id-{case.id}",
        name,
        DECISION,
        f"{_who(name, reading)} wants {wants} before it acts. {decide}",
        5,
        "See what they asked for",
        _case_url(case),
        why=_why(row, reading),
    )


def _for_row(
    profile: Profile, row: views.Row, unlikely: Skip | None, forms: set[int]
) -> Task | None:
    """None when it turns out that nothing waits on the person."""
    case, name, status = row.case, row.case.broker_name, row.case.status
    plain = [f"Status: {row.info.label}.", row.explanation]
    if row.info is views.MAY_NOT_HAVE_ARRIVED:
        snap = snapshot.of(profile)
        asked = waiting.unsure_bounce(snap.conn, case, snap.mail)
        about = {"about": waiting.bounce_question(profile.id, asked)}
        return Task(
            f"arrived-{case.id}",
            name,
            DECISION,
            f"An email says your letter to {name} didn't arrive, but Stealth couldn't match it "
            "to your letter. Is that right?",
            1,
            "Yes, it bounced",
            f"{_case_url(case)}/bounce",
            {"bounced": "yes", **about},
            why=plain,
            more=_case_url(case),
            other="No, ignore it",
            other_post={"bounced": "no", **about},
        )
    if row.info is views.COMPLAINT_WAITING:
        return Task(
            f"late-{case.id}",
            name,
            QUICK,
            f"{name} missed its deadline. Send the complaint Stealth has written.",
            1,
            "Read and send",
            _case_url(case),
            why=plain,
        )
    if status is Status.AWAITING_FORM:
        link = responses.link_to_confirm(profile, case, snapshot.of(profile).mail)
        if link:
            return _confirm_form(profile, case, link, plain)
        if flow.may_have_gone(profile, case, _history(profile, case)):
            url = f"/forms/{quote(case.broker_id)}"
            return Task(
                f"form-{case.id}",
                name,
                DECISION,
                f"Your form to {name} may have gone. Check for an email from them.",
                2,
                "It went",
                url + "/went",
                post={"answer": "went"},
                other="It didn't go",
                other_post={"answer": "not-gone"},
                other_href=url + "/not-gone",
                why=[
                    "The form was being sent, and the page didn't clearly say it had arrived.",
                    "Stealth won't fill it in again unless you say it didn't go.",
                ],
                more=_case_url(case),
            )
        reason = unlikely(case) if unlikely else None
        if reason:
            return Task(
                f"unlikely-{case.id}",
                name,
                OPTIONAL,
                f"{name} is unlikely to have you. Nothing to do.",
                5,
                "Do it anyway",
                _case_url(case),
                why=[reason, *plain],
            )
        if case.id in forms:
            url, history = f"/forms/{quote(case.broker_id)}", _history(profile, case)
            if flow.goes_by_itself(profile, case, history):
                return None
            trouble = flow.trouble(profile, case, history)
            if trouble:
                return Task(
                    f"form-{case.id}",
                    name,
                    DECISION,
                    f"{name}'s form needs you: {trouble}",
                    5,
                    "Open the form",
                    url,
                    why=plain,
                )
            return Task(
                f"form-{case.id}",
                name,
                QUICK,
                f"Stealth can fill in {name}'s form for you. Check it and send.",
                1,
                "Fill in the form",
                url + "/fill",
                post={"fill": "yes"},
                why=plain,
            )
        return Task(
            f"form-{case.id}",
            name,
            DECISION,
            f"{name} only takes requests through its web form. Fill it in, then tell Stealth.",
            5,
            "Open the form",
            _case_url(case),
            why=plain,
        )
    if status in views.READS_REPLIES:
        return _reply(profile, row)
    if status is Status.ID_REQUESTED:
        reading = responses.reading_to_show(profile, case, snapshot.of(profile).mail)
        task = _identity(row, reading)
        return replace(task, text=_warned(task.text, reading))
    if status is Status.BOUNCED:
        return Task(
            f"bounced-{case.id}",
            name,
            OPTIONAL,
            f"{name}'s email address stopped working. {_another_address(profile, case)}",
            3,
            "See the details",
            _case_url(case),
            why=plain,
        )
    if status is Status.ICO_READY:
        return Task(
            f"ico-{case.id}",
            name,
            DECISION,
            f"{name} didn't put it right. You can now complain to the ICO.",
            10,
            "See how",
            _case_url(case),
            why=plain,
        )
    if status is Status.REFUSED:
        return Task(
            f"refused-{case.id}",
            name,
            DECISION,
            f"{name} has refused. Decide whether to complain.",
            3,
            "Read their reply",
            _case_url(case),
            why=plain,
        )
    return Task(
        f"case-{case.id}",
        name,
        DECISION,
        f"{name}: {row.explanation}",
        2,
        "Open",
        _case_url(case),
        why=plain,
    )


def _another_address(profile: Profile, case: Case) -> str:
    """What is being done about an address that stopped working. Only on Autopilot does Stealth
    look for another by itself, once."""
    looked = addresses.looked_for(profile, case, _history(profile, case))
    if looked == addresses.FAILED:
        return "Stealth couldn't look for another. You can look on its website yourself."
    if looked is not None:
        return "Stealth found no other it can be sure of. There's nothing you need to do."
    if autopilot.is_on(profile.settings()):
        return "Stealth looks on its website for another. There's nothing you need to do."
    return "Look on its website for another, or turn on Autopilot and Stealth will look for you."


def _later(case: Case, message_id: int, reading: responses.Reading | None) -> Task:
    """An email from a company that nothing was waiting for. It moves nothing by itself."""
    name = case.broker_name
    who = _who(name, reading)
    unread = " Stealth couldn't read the email." if reading and reading.unreadable else ""
    why = [f"Status: {views.plain_info(case.status, by_form=case.method == 'form').label}."]
    if reading and reading.kind != classifier.UNKNOWN and not reading.unreadable:
        why.append(f"Stealth's reading of the email: {reading.label.lower()}.")
    if case.status is Status.BOUNCED:
        return Task(
            f"read-{case.id}",
            name,
            DECISION,
            _warned(
                f"{who} wrote to you after your letter bounced.{unread} Read it and say what "
                "happened.",
                reading,
            ),
            2,
            "Read the reply",
            _case_url(case),
            why=why,
        )
    text = (
        f"{who} wrote again after this was settled."
        if case.status in SETTLED
        else f"{who} wrote to you."
    )
    return Task(
        f"later-{case.id}",
        name,
        OPTIONAL,
        _warned(f"{text}{unread}", reading),
        1,
        "Read the email",
        f"{_case_url(case)}/read",
        post={"message": str(message_id)},
        more=_case_url(case),
        why=[*why, "Nothing has changed because of it."],
    )


def _not_found(row: views.Row) -> Task:
    """A company that knows people by a device ID only. There is nothing the person has to do."""
    case, name = row.case, row.case.broker_name
    return Task(
        f"unfound-{case.id}",
        name,
        OPTIONAL,
        f"{name} can't find you without a device ID. Nothing to do.",
        2,
        "See the details",
        _case_url(case),
        why=[row.explanation, "It isn't a refusal, so Stealth never complains because of it."],
    )


def _recorded_as_nothing(profile: snapshot.Snapshot, row: views.Row) -> Task:
    """What up to 0.5.3 called "held nothing". Only the person changes what is recorded."""
    case, name = row.case, row.case.broker_name
    return Task(
        f"unfound-{case.id}",
        name,
        OPTIONAL,
        f"{name} is down as holding nothing, but only said it can't find you without a device ID.",
        1,
        "Correct it",
        f"{_case_url(case)}/outcome",
        {"outcome": "cant_find", "about": responses.question(profile, case, profile.mail)},
        more=_case_url(case),
        why=[
            "Earlier versions of Stealth recorded this reply as holding nothing.",
            "If you correct it, Stealth stops asking them again, as they would say the same.",
        ],
    )


def _waiting_for_them(case: Case) -> bool:
    return case.status in (Status.SENT, Status.EXTENDED, Status.COMPLAINT_SENT)


def _case(snap: snapshot.Snapshot, case_id: int) -> Case:
    """`get_case`, from the companies the page has read if it is among them."""
    return next((c for c in snap.cases if c.id == case_id), None) or get_case(snap.conn, case_id)


def _look_at(mail: stuck.ToLookAt, case: Case | None) -> Task:
    """Emails that couldn't be fetched or kept, however often Stealth tried."""
    n = len(mail.ids)
    why = [
        f"Stealth tried on {stuck.TRIES} different days. It tries again at each check, and this "
        "goes away if it can read the email."
    ]
    if n > 1:
        shown = [f"One {known}." for known in mail.each[:10]]
        why += [*shown, *([f"And {n - len(shown)} more."] if n > len(shown) else [])]
    if case is not None:
        why.append(
            f"Until you have looked, Stealth won't chase {case.broker_name} or complain to it. "
            "If it's a reply, say on the company's page what they told you."
        )
    return Task(
        f"look-{mail.ids[0]}",
        case.broker_name if case else "Your mailbox",
        DECISION,
        mail.said(case.broker_name if case else ""),
        3,
        "I've looked" if n == 1 else "I've looked at them",
        "/needs/looked",
        post={"emails": " ".join(map(str, mail.ids))},
        more=_case_url(case) if case else "",
        why=why,
    )


SETTLED = (Status.REMOVED, Status.NO_DATA, Status.CANT_FIND, Status.ESCALATED, Status.SKIPPED)


def build(
    profile: Profile,
    groups: dict[str, list[views.Row]] | None = None,
    *,
    unlikely: Skip | None = None,
    brokers: flow.Brokers | None = None,
) -> list[Task]:
    """Everything waiting on the person, quickest first."""
    profile = snapshot.of(profile)
    groups = views.grouped(views.rows(profile)) if groups is None else groups
    found: list[Task] = []
    drafts = len(groups["approve"])
    if drafts:
        found.append(
            Task(
                "approve",
                "Letters",
                QUICK,
                f"{drafts} letter{'' if drafts == 1 else 's'} Stealth has written "
                f"{'is' if drafts == 1 else 'are'} waiting for your OK.",
                1 if drafts < 6 else 3,
                "Read and approve",
                "/approve",
                why=["Nothing is sent to these companies until you approve it."],
            )
        )
    for company in custom.held_for_you(profile):
        found.append(
            Task(
                f"held-{company.id}",
                company.name,
                DECISION,
                f"Stealth didn't write to {company.name} by itself. Check the address it found.",
                2,
                "Check it",
                f"/companies/add/{quote(str(company.id))}",
                why=[f"Not sent automatically: {company.auto_reason}"],
            )
        )
    waits_later = waiting.later_replies(profile.conn)
    forms = (
        {c.id for c in flow.waiting(profile, brokers if brokers is not None else load_registry())}
        if flow.mode(profile.settings()) != "off"
        else set()
    )
    handled = set()
    for mail in stuck.to_look_at(profile):
        about = _case(profile, mail.case_id) if mail.case_id is not None else None
        found.append(_look_at(mail, about))
        if about is not None and _waiting_for_them(about):
            handled.add(about.id)  # a complaint, say, would be about a silence that isn't one
    for email in profile.unsure:
        handled.add(email.case.id)
        name = email.case.broker_name
        found.append(
            Task(
                f"unsure-{email.case.id}",
                name,
                DECISION,
                f"Sending stopped partway for {name}, so the email may or may not have gone. "
                "Say what happened.",
                1,
                "Open",
                _case_url(email.case),
                why=[f"It was {email.what}. Stealth won't send it again by itself."],
            )
        )
    for item in senders.wanted(profile, profile.cases, profile.replies):
        case = item.case
        if item.missing:
            action = (
                "your other address, connect that mailbox so Stealth can write from it."
                if len(item.missing) == 1
                else "your other addresses, connect those mailboxes so Stealth can write from them."
            )
            found.append(
                Task(
                    f"sender-{case.id}",
                    case.broker_name,
                    DECISION,
                    f"{case.broker_name} only searched the address your letter came from. To cover "
                    + action,
                    5,
                    "Connect it",
                    _place_of(profile, item.missing[0]),
                    why=[classifier.LABELS[classifier.SENDER_ONLY] + "."],
                )
            )
        if item.missing or autopilot.is_on(profile.settings()):
            handled.add(case.id)
    readings = (
        responses.readings_of_messages(profile, [w.message_id for w in waits_later.values()])
        if waits_later
        else {}
    )
    for case_id, wrote in waits_later.items():
        case = _case(profile, case_id)
        found.append(_later(case, wrote.message_id, readings.get(wrote.message_id)))
        if case.status is Status.BOUNCED:
            handled.add(case_id)
    for key in ("you", "problem"):
        found += [
            task
            for row in groups[key]
            if row.case.id not in handled and (task := _for_row(profile, row, unlikely, forms))
        ]
    found += [
        _not_found(row)
        for row in groups["done"]
        if row.case.status is Status.CANT_FIND and row.case.id not in waits_later
    ]
    found += [
        _recorded_as_nothing(profile, row)
        for row in groups["done"]
        if row.case.id not in waits_later and views.only_by_device(profile, row.case)
    ]
    order = list(GROUPS)
    return sorted(found, key=lambda t: (order.index(t.group), t.minutes, t.company.lower()))


def for_profile(
    profile: Profile,
    groups: dict[str, list[views.Row]] | None = None,
    *,
    brokers: dict[str, Broker] | None = None,
) -> list[Task]:
    """The list as the app shows it, with every rule that moves something to Optional.

    Pass the workspace's broker list: reading and checking it afresh takes about a second.
    """
    return snapshot.of(profile).once(_for_profile, groups, brokers)


def _for_profile(
    profile: snapshot.Snapshot,
    groups: dict[str, list[views.Row]] | None,
    brokers: dict[str, Broker] | None,
) -> list[Task]:
    brokers = custom.with_custom(profile, brokers if brokers is not None else load_registry())
    decided = results.decided_by_company(profile)

    def unlikely(case: Case) -> str | None:
        broker = brokers.get(case.broker_id)
        return (relevance.reason(profile, case, broker, decided) or None) if broker else None

    return build(profile, groups, unlikely=unlikely, brokers=brokers)


def grouped(found: list[Task]) -> dict[str, list[Task]]:
    return {key: [t for t in found if t.group == key] for key in GROUPS}


def count(found: list[Task]) -> int:
    """The number beside "Needs you": optional things don't nag."""
    return sum(1 for t in found if t.group != OPTIONAL)
