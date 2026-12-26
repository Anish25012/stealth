# ruff: noqa: E402 - src/ has to be on the path before Stealth can be imported
"""Make a big made-up profile, for finding out how fast the app's pages are.

    python tools/big_profile.py C:/somewhere/big                    # 150 companies
    python tools/big_profile.py C:/somewhere/small --companies 50
    python tools/big_profile.py C:/somewhere/big --replace          # make it again

One made-up person and as many made-up companies as asked for, with about four months of
history. Nothing is put in the database by hand: the real daily check (`Scheduler.tick`, as the
installed app runs it) is run for one made-up day after another, against mail servers on this
computer, and the companies' replies are read by the real reader. So letters, repeats,
complaints, evidence files and Autopilot's own notes are exactly what the app leaves behind.

Every 50 companies have the same mix of stories (see `STORIES`), so a profile of 150 is three
times one of 50 in every way that matters to a page.

Nothing real is touched: the profile's key goes in a file in its own folder and never in the
computer's password store, the default data folder is refused, no letter leaves this computer
and no website is read (`made_up_fetch` answers instead). The profile is not private: it is
made up, and its key lies beside it.

The same person, companies, dates, references and statuses come out every time for the same
`--today`. (The profile's own id, its key and the emails' Message-IDs are new each time.)
"""

from __future__ import annotations

import argparse
import dataclasses
import email.policy
import json
import os
import random
import struct
import sys
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import platformdirs

ROOT = Path(__file__).resolve().parents[1]
for _folder in (str(ROOT), str(ROOT / "src")):  # so `python tools/big_profile.py` works too
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

from stealth import emails
from stealth.breaches import store as breaches
from stealth.breaches.provider import Breach, FakeProvider
from stealth.cases import engine
from stealth.cases.state import Status, all_cases, find_case
from stealth.core import clock, paths
from stealth.core.secrets import SecretStore
from stealth.custom import autosend
from stealth.custom import store as custom
from stealth.custom.blocklist import Blocklist, FixedBlocklist
from stealth.custom.policy_fetch import Page, look_up
from stealth.devmail.servers import LocalImap, LocalSmtp, bounce_of, reply_to
from stealth.inbox.processor import process_inbox
from stealth.mail.base import Mailbox, Transport
from stealth.mail.smtp_imap import ImapMailbox, SmtpTransport
from stealth.oldaccounts import store as old_accounts
from stealth.oldaccounts.demo import demo_messages
from stealth.oldaccounts.gmail import FixedSignups, SignupSource
from stealth.profiles.models import MailAccount, Person
from stealth.profiles.store import Profile, ProfileStore
from stealth.protect import credit, incidents
from stealth.protect import store as protect
from stealth.registry.loader import Broker
from stealth.scan import results as scans
from stealth.scan.assisted import Capture
from stealth_app.scheduler import Scheduler
from stealth_app.workspace import RealWorkspace

MARKER = "made-up-profile.json"
SECRETS = "made-up-secrets.json"
MADE_BY = "tools/big_profile.py"
DAYS = 122  # about four months, today included
MOST = 300
PASSWORD = "made-up-mailbox-password"  # noqa: S105 - for the local test servers only
SEED = 20261224
ADDRESS = "alex.example@example.org"
SECOND = "alex.old@example.org"
THIRD = "a.example@example.org"  # added half-way, so companies are told about it


# The companies --------------------------------------------------------------------------------

_FIRST = [
    "Quillmoor",
    "Brindlewick",
    "Tanglebeck",
    "Foxglade",
    "Larkspindle",
    "Mossington",
    "Thistlecombe",
    "Wrenhollow",
    "Copperfen",
    "Dapplebrook",
    "Elderquay",
    "Fernwhistle",
    "Gorsebank",
    "Hazelmarch",
    "Inkbarrow",
    "Junipergate",
    "Kestrelby",
    "Lanternfold",
    "Marrowdale",
    "Nettlecross",
    "Oakenfirth",
    "Pebblestow",
    "Quincewater",
    "Rushmallow",
    "Sorrelton",
    "Tamarinde",
    "Umberleigh",
    "Violetmere",
    "Willowsend",
    "Yarrowick",
]
_SECOND = [
    "Data",
    "Insights",
    "Lists",
    "People",
    "Records",
    "Signals",
    "Audience",
    "Media",
    "Lookup",
    "Contacts",
]


