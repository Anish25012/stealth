"""What the dashboard works on: the person's real profiles, or a throwaway demo.

The dashboard never reaches for profiles, brokers or mail directly. It asks its workspace, so the
demo can swap in a temporary folder, made-up companies and mail servers on this computer without
the pages knowing the difference.
"""

from __future__ import annotations

import logging
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import sqlcipher3

from stealth import senders
from stealth.breaches.hibp import HibpProvider
from stealth.breaches.provider import Breach, BreachProvider, FakeProvider
from stealth.core import clock
from stealth.core.errors import DatabaseKeyError, ProfileError, StealthError
from stealth.core.paths import app_home, remove_folder
from stealth.core.secrets import KeyringStore, MemoryStore
from stealth.core.watch import Stopped, still_working
from stealth.custom import policy_fetch
from stealth.custom.blocklist import Blocklist, FeedBlocklist, FixedBlocklist
from stealth.custom.policy_fetch import Page
from stealth.devmail.forms_site import FormsSite
from stealth.devmail.servers import LocalImap, LocalSmtp
from stealth.devmail.sites import LocalPeopleSearch, demo_fetch
from stealth.forms import flow
from stealth.forms.flow import Prepared
from stealth.forms.window import FormWindow
from stealth.mail.base import Mailbox, Transport
from stealth.mail.factory import open_mail
from stealth.mail.gmail_api import GmailApiMailbox
from stealth.mail.smtp_imap import ImapMailbox, SmtpTransport
from stealth.oldaccounts.demo import demo_messages
from stealth.oldaccounts.gmail import FixedSignups, GmailSignups, SignupSource
from stealth.profiles.models import MailAccount
from stealth.profiles.store import Profile, ProfileStore
from stealth.registry.loader import Broker, load_registry
from stealth.scan.assisted import SearchWindow
from stealth.scan.results import ScanSite, suggested_sites
from stealth_app.turn import STUCK_AFTER, AppWatch, Hold, Turn

log = logging.getLogger("stealth.app.workspace")

BACKUP_PATIENCE = 30 * 60.0  # one upload can take this long on a slow line, and says nothing


class _DemoBreaches(FakeProvider):
    """Every demo address is in one made-up breach, so the demo shows what a result looks like."""

    def check(self, email: str) -> list[Breach]:
        self.checked.append(email)
        return [
            Breach(
                name="DemoShop",
                title="Demo Shop (made up)",
                domain="demo-shop.test",
                breach_date=clock.local_date("Europe/London").replace(month=1, day=15),
                data_classes=("Email addresses", "Passwords", "Names"),
                description="A made-up breach for the demo. No real company or data.",
            )
        ]


@dataclass
class Review:
    profile_id: str
    item: Prepared
    token: str = field(default_factory=lambda: uuid.uuid4().hex)


class OffSwitch:
    """Who has just switched Autopilot off, while the setting itself waits to be saved.

    What makes "off" last is the file `Profile.hold_autopilot_off` writes before the page says
    anything. This is the same thing in memory, so a check hears of it even if that file couldn't
    be written, and the thread that saves the setting once the database is free. Nothing here
    ever waits for that thread: a page that switches Autopilot back on isn't held up by it."""

    RETRY = 0.5  # seconds between tries

    def __init__(self) -> None:
        self._off: set[str] = set()
        self._stops: dict[str, int] = {}

    def stop_work(self, profile_id: str) -> None:
        """Autopilot was on until now: whatever is being sent for them stops where it is."""
        self._stops[profile_id] = self.stops(profile_id) + 1

    def stops(self, profile_id: str) -> int:
        """How often that has happened, so work can tell whether it has since it began."""
        return self._stops.get(profile_id, 0)

    def __contains__(self, profile_id: str) -> bool:
        return profile_id in self._off

    def press(self, profile_id: str) -> None:
        self._off.add(profile_id)

    def saved(self, profile_id: str) -> None:
        """Their settings say so now, or it is on again."""
        self._off.discard(profile_id)

    @contextmanager
    def switching_on(self, profile_id: str) -> Iterator[None]:
        """It counts as on from here, unless saving that doesn't work."""
        was_off = profile_id in self._off
        self._off.discard(profile_id)
        try:
            yield
        except BaseException:
            if was_off:
                self._off.add(profile_id)
            raise

    def save_later(self, save: Callable[[], None], profile_id: str) -> threading.Thread:
        """Keep trying `save` until it works, unless Autopilot is switched on again. `save`
        must itself leave alone anything newer (`Profile.settle_autopilot_off` does)."""

        def run() -> None:
            while profile_id in self._off:
                try:
                    save()
                except sqlcipher3.OperationalError:
                    time.sleep(self.RETRY)  # still being written to
                except Exception:  # it stays off all the same, and the next check saves it
                    log.exception("couldn't save that Autopilot is off")
                    return
                else:
                    self._off.discard(profile_id)

        thread = threading.Thread(target=run, name="stealth-autopilot-off", daemon=True)
        thread.start()
        return thread


