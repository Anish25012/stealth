"""Make two made-up people with about three months of history, using the RELEASED version's
source (PYTHONPATH points at it). Run once, before the released Stealth is started:

    python packaging/upgrade_check/seed.py <out folder>

Both people have Autopilot on. One began three months ago, one a month ago. Every letter goes
to a mail server on this computer and nowhere else. Replies are made up here and read by the
released version's own daily check, one made-up day at a time, so the profile is exactly what
that version would have left behind.

The dates are counted back from today, so that today is the first day after the update: the
last check here was two days ago, and a deadline has passed since. For the person who began
three months ago it is the longer deadline of a company given more time, one of them after
its formal complaint; for the other it is every unanswered company's first deadline.
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import common

import stealth
from stealth import cycle
from stealth.cases import deadlines, engine
from stealth.cases.state import Status, all_cases, find_case
from stealth.core import clock
from stealth.devmail.servers import LocalImap, LocalSmtp, reply_to
from stealth.mail.smtp_imap import ImapMailbox, SmtpTransport
from stealth.profiles.models import MailAccount, Person
from stealth.registry.loader import load_registry

# What each chosen company answers, and on which made-up day (counted from the first letters).
REPLIES = {
    "ack": (
        5,
        "Thank you for your email. We have received your request and will respond "
        "within one month.",
    ),
    "id": (
        8,
        "Before we can process your request, please send us a copy of your passport or "
        "driving licence so that we can verify your identity.",
    ),
    "marketing": (9, "We have removed you from our mailing list."),
    "marketing_nothing": (
        9,
        "We have removed you from our mailing list. We do not have anything else about you.",
    ),
    "deleted": (10, "We confirm that we have deleted all of your personal data from our systems."),
    "nodata": (10, "We have searched our systems and we do not hold any personal data about you."),
    "refused": (
        12,
        "We are refusing your request because we rely on our legitimate interests "
        "to process your data.",
    ),
    "extended": (
        20,
        "Due to the complexity of your request we need to extend the time to "
        "respond by a further two months.",
    ),
}
# Given more time by the person after the formal complaint had gone, then late again today.
MORE_TIME_AFTER_COMPLAINT = "late_again"
# Answer on the first day after the update (see serve.py); silent until then.
DAY_ONE = ["d1_nothing", "d1_marketing", "d1_relay", "d1_id", "d1_deleted", "d1_ack"]
ROLES = [*REPLIES, MORE_TIME_AFTER_COMPLAINT, *DAY_ONE]


def at(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 10, tzinfo=UTC)


def first_day(today: date, jurisdiction: object, months: int) -> date:
    """The day of the first letters: the latest one whose deadline (one month on, or three
    for a company given more time) has passed today, and had not passed at the last check
    here, two days ago."""
    due = deadlines.extended_deadline if months == 3 else deadlines.response_deadline
    for back in range(25 * months, 34 * months + 1):
        start = today - timedelta(days=back)
        deadline = due(start, jurisdiction)  # type: ignore[arg-type]
        if today - timedelta(days=2) <= deadline < today:
            return start
    raise SystemExit("no start day puts the deadline just before today")


def main(out: Path) -> None:
    today = datetime.now(UTC).date()
    store = common.store()
    if store.list_ids():
        raise SystemExit(f"{store.root} already holds profiles: this needs an empty data folder")
    brokers = load_registry()
    people = []
    for name, address, home, months in common.PEOPLE:
        profile_id, _code = store.create()
        smtp, imap = LocalSmtp(), LocalImap(common.PASSWORD)
        with smtp, imap, store.open(profile_id) as profile:
            profile.save_person(
                Person(display_name=name, names=[name], emails=[address], addresses=[home])
            )
            account = MailAccount(
                provider="smtp",
                address=address,
                smtp_host="127.0.0.1",
                smtp_port=smtp.port,
                smtp_security="none",
                imap_host="127.0.0.1",
                imap_port=imap.port,
                imap_security="none",
                username=address,
            )
            profile.save_mail_account(account, password=common.PASSWORD)
            profile.save_settings(
                autopilot=True,
                autopilot_explained=True,
                send_delay_seconds=0,  # the pause between emails; no real mailbox to protect
            )
            transport = SmtpTransport(account, common.PASSWORD)
            mailbox = ImapMailbox(account, common.PASSWORD)
            start = first_day(today, engine.jurisdiction_of(profile), months)
            roles: dict[str, str] = {}
            day = start
            while day <= today - timedelta(days=2):
                clock.set_time(at(day))
                n = (day - start).days
                if n == 2:  # the first letters have gone: give the first companies their parts
                    sent = sorted(
                        c.broker_id
                        for c in all_cases(profile.conn)
                        if c.status is Status.SENT and c.contact and c.last_request_on == start
                    )
                    roles = dict(zip(ROLES, sent, strict=False))
                    if len(roles) < len(ROLES):
                        raise SystemExit(f"only {len(sent)} letters went on the first day")
                for role, (on, text) in REPLIES.items():
                    if n == on:
                        case = find_case(profile.conn, roles[role])
                        assert case.contact
                        original = next(
                            d for d in reversed(smtp.delivered) if case.contact in d.recipients
                        )
                        imap.add(reply_to(original.data, case.contact, text, day=at(day)))
                # After its formal complaint the company writes back, and the person records
                # that it has taken more time. Only where the complaint went by itself.
                late_again = None
                if roles:
                    late_again = find_case(profile.conn, roles[MORE_TIME_AFTER_COMPLAINT])
                if n == 33 and late_again and late_again.complaint_on and late_again.contact:
                    original = next(
                        d for d in reversed(smtp.delivered) if late_again.contact in d.recipients
                    )
                    text = "We are looking into this and will come back to you."
                    imap.add(reply_to(original.data, late_again.contact, text, day=at(day)))
                if n == 35 and late_again and late_again.complaint_on:
                    engine.confirm(profile, late_again.broker_id, "extended")
                cycle.run_cycle(
                    profile,
                    brokers,
                    transport,
                    mailbox,
                    sleep=lambda _seconds: None,
                    hold_for_approval=True,  # as the installed app's daily check does
                )
                profile.save_settings(
                    last_auto_run=clock.now().isoformat(), last_auto_result="Made-up history."
                )
                day += timedelta(days=1)
            clock.reset()
            letters = []
            for i, d in enumerate(smtp.delivered):
                path = out / "seed" / profile_id / f"{i:04d}.eml"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(d.data)
                letters.append({"file": str(path), "to": list(d.recipients)})
            # The mailbox as the history leaves it. The first day's servers start with the same
            # emails in the same places (serve.py): a mailbox's numbers for its emails last, and
            # Stealth goes by them to know which it has read.
            inbox = []
            for i, mail in enumerate(imap.state.mail):
                path = out / "seed" / profile_id / "inbox" / f"{i:04d}.eml"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(mail.raw)
                inbox.append(str(path))
            people.append(
                {
                    "id": profile_id,
                    "name": name,
                    "address": address,
                    "months": months,
                    "first_day": start,
                    "roles": roles,
                    "contacts": {
                        role: find_case(profile.conn, broker).contact
                        for role, broker in roles.items()
                    },
                    "domains": {
                        role: find_case(profile.conn, broker).broker_domain
                        for role, broker in roles.items()
                    },
                    "letters": letters,
                    "inbox": inbox,
                }
            )
    common.write_json(
        out / "seed.json", {"made_with": stealth.__version__, "today": today, "people": people}
    )
    print(f"Made {len(people)} people with Stealth {stealth.__version__} in {store.root}")
    for p in people:
        print(f"  {p['name']}: first letters {p['first_day']}, {len(p['letters'])} emails sent")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