@dataclass(frozen=True)
class Story:
    """What happens to one company. Days count from the day its first letter goes (`joins`)."""

    joins: int  # days after the start of the history that it is first on the list
    replies: tuple[tuple[int, str], ...] = ()  # (day, a key of TEXTS or UNASKED, or "bounce")
    acts: tuple[tuple[int, str], ...] = ()  # (day, what the person does: see `_act`)
    kind: str = "email"  # email, form, us-form, extended or added
    category: str = "data-aggregator"
    site: bool = False  # its made-up website gives a second, working privacy address


# Replies as companies write them. What the reader makes of each is up to the reader.
TEXTS = {
    "ack": "Thank you for your email. We have received your request and will respond within one "
    "month.",
    "deleted": "We confirm that we have deleted all of your personal data from our systems.",
    "nothing": "We have searched our systems and we do not hold any personal data about you.",
    "refused": "We decline your request.",
    "refused-why": "We are refusing your request because we rely on our legitimate interests to "
    "process your data.",
    "still": "We still decline your request, for the reasons we gave before.",
    "extended": "Due to the complexity of your request we need to extend the time to respond by "
    "a further two months.",
    "id": "Before we can process your request, please send us a copy of your passport or driving "
    "licence so that we can verify your identity.",
    "details": "Please provide additional information: which email address did you use with us?",
    "unsure": "Please see the attached letter.",
    "marketing": "You have been unsubscribed from our marketing emails and won't hear from us "
    "again.",
    "sender": "We have not found any data associated with the email address you sent this message "
    "from. We have not processed your request for the other email addresses you included. We "
    "must verify identity. We can only process requests for the email address the request was "
    "sent from.",
    "form": "We kindly ask that you visit our Consumer Privacy Request Portal and select an "
    "option.",
    "confirm": "To confirm your removal request, please click the link below:\n"
    "https://{domain}/verify?t=1",
    "relationship": "We would be happy to help. The first step is to understand what "
    "relationship you have with us. Are you: A) a former or current employee B) a business "
    "client? Please tell us.",
    "device": "We do not hold traditional information such as your name or email address. We need "
    "your mobile advertising identifier to act. In the absence of such identifiers, we are "
    "unable to action your request.",
    "processor": "We only process personal data on behalf of our clients, who are the data "
    "controllers. Please contact the relevant data controller directly.",
}
# Emails a company sends by itself, not in answer to a letter: its web form's confirmation.
UNASKED = {"confirm-form": TEXTS["confirm"]}
# No company name: one with "Data" in it makes the reader less sure what a short reply means.
SIGN_OFF = "\n\nKind regards,\nThe Privacy Team\n"

LATEST = DAYS - 1  # the last day of the history: today
_t = LATEST  # today, for the stories that end with something that came in today


def _until(day: int, joins: int) -> int:
    """A day of the history, counted from a company's first letter."""
    return day - joins


SILENT = Story(0)  # complained to after a month, ready for the ICO a month later
COMPLAINED = Story(66)  # its complaint has gone and is waiting for an answer
WAITING = Story(100)
DELETED_TWICE = Story(1, ((6, "deleted"), (97, "deleted")))
ASKED_AGAIN = Story(8, ((9, "deleted"),))  # repeat request sent after 90 days, no answer yet
NOTHING = Story(2, ((12, "nothing"),), category="marketing-list")
FORM_TO_CONFIRM = Story(12, ((60, "confirm-form"),), kind="form", category="people-search")
LINK_TO_CONFIRM = Story(101, ((6, "confirm"),))  # its link is left for the person
RELISTED = Story(3, ((7, "deleted"), (66, "deleted")), category="people-search")