class Workspace(Protocol):
    review: Review | None
    demo: bool
    store: ProfileStore
    # Held by anything that changes a profile, so a page action can't collide with a cycle.
    # Saving a setting doesn't need it: see `dashboard.saving`.
    lock: Turn
    switched_off: OffSwitch

    def brokers(self) -> dict[str, Broker]: ...

    def forget_brokers(self) -> None:
        """Load the broker list again next time: a newer one was downloaded."""

    def mail_for(self, profile: Profile, account: MailAccount) -> tuple[Transport, Mailbox]: ...

    def mail(self, profile: Profile) -> tuple[Transport, Mailbox]: ...

    def sleep(self, seconds: float) -> None: ...

    def fetch(self, url: str) -> Page: ...

    def form_window(self) -> FormWindow: ...

    def search_window(self) -> SearchWindow: ...

    def scan_sites(self) -> list[ScanSite]: ...

    def breach_provider(self, api_key: str) -> BreachProvider: ...

    def signup_source(self, profile: Profile) -> SignupSource: ...

    def blocklist(self) -> Blocklist: ...

    def close(self) -> None: ...


def forget(ws: Workspace, profile: Profile | None = None) -> None:
    """Close the form that is open for the person, and note that it was. `profile` is the one
    already open, if there is one."""
    previous, ws.review = ws.review, None
    if previous is None:
        return
    try:
        if profile is not None and profile.id == previous.profile_id:
            flow.let_go(profile, previous.item)
        else:
            with ws.store.open(previous.profile_id) as theirs:
                flow.let_go(theirs, previous.item)
    except Exception:
        # Such as a check writing at this moment. The form then still counts as waiting, or as
        # "may have gone", and the person is asked. A setting already saved must not look as if
        # it failed.
        log.warning("couldn't note that a web form was closed", exc_info=True)
    finally:
        previous.item.window.close()


class RealWorkspace:
    demo = False

    def __init__(self, store: ProfileStore | None = None) -> None:
        self.store = store or ProfileStore(KeyringStore())
        self.review: Review | None = None
        self.lock = Turn()
        self.switched_off = OffSwitch()
        self._brokers: dict[str, Broker] | None = None
        self._window: SearchWindow | None = None

    def brokers(self) -> dict[str, Broker]:
        if self._brokers is None:
            self._brokers = load_registry()
        return self._brokers

    def forget_brokers(self) -> None:
        self._brokers = None

    def mail(self, profile: Profile) -> tuple[Transport, Mailbox]:
        return open_mail(profile)

    def mail_for(self, profile: Profile, account: MailAccount) -> tuple[Transport, Mailbox]:
        return senders.open_mail(profile, account)

    def sleep(self, seconds: float) -> None:
        still_working()
        time.sleep(seconds)

    def fetch(self, url: str) -> Page:
        still_working()
        return policy_fetch.http_get(url)  # looked up here, so tests can refuse it

    def search_window(self) -> SearchWindow:
        if self._window is None:
            self._window = SearchWindow()
        return self._window

    def scan_sites(self) -> list[ScanSite]:
        return suggested_sites(self.brokers())

    def form_window(self) -> FormWindow:
        return FormWindow()

    def breach_provider(self, api_key: str) -> BreachProvider:
        return HibpProvider(api_key, sleep=self.sleep)

    def blocklist(self) -> Blocklist:
        # Website names only, in Stealth's own folder (not a profile): nothing personal.
        return FeedBlocklist(app_home() / "cache" / "blocklists")

    def signup_source(self, profile: Profile) -> SignupSource:
        _transport, mailbox = open_mail(profile)
        if not isinstance(mailbox, GmailApiMailbox):
            raise ProfileError(
                "Find my old accounts works with Gmail only for now.",
                hint="Sign in with Google in Settings to use it.",
            )
        return GmailSignups(mailbox.session)

    def close(self) -> None:
        forget(self)
        if self._window is not None:
            self._window.close()
            self._window = None


class DemoWorkspace:
    """Made-up data in a temporary folder, with mail servers that only listen on this computer.

    Everything is deleted when the demo ends. Nothing in it can reach a real company: the
    addresses end in `.test`, and the only mail server it knows is its own.
    """

    demo = True

    def __init__(self) -> None:
        from stealth.demo import DASHBOARD_BROKERS, PASSWORD, seed_dashboard_demo

        self._folder = Path(tempfile.mkdtemp(prefix="stealth-dashboard-demo-"))
        self.smtp = LocalSmtp().__enter__()
        self.imap = LocalImap(PASSWORD).__enter__()
        self.review: Review | None = None
        self.lock = Turn()
        self.switched_off = OffSwitch()
        self._password = PASSWORD
        self._brokers = DASHBOARD_BROKERS
        self.store = ProfileStore(MemoryStore(), home=self._folder)
        self.forms_site = FormsSite("plain").__enter__()
        self.people_search = LocalPeopleSearch().__enter__()
        self._window: SearchWindow | None = None
        with self.lock:
            seed_dashboard_demo(self.store, self.smtp, self.imap, clock.local_date("Europe/London"))
            with self.store.open() as profile:
                profile.conn.execute(
                    "UPDATE cases SET custom_url = ? WHERE method = 'form'",
                    (self.forms_site.origin,),
                )

    def form_window(self) -> FormWindow:
        return FormWindow(
            demo_origin=self.forms_site.origin, headless=self.search_window().headless
        )

    def brokers(self) -> dict[str, Broker]:
        return self._brokers

    def forget_brokers(self) -> None:
        pass  # the demo has its own fixed list

    def mail(self, profile: Profile) -> tuple[Transport, Mailbox]:
        account = profile.mail_account()
        assert account is not None
        return SmtpTransport(account, self._password), ImapMailbox(account, self._password)

    def mail_for(self, profile: Profile, account: MailAccount) -> tuple[Transport, Mailbox]:
        return self.mail(profile)

    def sleep(self, seconds: float) -> None:
        pass  # nothing real is being sent, so there's no mailbox to protect

    def fetch(self, url: str) -> Page:
        return demo_fetch(url)

    def search_window(self) -> SearchWindow:
        if self._window is None:
            self._window = SearchWindow()
        return self._window

    def scan_sites(self) -> list[ScanSite]:
        site = self.people_search
        return [ScanSite("find-a-neighbour", "Find-a-Neighbour (demo)", site.url, (site.host,))]

    def breach_provider(self, api_key: str) -> BreachProvider:
        # Made up, like everything in the demo: it never contacts Have I Been Pwned.
        return _DemoBreaches()

    def blocklist(self) -> Blocklist:
        # A made-up list: the demo never downloads the real ones.
        return FixedBlocklist({"scam-shop.test"})

    def signup_source(self, profile: Profile) -> SignupSource:
        # Made-up sign-up emails: the demo's mailbox isn't Gmail, and nothing leaves.
        return FixedSignups(demo_messages(clock.local_date("Europe/London")))

    def close(self) -> None:
        forget(self)
        if self._window is not None:
            self._window.close()
            self._window = None
        self.forms_site.__exit__(None, None, None)
        self.people_search.__exit__(None, None, None)
        self.smtp.__exit__(None, None, None)
        self.imap.__exit__(None, None, None)
        remove_folder(self._folder)


# Background jobs ----------------------------------------------------------------------------


@dataclass
class Job:
    """Work that takes longer than a page should wait, such as a cycle pacing its sends."""

    id: str
    title: str
    state: str = "running"  # running, done or failed
    lines: list[str] = field(default_factory=list)
    error: str | None = None
    hint: str | None = None
    next_url: str = "/"
    late: bool = False  # let go of, and not heard from since: it may still finish
    hold: Hold | None = field(default=None, repr=False)  # its turn, while it runs


def watch_for(workspace: Workspace, hold: Hold, profile: Profile) -> AppWatch:
    """For anything that sends emails for this person: it gives way, and hears that Autopilot
    is off."""
    off = workspace.switched_off
    watch = AppWatch(
        hold, workspace.sleep, lambda: profile.id in off, lambda: off.stops(profile.id)
    )
    hold.whose = profile.id  # from here on, a press of Off is sure to reach it
    return watch