# 50 stories, with a good mix in the first dozen so a small profile has most kinds too.
STORIES: tuple[Story, ...] = (
    SILENT,
    DELETED_TWICE,
    Story(1, ((8, "deleted"), (67, "nothing")), category="people-search"),
    Story(95, ((14, "unsure"),), category="social-scraper"),  # replied, not read, in time
    WAITING,
    COMPLAINED,
    Story(98, ((_until(_t, 98), "refused"),)),  # refused today
    Story(4, kind="form", category="people-search"),
    Story(0, kind="extended", category="marketing-list"),  # its letter waits for an OK
    ASKED_AGAIN,
    NOTHING,
    Story(96, ((10, "id"),)),
    SILENT,
    RELISTED,
    Story(3, ((4, "bounce"),)),  # no other address on its site
    Story(3, ((4, "bounce"), (19, "deleted")), site=True),
    Story(5, ((5, "ack"),), category="location-tracking"),
    Story(100, ((5, "ack"),)),
    FORM_TO_CONFIRM,
    Story(40, ((12, "extended"),), category="location-tracking"),
    Story(60, ((8, "unsure"),)),  # replied, not read, and now past its deadline
    DELETED_TWICE,
    LINK_TO_CONFIRM,
    Story(2, ((9, "refused"), (20, "still")), ((22, "refused"),)),  # ready for the ICO
    Story(85, ((9, "refused"),), category="marketing-list"),  # its complaint is waiting
    SILENT,
    Story(97, ((9, "marketing"),), category="marketing-list"),  # chased once
    Story(99, ((7, "sender"),)),
    Story(94, ((6, "form"), (15, "form")), category="social-scraper"),  # answered, asked again
    Story(6, ((6, "relationship"), (15, "nothing"))),
    Story(6, ((11, "device"),)),
    Story(30, ((8, "details"), (18, "deleted")), category="social-scraper"),
    Story(4, ((10, "processor"),)),
    Story(10, kind="form", category="data-aggregator"),
    Story(100, acts=((4, "form-done"),), kind="form", category="people-search"),
    Story(20, acts=((3, "form-done"),), kind="form", category="public-records"),
    Story(5, kind="us-form", category="people-search"),
    Story(0, kind="extended"),
    Story(50, ((10, "nothing"),), ((4, "approve"),), kind="extended"),
    Story(7, acts=((1, "skip"),), kind="form", category="other"),
    Story(70, ((12, "deleted"),), kind="added", category="other"),
    ASKED_AGAIN,
    DELETED_TWICE,
    Story(55, ((10, "id"),), ((13, "sent-details"),)),
    COMPLAINED,
    WAITING,
    NOTHING,
    Story(9, ((10, "deleted"),), ((11, "note"),), category="public-records"),
    SILENT,
    Story(103, ((_until(_t, 103), "refused-why"),)),  # came in today, for the person to read
)
assert len(STORIES) == 50


@dataclass(frozen=True)
class Company:
    broker: Broker
    story: Story

    @property
    def added(self) -> bool:
        return self.story.kind == "added"


def companies(count: int, stories: tuple[Story, ...] = STORIES) -> list[Company]:
    """`count` made-up companies, the same ones every time."""
    if not 1 <= count <= MOST:
        raise SystemExit(f"Choose between 1 and {MOST} companies.")
    names = [f"{first} {second}" for second in _SECOND for first in _FIRST]
    random.Random(SEED).shuffle(names)
    made = []
    for index in range(count):
        story, name = stories[index % len(stories)], names[index]
        id_ = name.lower().replace(" ", "-")
        domain = f"{id_}.test"
        form = story.kind in ("form", "us-form")
        extended = story.kind in ("extended", "us-form")
        broker = Broker(
            id=custom.company_id(domain) if story.kind == "added" else id_,
            name=f"{name} Ltd",
            domain=domain,
            region="US" if story.kind == "us-form" else "UK",
            category=story.category,
            method="form" if form else "email",
            email=None if form else f"privacy@{domain}",
            form_url=f"https://{domain}/remove" if form else None,
            notes="Made up.",
            source="made up",
            last_verified="2026-11-01",
            laws=() if extended else ("uk-gdpr",),
            tier="extended" if extended else "core",
            confidence=0.5 if extended else 1.0,
        )
        made.append(Company(broker, story))
    return made