Work = Callable[[Job], None]

# For a profile that won't unlock. The usual hint ("restore it with the recovery code") names
# something this window has no way to do, and the code only helps if the key was what was lost:
# a database another program is holding, or a damaged one, reads the same.
CLOSE_AND_RETRY = "Close anything else that's using Stealth and try again."
CANT_UNLOCK_HERE = (
    "If its key was lost, the recovery code from setup can unlock it, but this window can't "
    f"do that yet. {CLOSE_AND_RETRY}"
)


def hint_for(folder: Path) -> str:
    """What to try for a profile folder that won't unlock. The recovery code is only mentioned
    while there is something for it to unlock: its recovery file, and a database."""
    try:
        database = folder / "stealth.db"
        there = (folder / "key.wrapped").exists() and database.exists() and database.stat().st_size
    except OSError:
        there = False
    return CANT_UNLOCK_HERE if there else CLOSE_AND_RETRY


def unlock_hint(store: ProfileStore, profile_id: str | None = None) -> str:
    """What to try for a profile that won't unlock (the one on show, if none is named)."""
    try:
        return hint_for(store.root / (profile_id or store.active_id()))
    except Exception:  # which profile is on show can't be read either
        return CLOSE_AND_RETRY


class Jobs:
    """Runs jobs on a background thread, each holding the workspace's turn. A job that sends
    several letters gives way between them (`Hold.pause`)."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._guard = threading.Lock()

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def running(self) -> Job | None:
        for job in list(self._jobs.values()):
            if job.state != "running":
                continue
            if job.hold is not None:
                job.hold.free_if_stuck()
                if job.hold.stuck:  # its thread may never come back to say so
                    self._took_too_long(job)
                    job.late = True
                    continue
            return job
        return None

    @staticmethod
    def _took_too_long(job: Job) -> None:
        """Nobody waits for it any more. While it is `late`, its page doesn't say it failed: an
        email that was on its way may still go, and then `_run` says so."""
        job.state, job.error = "failed", "This took too long, so Stealth let go of it."
        job.hint = (
            "Nothing else is held up. If an email was on its way, Stealth never sends it twice: "
            "look under Needs you before you try again."
        )

    def start(
        self,
        workspace: Workspace,
        title: str,
        work: Work,
        *,
        next_url: str = "/",
        patience: float | None = STUCK_AFTER,
        alone: bool = False,
        first: Callable[[], None] | None = None,
    ) -> Job:
        """Start `work`, or raise `BusyError` if it isn't its turn (see `Turn.take` for
        `patience` and `alone`). `first` is done before this returns, in the same turn: a
        change the work goes on from, which can say no."""
        with self._guard:
            hold = workspace.lock.claim(title, patience=patience, alone=alone)
            try:
                if first is not None:
                    first()
            except BaseException:
                hold.release()
                raise
            job = Job(id=uuid.uuid4().hex, title=title, next_url=next_url, hold=hold)
            self._jobs[job.id] = job
        thread = threading.Thread(
            target=self._run, args=(workspace, job, work), name="stealth-job", daemon=True
        )
        thread.start()
        return job

    def _run(self, workspace: Workspace, job: Job, work: Work) -> None:
        assert job.hold is not None
        try:
            with job.hold:
                work(job)
            job.state, job.error, job.hint = "done", None, None  # late, perhaps, but it worked
        except Stopped:
            self._took_too_long(job)
        except StealthError as exc:
            job.state, job.error, job.hint = "failed", exc.message, exc.hint
            if isinstance(exc, DatabaseKeyError):
                job.hint = unlock_hint(workspace.store)
        except Exception:
            log.exception("background job failed")
            job.state = "failed"
            job.error = "Something went wrong inside Stealth."
            job.hint = "Details were saved to Stealth's log. The Help page shows how to send them."
        finally:
            job.late = False

    def wait(self, job_id: str, timeout: float = 30.0) -> Job:
        """Block until a job finishes. For tests."""
        deadline = time.monotonic() + timeout
        job = self._jobs[job_id]
        while job.state == "running":
            if time.monotonic() > deadline:
                raise TimeoutError(job.title)
            time.sleep(0.02)
        return job