def held_companies(count: int) -> list[str]:
    """Websites the person also added whose address didn't pass Autopilot's checks. They are
    under Needs you and have no request yet, so they aren't in `count`."""
    return [f"held-company-{n + 1}.test" for n in range(max(1, count // 50))]


# What stands in for the outside world -----------------------------------------------------------


class FileStore:
    """Secrets in a file in the made-up profile's own folder, never the real password store."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        values: dict[str, str] = json.loads(self.path.read_text(encoding="utf-8"))
        return values

    def _write(self, values: dict[str, str]) -> None:
        self.path.write_text(json.dumps(values, indent=1), encoding="utf-8")

    def get(self, name: str) -> str | None:
        return self._read().get(name)

    def set(self, name: str, value: str) -> None:
        self._write({**self._read(), name: value})

    def delete(self, name: str) -> None:
        self._write({k: v for k, v in self._read().items() if k != name})


def made_up_fetch(with_address: dict[str, str]) -> Callable[[str], Page]:
    """Website lookups: a home page and a privacy page for the sites in `with_address` (website:
    the email address its privacy page gives), and nothing for any other. No request is made."""

    def fetch(url: str) -> Page:
        parts = urlsplit(url)
        address = with_address.get(parts.hostname or "")
        if address and parts.path in ("", "/"):
            name = (parts.hostname or "").removesuffix(".test").replace("-", " ").title()
            head = f"<html><head><title>{name} Ltd</title></head>"
            return Page(url, 200, f'{head}<body><a href="/privacy">Privacy</a></body></html>')
        if address and parts.path == "/privacy":
            return Page(url, 200, f"<html><body><p>Contact: {address}</p></body></html>")
        return Page(url, 404, "")

    return fetch


class MadeUpBreaches(FakeProvider):
    """Every address is in the same three made-up breaches."""

    def check(self, email: str) -> list[Breach]:
        return [
            Breach(
                name=f"MadeUp{n}",
                title=f"Made-up Shop {n}",
                domain=f"made-up-shop-{n}.test",
                breach_date=date(2020 + n, 3, 14),
                data_classes=("Email addresses", "Passwords"),
                description="A made-up breach.",
            )
            for n in range(1, 4)
        ]


class MadeUpWorkspace(RealWorkspace):
    """The app's own workspace over a made-up profile, with everything outside it replaced.

    Mail goes to `smtp` and comes from `imap`, both on this computer; the broker list is the
    made-up one; no website, scam list, breach service or browser window is ever opened."""

    def __init__(
        self,
        store: ProfileStore,
        brokers: dict[str, Broker],
        smtp: LocalSmtp | None = None,
        imap: LocalImap | None = None,
        *,
        websites: dict[str, str] | None = None,
    ) -> None:
        super().__init__(store)
        self.listed = brokers
        self.smtp, self.imap = smtp, imap
        self.pause: Callable[[float], None] = lambda _seconds: None
        self._fetch = made_up_fetch(websites or {})

    def brokers(self) -> dict[str, Broker]:
        return self.listed

    def forget_brokers(self) -> None:
        pass

    def mail(self, profile: Profile) -> tuple[Transport, Mailbox]:
        assert self.smtp is not None and self.imap is not None
        saved = profile.mail_account()
        assert saved is not None
        # The profile remembers the ports of the day it was made: these are today's.
        account = dataclasses.replace(saved, smtp_port=self.smtp.port, imap_port=self.imap.port)
        return SmtpTransport(account, PASSWORD), ImapMailbox(account, PASSWORD)

    def mail_for(self, profile: Profile, account: MailAccount) -> tuple[Transport, Mailbox]:
        return self.mail(profile)

    def sleep(self, seconds: float) -> None:
        self.pause(seconds)

    def fetch(self, url: str) -> Page:
        return self._fetch(url)

    def blocklist(self) -> Blocklist:
        return FixedBlocklist()

    def breach_provider(self, api_key: str) -> MadeUpBreaches:
        return MadeUpBreaches()

    def signup_source(self, profile: Profile) -> SignupSource:
        return FixedSignups(demo_messages(clock.local_date("Europe/London")))

    def form_window(self) -> Any:
        raise RuntimeError("a made-up profile never opens a web form")

    def search_window(self) -> Any:
        raise RuntimeError("a made-up profile never opens a browser window")


# The folder ---------------------------------------------------------------------------------


def _is_real_data_folder(folder: Path) -> bool:
    real = platformdirs.user_data_path("Stealth", appauthor=False, roaming=False).resolve()
    return folder == real or real in folder.parents or folder in real.parents


def marker(home: Path) -> dict[str, Any] | None:
    """What this tool noted in a folder it made, or None for any other folder."""
    try:
        found = json.loads((home / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) and found.get("made_by") == MADE_BY else None


def prepare(home: Path, *, replace: bool) -> Path:
    """An empty folder to build in, or a refusal. Only a folder with this tool's own marker file
    is ever emptied, and only when asked to."""
    home = home.expanduser().resolve()
    if _is_real_data_folder(home):
        raise SystemExit(f"{home} is (or holds) Stealth's real data folder. Choose another.")
    if home.exists() and any(home.iterdir()):
        if marker(home) is None:
            raise SystemExit(f"{home} isn't empty and this tool didn't make it. Choose another.")
        if not replace:
            raise SystemExit(f"{home} already has a made-up profile. Add --replace to remake it.")
        if not paths.remove_folder(home):
            raise SystemExit(f"{home} couldn't be emptied. Is a program using it?")
    home.mkdir(parents=True, exist_ok=True)
    return home


@contextmanager
def _made_up_world(home: Path, start: datetime) -> Iterator[None]:
    """For the build: this folder is the data folder, the clock can be moved, letters' references
    are the same each time, and new folders aren't given the private permissions that take a
    program run each (nothing here is private)."""
    rng = random.Random(SEED)
    saved_home = os.environ.get(paths.HOME_ENV)
    saved_secrets, saved_acl = engine.pysecrets, paths._restrict_windows_acl
    os.environ[paths.HOME_ENV] = str(home)
    engine.pysecrets = SimpleNamespace(  # type: ignore[assignment]
        token_hex=lambda size: rng.randbytes(size).hex()
    )
    paths._restrict_windows_acl = lambda _path: None
    try:
        with clock.frozen_at(start):
            yield
    finally:
        engine.pysecrets, paths._restrict_windows_acl = saved_secrets, saved_acl
        if saved_home is None:
            os.environ.pop(paths.HOME_ENV, None)
        else:
            os.environ[paths.HOME_ENV] = saved_home


# Telling the story --------------------------------------------------------------------------


@dataclass
class Built:
    home: Path
    profile_id: str
    today: date
    companies: int
    seconds: float
    statuses: dict[str, int] = field(default_factory=dict)
    letters: int = 0
    messages: int = 0
    events: int = 0


def _png(width: int = 320, height: int = 200) -> bytes:
    """A plain grey picture, standing in for a screenshot."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    row = b"\x00" + b"\xdd" * width
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(row * height))
        + chunk(b"IEND", b"")
    )


def _unasked(sender: str, body: str, day: datetime) -> bytes:
    """An email that starts a conversation of its own."""
    message = EmailMessage(policy=email.policy.SMTP)
    message["From"] = sender
    message["To"] = ADDRESS
    message["Subject"] = "Your request"
    message["Date"] = format_datetime(day)
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    message.set_content(body)
    return message.as_bytes()


LONG_AGO = datetime(1970, 1, 1, tzinfo=UTC)


def put_away(imap: LocalImap) -> None:
    """Take the mail that is there out of what a check looks for, as if it were too old. It keeps
    its place: a mailbox never gives a new email the number of an old one, and Stealth goes by
    those numbers to pass over what it has read."""
    for each in imap.state.mail:
        each.day = LONG_AGO


class Storyteller:
    """Runs the made-up days in order."""

    def __init__(self, workspace: MadeUpWorkspace, made: list[Company], start: date) -> None:
        self.workspace, self.made, self.start = workspace, made, start
        self.smtp, self.imap = workspace.smtp, workspace.imap
        assert self.smtp is not None and self.imap is not None
        self.scheduler = Scheduler(workspace, notify=None)
        self.held = held_companies(len(made))

    def day(self, n: int) -> date:
        return self.start + timedelta(days=n)

    def tell(self) -> None:
        for n in range(DAYS):
            clock.set_time(self._at(n))
            for company in self.made:
                if company.story.joins == n and not company.added:
                    self.workspace.listed[company.broker.id] = company.broker
            self._person_does(n)
            self._post_arrives(n)
            if n != LATEST and not self._anything_due(n):
                continue
            for outcome in self.scheduler.tick(force=True):
                if not outcome.ran or outcome.result.startswith("Couldn't"):
                    raise RuntimeError(f"{self.day(n)}: {outcome.result}")
        self._late_post()

    def _at(self, n: int) -> datetime:
        day = self.day(n)
        return datetime(day.year, day.month, day.day, 9, tzinfo=UTC)

    def _contact(self, profile: Profile, company: Company) -> str:
        contact = find_case(profile.conn, company.broker.id).contact
        assert contact is not None
        return contact

    def _anything_due(self, n: int) -> bool:
        """Whether a check today could do anything. A check with nothing to do leaves only the
        time it ran, so the quiet days are passed over: it halves the time this takes."""
        assert self.imap is not None
        if any(m.day != LONG_AGO for m in self.imap.state.mail) or any(
            c.story.joins == n for c in self.made
        ):
            return True
        today = self.day(n)
        with self.workspace.store.open() as profile:
            for case in all_cases(profile.conn):
                waits_for = {
                    Status.SENT: case.deadline_on,
                    Status.EXTENDED: case.deadline_on,
                    Status.REPLIED: case.deadline_on,
                    Status.COMPLAINT_SENT: case.next_action_on,
                    Status.REMOVED: case.next_action_on,
                    Status.NO_DATA: case.next_action_on,
                }.get(case.status)
                if (
                    (waits_for is not None and waits_for <= today)
                    or case.status is Status.QUEUED
                    or (case.status is Status.DRAFT and case.tier == "core")
                ):
                    return True
            return bool(emails.queued(profile))

    def _post_arrives(self, n: int) -> None:
        """Today's replies and bounces, in the mailbox before the check. Mail already read is
        cleared out first: the check passes over it by its Message-ID, a little slower each day."""
        assert self.imap is not None
        put_away(self.imap)
        if n != LATEST:
            self._post(n)

    def _post(self, n: int) -> None:
        assert self.smtp is not None and self.imap is not None
        due = [
            (company, text)
            for company in self.made
            for day, text in company.story.replies
            if company.story.joins + day == n
        ]
        if not due:
            return
        with self.workspace.store.open() as profile:
            for company, text in due:
                domain = company.broker.domain
                if text in UNASKED:
                    body = UNASKED[text].format(domain=domain) + SIGN_OFF
                    self.imap.add(_unasked(f"privacy@{domain}", body, self._at(n)))
                    continue
                contact = self._contact(profile, company)
                letter = next(
                    (d for d in reversed(self.smtp.delivered) if contact in d.recipients), None
                )
                if letter is None:
                    raise RuntimeError(f"no letter to {contact} by {self.day(n)}")
                if text == "bounce":
                    raw = bounce_of(letter.data, contact, day=self._at(n))
                else:
                    body = TEXTS[text].format(domain=domain) + SIGN_OFF
                    raw = reply_to(letter.data, contact, body, day=self._at(n))
                self.imap.add(raw)

    def _late_post(self) -> None:
        """Replies that came in after today's check: read, and not acted on yet."""
        assert self.imap is not None
        put_away(self.imap)
        self._post(LATEST)
        with self.workspace.store.open() as profile:
            _transport, mailbox = self.workspace.mail(profile)
            process_inbox(profile, mailbox, self.workspace.brokers())
            relisted = [
                c
                for c in self.made
                if c.story is RELISTED
                and find_case(profile.conn, c.broker.id).status in (Status.REMOVED, Status.NO_DATA)
            ]
            for company in relisted:  # found on their site again today: a new letter, not gone yet
                self._scan(profile, company, "listed")

    # The person ---------------------------------------------------------------------------

    def _person_does(self, n: int) -> None:
        """What the person did today, before the day's check."""
        acts = [
            (company, what)
            for company in self.made
            for day, what in company.story.acts
            if company.story.joins + day == n
        ]
        added = [c for c in self.made if c.added and c.story.joins == n]
        general = GENERAL.get(n)
        if not (acts or added or general):
            return
        with self.workspace.store.open() as profile:
            for company, what in acts:
                self._act(profile, company, what)
            for company in added:
                self._add_company(profile, company)
            if general:
                general(self, profile, self.day(n))

    def _act(self, profile: Profile, company: Company, what: str) -> None:
        broker_id = company.broker.id
        if what == "form-done":
            engine.form_done(profile, broker_id)
        elif what == "skip":
            engine.skip(profile, broker_id)
        elif what == "approve":
            engine.approve(profile, [broker_id])
        elif what == "note":
            engine.add_note(profile, find_case(profile.conn, broker_id), "Rang them to check.")
        elif what == "sent-details":
            engine.confirm(profile, broker_id, "info_supplied")
        else:
            engine.confirm(profile, broker_id, what)

    def _add_company(self, profile: Profile, company: Company) -> None:
        """As "Add a company" does on Autopilot: look it up, check the address and queue the
        letter, which goes with today's check."""
        found = look_up(company.broker.domain, fetch=self.workspace.fetch)
        saved = custom.save_lookup(profile, found, category=company.broker.category)
        self._judge(profile, saved, sends=True)

    def _hold_companies(self, profile: Profile, _today: date) -> None:
        for domain in self.held:
            found = look_up(domain, fetch=self.workspace.fetch)
            self._judge(profile, custom.save_lookup(profile, found), sends=False)

    def _judge(self, profile: Profile, company: custom.CustomCompany, *, sends: bool) -> None:
        verdict = autosend.judge(company, parents={}, blocklist=self.workspace.blocklist())
        _company, case = autosend.apply(profile, company, verdict)
        if (case is not None) is not sends:
            raise RuntimeError(f"{company.name}: {verdict.reason or 'was sent'}")

    def _connects(self, profile: Profile, today: date) -> None:
        for item in ("bank-alerts", "phone-scams", "advertising-id", "report-scams"):
            if item in protect.BY_ID:
                protect.mark(profile, item, protect.DONE, today)
        credit.mark_checked(profile, "experian", today, 91)  # comes due again, so an alert
        protect.set_reminder(profile, "social-media", 30, today)

    def _adds_an_address(self, profile: Profile, _today: date) -> None:
        """A third email address: it goes in later letters, and the person has Stealth tell a
        few companies about it now."""
        person = profile.person()
        profile.save_person(dataclasses.replace(person, emails=[*person.emails, THIRD]))
        emails.sync(profile)
        waiting = [m.case.id for m in emails.missing(profile)]
        emails.queue(profile, waiting[: max(1, len(self.made) // 25)], actor="you")

    def _finds_old_accounts(self, profile: Profile, _today: date) -> None:
        old_accounts.run_scan(profile, self.workspace.signup_source(profile), further_back=False)
        breaches.run_check(profile, MadeUpBreaches(), sleep=self.workspace.sleep)

    def _has_a_bad_day(self, profile: Profile, today: date) -> None:
        incident = incidents.start(profile, "card-used", today, today)
        incidents.save_action(profile, incident, "bank", done=True, reference="MADE-UP-1",
                              note="Card stopped.", today=today)  # fmt: skip

    def _runs_a_scan(self, profile: Profile, _today: date) -> None:
        sites = [c for c in self.made if c.broker.category == "people-search"]
        for index, company in enumerate(sites[: max(3, len(self.made) // 10)]):
            outcome = ("listed", "not_listed", "not_listed", None)[index % 4]
            self._scan(profile, company, outcome)

    def _scan(self, profile: Profile, company: Company, outcome: str | None) -> None:
        broker = company.broker
        url = f"https://{broker.domain}/people/alex-example"
        capture = Capture(url, f"Alex Example: {broker.name}", _png(), "")
        result = scans.record(profile, capture, broker.id)
        if outcome:
            scans.decide(profile, result.id, outcome, self.workspace.brokers())


GENERAL: dict[int, Callable[[Storyteller, Profile, date], None]] = {
    2: Storyteller._connects,
    45: Storyteller._runs_a_scan,
    62: Storyteller._adds_an_address,
    80: Storyteller._finds_old_accounts,
    110: Storyteller._hold_companies,
    119: Storyteller._has_a_bad_day,
}


def websites(made: list[Company], held: list[str]) -> dict[str, str]:
    """The made-up websites that give an address, and the address each gives."""
    sites = {c.broker.domain: f"dpo@{c.broker.domain}" for c in made if c.story.site}
    sites |= {c.broker.domain: f"privacy@{c.broker.domain}" for c in made if c.added}
    return sites | {domain: f"hello@{domain}" for domain in held}


def build(
    home: Path,
    *,
    companies_wanted: int = 150,
    today: date | None = None,
    replace: bool = False,
    secrets: SecretStore | None = None,
    stories: tuple[Story, ...] = STORIES,
) -> Built:
    """Make the profile in `home`. Tests can pass their own `secrets`, a small number and the
    few stories they want."""
    began = time.perf_counter()
    today = today or datetime.now(UTC).date()
    home = prepare(home, replace=replace)
    made = companies(companies_wanted, stories)
    held = held_companies(companies_wanted)
    note: dict[str, Any] = {
        "made_by": MADE_BY,
        "about": "A made-up person and companies, for speed tests. Safe to delete.",
        "companies": companies_wanted,
        "today": today.isoformat(),
        "finished": False,
        "brokers": [dataclasses.asdict(c.broker) for c in made if not c.added],
        "websites": websites(made, held),
    }
    _write_json(home / MARKER, note)  # first, so a build that stops can be replaced
    start = today - timedelta(days=LATEST)
    first = datetime(start.year, start.month, start.day, 9, tzinfo=UTC)
    with (
        _made_up_world(home, first),
        LocalSmtp() as smtp,
        LocalImap(PASSWORD) as imap,
    ):
        store = ProfileStore(secrets or FileStore(home / SECRETS), home=home)
        profile_id, _code = store.create()
        workspace = MadeUpWorkspace(store, {}, smtp, imap, websites=note["websites"])
        with store.open(profile_id) as profile:
            _set_up(profile, smtp, imap)
        Storyteller(workspace, made, start).tell()
        workspace.close()
        built = Built(home, profile_id, today, companies_wanted, 0.0, letters=len(smtp.delivered))
        with store.open(profile_id) as profile:
            profile.save_settings(send_delay_seconds=20)  # as the app has it
            cases = all_cases(profile.conn)
            built.statuses = dict(Counter(c.status.value for c in cases).most_common())
            built.messages = profile.conn.execute("SELECT count(*) FROM message").fetchone()[0]
            built.events = profile.conn.execute("SELECT count(*) FROM event").fetchone()[0]
            profile.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if len(cases) != companies_wanted:
        raise RuntimeError(f"{len(cases)} companies have a request, not {companies_wanted}")
    _write_json(home / MARKER, {**note, "finished": True, "profile": profile_id})
    built.seconds = time.perf_counter() - began
    return built


def _set_up(profile: Profile, smtp: LocalSmtp, imap: LocalImap) -> None:
    """What the setup steps and the first look round Settings leave behind."""
    name = "Alex Example"
    profile.save_person(
        Person(
            display_name=name,
            names=[name, "A. Example"],
            emails=[ADDRESS, SECOND],
            addresses=["1 Example Road, London, SW1A 1AA", "2 Sample Street, Leeds, LS1 1AA"],
            phones=["07700 900123"],
        )
    )
    emails.sync(profile)
    account = MailAccount(
        provider="smtp",
        address=ADDRESS,
        smtp_host="127.0.0.1",
        smtp_port=smtp.port,
        smtp_security="none",
        imap_host="127.0.0.1",
        imap_port=imap.port,
        imap_security="none",
        username=ADDRESS,
    )
    profile.save_mail_account(account, password=PASSWORD)
    profile.save_settings(
        autopilot=True,
        autopilot_explained=True,
        include_extended=True,
        send_delay_seconds=0,
        backup_drive=False,
    )


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=1), encoding="utf-8")


# Opening one again ----------------------------------------------------------------------------


@dataclass(frozen=True)
class MadeUp:
    """A profile this tool made, ready to be opened."""

    home: Path
    today: date
    companies: int
    brokers: dict[str, Broker]
    websites: dict[str, str]

    def store(self) -> ProfileStore:
        return ProfileStore(FileStore(self.home / SECRETS), home=self.home)

    def workspace(
        self,
        smtp: LocalSmtp | None = None,
        imap: LocalImap | None = None,
        store: ProfileStore | None = None,
    ) -> MadeUpWorkspace:
        return MadeUpWorkspace(
            store or self.store(), dict(self.brokers), smtp, imap, websites=self.websites
        )

    @property
    def noon(self) -> datetime:
        """The moment to open it at: the middle of the last day of its history."""
        return datetime(self.today.year, self.today.month, self.today.day, 12, tzinfo=UTC)


def read(home: Path) -> MadeUp:
    """A profile made earlier. Refuses any folder this tool didn't make."""
    home = home.expanduser().resolve()
    note = marker(home)
    if note is None or _is_real_data_folder(home):
        raise SystemExit(f"{home} isn't a profile made by {MADE_BY}, so it wasn't opened.")
    if not note["finished"]:
        raise SystemExit(f"{home} wasn't finished. Make it again with --replace.")
    brokers = {
        raw["id"]: Broker(
            **{**raw, "laws": tuple(raw["laws"]), "reply_domains": tuple(raw["reply_domains"])}
        )
        for raw in note["brokers"]
    }
    return MadeUp(
        home, date.fromisoformat(note["today"]), note["companies"], brokers, note["websites"]
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="an empty folder: it becomes a STEALTH_HOME")
    parser.add_argument("--companies", type=int, default=150, metavar="N")
    parser.add_argument("--today", type=date.fromisoformat, help="the last day, YYYY-MM-DD")
    parser.add_argument("--replace", action="store_true", help="remake a profile made earlier")
    args = parser.parse_args()
    built = build(
        args.folder, companies_wanted=args.companies, today=args.today, replace=args.replace
    )
    print(f"{built.companies} made-up companies in {built.home}, up to {built.today}")
    print(f"{built.letters} emails sent, {built.messages} messages kept, {built.events} events")
    print(", ".join(f"{count} {name}" for name, count in built.statuses.items()))
    print(f"Took {built.seconds:.0f} seconds.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
