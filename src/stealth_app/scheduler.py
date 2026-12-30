"""Running by itself: one cycle a day for each person, with catch-up after the computer was off.

The agent starts this when it starts. Every few minutes it looks at each profile: if today's
automatic check hasn't happened, and either it's past the chosen hour or a whole day was missed,
it runs a cycle. That's the same cycle as the "Check now" button: it reads replies, chases late
companies with formal complaints, and sends only letters the person has already approved.

It never touches the demo, never runs two things at once (it takes the same lock as the buttons),
and tells the person through the tray when something needs them.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from stealth import addresses, alerts, backup, cycle
from stealth.backup import BackupStore
from stealth.breaches import store as breach_store
from stealth.breaches.provider import BreachKeyError, BreachProvider
from stealth.core import clock
from stealth.core.errors import MailAuthError, MailConnectionError, StealthError
from stealth.core.logging_scrub import add_known_values
from stealth.core.watch import READING, Stopped
from stealth.profiles.models import Settings
from stealth.profiles.store import Profile
from stealth_app import monthly, tasks, updates, views
from stealth_app.turn import STUCK_AFTER, Hold
from stealth_app.workspace import BACKUP_PATIENCE, Workspace, watch_for

log = logging.getLogger("stealth.scheduler")

TICK_SECONDS = 300  # how often to look; a check is due at most once a day
STARTUP_GRACE = timedelta(seconds=90)  # let the network come up after the computer starts
RETRY_AFTER = timedelta(minutes=30)  # after "couldn't connect", before trying again
LOOK_AFTER_SECONDS = 60  # how often to see whether the thread doing all this has got stuck

Notify = Callable[[str, str], None]  # (title, message)


def local_now() -> datetime:
    """Now, in this computer's own time zone: "9am" means 9am on the clock on the wall."""
    return clock.now().astimezone()


def is_due(settings: Settings, now: datetime) -> bool:
    """Whether today's automatic check should run now."""
    if not settings.auto_run:
        return False
    if settings.last_auto_run is None:
        return True  # newly set up: check straight away
    last = datetime.fromisoformat(settings.last_auto_run).astimezone(now.tzinfo).date()
    today = now.date()
    if last >= today:
        return False
    missed_a_day = last < today - timedelta(days=1)
    return now.hour >= settings.auto_run_hour or missed_a_day


COULDNT_FINISH = "Stealth couldn't finish checking for replies. It will try again."


@dataclass
class Outcome:
    profile_id: str
    name: str
    ran: bool
    result: str
    needs_you: int = 0
    notify: bool = False


class Scheduler:
    def __init__(
        self,
        workspace: Workspace,
        notify: Notify | None = None,
        now: Callable[[], datetime] = local_now,
        check_updates: Callable[[], updates.CheckResult] | None = None,
        update_state: Callable[[], updates.UpdateState] = updates.load,
        breach_provider: Callable[[str], BreachProvider] | None = None,
        backups: Callable[[Profile], BackupStore] | None = None,
    ) -> None:
        self.workspace = workspace  # always the real one: the demo looks after itself
        self.notify = notify or (lambda _title, _message: None)
        self.now = now
        # None in tests: only the running app goes online to check for updates.
        self.check_updates = check_updates
        self.update_state = update_state
        # Updates are looked for at every launch, not just daily. If the network isn't up yet
        # (Stealth can start with the computer), once more after the start-up grace.
        self._launch_checks_left = 2 if check_updates is not None else 0
        # None in tests too: given an API key, makes the provider that checks Have I Been Pwned.
        self.breach_provider = breach_provider
        self._breach_retry_at: dict[str, datetime] = {}
        # None in tests too: opens Stealth's backup folder in the profile's Google Drive.
        self.backups = backups
        self.started = now()
        self._retry_at: dict[str, datetime] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._hold: Hold | None = None  # the turn that thread has, or last had
        self._retired: set[threading.Thread] = set()  # stuck, and replaced

    # Running in the background -------------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="stealth-scheduler", daemon=True)
        self._thread.start()
        threading.Thread(target=self._look_after, name="stealth-look-after", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _look_after(self) -> None:
        while not self._stop.wait(LOOK_AFTER_SECONDS):
            self.replace_if_stuck()

    def replace_if_stuck(self) -> bool:
        """If the thread doing the checks never comes back from one, another takes over, so the
        next day's check still happens. The stuck one can't send anything more: its turn has
        gone, which it finds out before its next email, and then it ends."""
        hold, thread = self._hold, self._thread
        if hold is None or thread is None:
            return False
        hold.free_if_stuck()
        if not hold.stuck or not thread.is_alive():
            return False
        log.warning("the daily check got stuck: another thread takes over")
        self._retired.add(thread)
        self._hold = None
        if hold.whose is not None:
            self._retry_at[hold.whose] = self.now() + RETRY_AFTER
        self._thread = threading.Thread(target=self._loop, name="stealth-scheduler", daemon=True)
        self._thread.start()
        return True

    def _is_retired(self) -> bool:
        return threading.current_thread() in self._retired

    def _take(self, *, patience: float | None = STUCK_AFTER, alone: bool = False) -> Hold | None:
        hold = self.workspace.lock.take(patience=patience, alone=alone)
        if threading.current_thread() is self._thread:
            self._hold = hold
        return hold

    @property
    def update_check_pending(self) -> bool:
        """Whether this launch's look for updates is still to come, so the window can wait."""
        return self._launch_checks_left > 0 and self.update_state().enabled

    def _loop(self) -> None:
        self._save_off()
        self._updates(self.now())
        self._stop.wait(STARTUP_GRACE.total_seconds())
        while not self._stop.is_set() and not self._is_retired():
            try:
                self.tick()
            except Exception:  # one bad tick must not end daily checks for good
                log.exception("scheduled check failed")
            self._stop.wait(TICK_SECONDS)

    def _save_off(self) -> None:
        """Autopilot switched off as Stealth was closing, or while the database was busy, is
        only a file beside the database: save the setting itself as soon as can be."""
        try:
            for profile_id in self.workspace.store.list_ids():
                with self.workspace.store.open(profile_id) as profile:
                    if profile.autopilot_held_off():
                        profile.settle_autopilot_off()
        except Exception as exc:  # it is off all the same, and the next look tries again
            log.info("couldn't save that Autopilot is off yet: %s", type(exc).__name__)

    # One look at every profile -------------------------------------------------------------

    def tick(self, *, force: bool = False) -> list[Outcome]:
        """Run the check for every profile that's due (or all of them, with `force`)."""
        now = self.now()
        if not force and now - self.started < STARTUP_GRACE:
            return []
        self._save_off()
        self._updates(now)
        outcomes = []
        for profile_id in self.workspace.store.list_ids():
            if not force and now < self._retry_at.get(profile_id, now):
                continue
            try:
                outcome = self._check(profile_id, now, force=force)
            except StealthError as exc:  # it won't open: the others still have their checks
                log.warning("a profile couldn't be checked: %s", exc.message)
                outcomes.append(Outcome(profile_id, "", False, exc.message))
                continue
            except Exception as exc:  # one profile's trouble is never another's
                log.warning("scheduled check failed: %s", type(exc).__name__)
                outcome = self._failed(profile_id, now)
            if outcome.ran and outcome.notify:
                self.notify(f"Stealth: {outcome.name}", outcome.result)
            outcomes.append(outcome)
            if self._is_retired():
                break  # another thread does the rest
            self._announce_report(profile_id)
            self._check_breaches(profile_id, now)
            self._back_up(profile_id, now)
            self._announce_alerts(profile_id)
        return outcomes

    def _failed(self, profile_id: str, now: datetime) -> Outcome:
        """Something nobody foresaw stopped this profile's check. Say so once where its last
        check is shown, and try again later: today's check isn't used up."""
        self._retry_at[profile_id] = now + RETRY_AFTER
        name, new = "", False
        try:
            hold = self._take()
            if hold is not None:
                with hold, self.workspace.store.open(profile_id) as profile:
                    name = profile.person().display_name
                    new = profile.settings().last_auto_result != COULDNT_FINISH
                    profile.save_settings(last_auto_result=COULDNT_FINISH)
        except Exception as exc:  # it may be the profile itself that can't be opened
            log.warning("couldn't say that a check failed: %s", type(exc).__name__)
        if new:
            self.notify(f"Stealth: {name}", COULDNT_FINISH)
        return Outcome(profile_id, name, False, COULDNT_FINISH)

    def _back_up(self, profile_id: str, now: datetime) -> None:
        """The weekly encrypted backup to Google Drive. A failure says so once, then retries."""
        if self.backups is None:
            return
        hold = self._take(patience=BACKUP_PATIENCE)
        if hold is None:
            return  # busy: the next tick will do it
        try:
            with hold, self.workspace.store.open(profile_id) as profile:
                if not backup.due(profile, now):
                    return
                hold.say("Backing up to Google Drive")
                try:
                    backup.back_up(profile, self.backups(profile))
                except MailAuthError as exc:
                    if alerts.open_alerts(profile, "backup:"):
                        return  # already said, and not dismissed yet
                    alerts.add_alert(
                        profile,
                        "backup:permission",
                        title="Backups to Google Drive have stopped",
                        message=f"{exc.message} {exc.hint or ''}".strip(),
                        link="/settings#mail-h",
                    )
                except StealthError as exc:
                    log.info("backup didn't finish: %s", exc.message)
        except Exception:  # a backup must never stop the daily checks
            log.exception("backup failed")

    def _check_breaches(self, profile_id: str, now: datetime) -> None:
        """Check Have I Been Pwned when it's due. New breaches become alerts for the tray."""
        if self.breach_provider is None or now < self._breach_retry_at.get(profile_id, now):
            return
        hold = self._take()
        if hold is None:
            return  # busy: the next tick will do it
        try:
            with hold, self.workspace.store.open(profile_id) as profile:
                if not breach_store.due(profile, now):
                    return
                hold.say("Checking for data breaches")
                key = breach_store.api_key(profile)
                assert key is not None  # due() checked
                provider = self.breach_provider(key)
                try:
                    breach_store.run_check(profile, provider, sleep=self.workspace.sleep)
                except BreachKeyError as exc:
                    # Retrying won't help until the key is fixed: say so once a cycle.
                    profile.save_settings(
                        last_breach_check=now.isoformat(), last_breach_result=exc.message
                    )
                    alerts.add_alert(
                        profile,
                        "breach-check:key",
                        title="Breach checks have stopped",
                        message=f"{exc.message} {exc.hint or ''}".strip(),
                        link="/protect#breaches",
                    )
                except StealthError as exc:
                    # Often just no internet: try again soon, without using up this cycle.
                    self._breach_retry_at[profile_id] = now + RETRY_AFTER
                    log.info("breach check didn't finish: %s", exc.message)
                else:
                    self._breach_retry_at.pop(profile_id, None)
        except Exception:  # a breach check must never stop the daily checks
            log.exception("breach check failed")

    def _announce_alerts(self, profile_id: str) -> None:
        """Raise reminders that are due, and show each new alert in the tray once."""
        hold = self._take()
        if hold is None:
            return  # busy: the next tick will do it
        try:
            with hold, self.workspace.store.open(profile_id) as profile:
                alerts.raise_due(profile, views.today_for(profile))
                new = alerts.to_notify(profile)
                alerts.mark_notified(profile, [a.id for a in new])
                name = profile.person().display_name
        except Exception:  # a reminder must never stop the daily checks
            log.exception("couldn't check reminders")
            return
        if len(new) == 1:
            self.notify(f"Stealth: {name}", f"{new[0].title}. {new[0].message}")
        elif new:
            self.notify(
                f"Stealth: {name}",
                f"{len(new)} new reminders and alerts. Open Stealth to see them.",
            )

    def _updates(self, now: datetime) -> None:
        """At launch and once a day, look for a newer app and broker list. Never raises."""
        if self.check_updates is None:
            return
        try:
            state = self.update_state()
            launching = state.enabled and self._launch_checks_left > 0
            if not launching and not updates.due(state, now):
                return
            result = self.check_updates()
        except Exception:
            log.exception("update check failed")
            self._launch_checks_left = max(0, self._launch_checks_left - 1)
            return
        # Last, so the window doesn't stop waiting before the result is saved.
        self._launch_checks_left = 0 if result.ok else max(0, self._launch_checks_left - 1)
        if result.list_updated:
            self.workspace.forget_brokers()
        # Each launch mentions it again until it's installed; the daily check, only once.
        new_app = updates.newer_app(result.state) if launching else result.new_app
        if new_app:
            self.notify("Stealth update", f"Stealth {new_app} is out. Open Stealth to install it.")

    def _announce_report(self, profile_id: str) -> None:
        """Once a month, say that last month's report is ready. Only once, even across restarts."""
        hold = self._take()
        if hold is None:
            return  # busy: the next tick will do it
        try:
            with hold, self.workspace.store.open(profile_id) as profile:
                month = monthly.last_finished(profile)
                if month is None or profile.settings().last_report_month == month.key:
                    return
                profile.save_settings(last_report_month=month.key)
                name = profile.person().display_name
        except Exception:  # a report notice must never stop the daily checks
            log.exception("couldn't check for a monthly report")
            return
        self.notify(
            f"Stealth: {name}",
            f"Your {month.label} report is ready. Open Stealth and go to Reports to read it.",
        )

    def _check(self, profile_id: str, now: datetime, *, force: bool) -> Outcome:
        # Not in a gap in something else: that would be two lots of letters at once.
        hold = self._take(alone=True)
        if hold is None:
            return Outcome(profile_id, "", False, "Busy with something else; trying again soon.")
        with hold, self.workspace.store.open(profile_id) as profile:
            person = profile.person()
            add_known_values([*person.names, *person.addresses, person.display_name])
            name = person.display_name
            settings = profile.settings()
            if settings.setting_up:
                return Outcome(profile_id, name, False, "Setup is not finished.")
            if not force and not is_due(settings, now):
                return Outcome(profile_id, name, False, "Not due.")
            if profile.mail_account() is None:
                return Outcome(profile_id, name, False, "No email connected.")
            hold.say(READING)
            try:
                transport, mailbox = self.workspace.mail(profile)
                report = cycle.run_cycle(
                    profile,
                    self.workspace.brokers(),
                    transport,
                    mailbox,
                    sleep=self.workspace.sleep,
                    hold_for_approval=True,
                    make_window=self.workspace.form_window,
                    mail_for=self.workspace.mail_for,
                    lookups=addresses.Lookups(
                        fetch=self.workspace.fetch, blocklist=self.workspace.blocklist()
                    ),
                    watch=watch_for(self.workspace, hold, profile),
                )
                hold.check()  # before anything about it is saved
            except Stopped as exc:
                # It got stuck and was let go of. Don't use up today's check; try again later.
                self._retry_at[profile_id] = now + RETRY_AFTER
                log.warning("scheduled check was let go of")
                return Outcome(profile_id, name, False, exc.message)
            except MailConnectionError as exc:
                # Often just no internet yet. Don't use up today's check; try again later.
                self._retry_at[profile_id] = now + RETRY_AFTER
                log.info("scheduled check couldn't connect: %s", exc.message)
                return Outcome(profile_id, name, False, exc.message)
            except MailAuthError as exc:
                if hold.stuck:  # as below: it was let go of before this came back
                    self._retry_at[profile_id] = now + RETRY_AFTER
                    return Outcome(profile_id, name, False, exc.message)
                # Retrying won't help until the person fixes the password: say so once a day.
                result = f"Couldn't sign in to your email. {exc.hint or exc.message}"
                profile.save_settings(last_auto_run=now.isoformat(), last_auto_result=result)
                return Outcome(profile_id, name, True, result, notify=True)
            except StealthError as exc:
                if hold.stuck:  # it failed after being let go of: nothing to say about today
                    self._retry_at[profile_id] = now + RETRY_AFTER
                    return Outcome(profile_id, name, False, exc.message)
                result = f"Couldn't finish today's check: {exc.message}"
                profile.save_settings(last_auto_run=now.isoformat(), last_auto_result=result)
                return Outcome(profile_id, name, True, result, notify=True)
            needs = tasks.count(tasks.for_profile(profile, brokers=self.workspace.brokers()))
            result = summary_line(report, needs)
            self._retry_at.pop(profile_id, None)
            inbox = report.inbox
            news = bool(
                inbox.replies
                or inbox.resolved
                or inbox.bounces
                or inbox.doubtful  # nothing goes to that company until they answer
                or inbox.set_aside
                or report.ico_ready
            )
            if report.stopped:
                # Today's check isn't done: the next look runs an ordinary one, as things are now.
                return Outcome(profile_id, name, True, f"{report.stopped} {result}", needs, news)
            if report.in_doubt:  # the line dropped: as when it can't connect, the rest soon
                self._retry_at[profile_id] = now + RETRY_AFTER
                return Outcome(profile_id, name, True, result, needs, news)
            profile.save_settings(last_auto_run=now.isoformat(), last_auto_result=result)
            return Outcome(profile_id, name, True, result, needs, news)


def summary_line(report: cycle.CycleReport, needs_you: int) -> str:
    """One calm sentence for the tray and the Settings page."""
    parts = []
    if report.inbox.resolved:
        settled = [name for name, _meaning in report.inbox.resolved]
        parts.append(f"{len(settled)} repl{'y' if len(settled) == 1 else 'ies'} read and recorded")
    if report.inbox.verified:
        parts.append(views.plural(len(report.inbox.verified), "confirmation link") + " opened")
    if report.to_read:
        n = len(report.to_read)
        parts.append(f"{n} new repl{'y' if n == 1 else 'ies'} to read")
    if report.inbox.bounces:
        parts.append(views.plural(len(report.inbox.bounces), "email") + " didn't arrive")
    if report.inbox.doubtful:
        parts.append(views.plural(len(report.inbox.doubtful), "email") + " may not have arrived")
    if report.inbox.unreadable:
        parts.append(views.plural(report.inbox.unreadable, "email") + " couldn't be read")
    if report.inbox.unfinished:
        parts.append(
            views.plural(report.inbox.unfinished, "email") + " will be tried again next time"
        )
    if report.autopilot_sent:
        parts.append(f"{len(report.autopilot_sent)} sent by Autopilot")
    if report.followups:
        parts.append(views.plural(len(report.followups), "follow-up") + " sent by Autopilot")
    if report.email_followups:
        told = views.plural(len(report.email_followups), "email")
        parts.append(f"{told} sent about your other addresses")
    found = len(report.addresses.readdressed) + len(report.addresses.redirected)
    if found:
        parts.append(f"{found} new address(es) found by Autopilot")
    if report.reach.switched:
        parts.append(
            views.plural(len(report.reach.switched), "request")
            + " emailed by Autopilot in place of a web form"
        )
    # Only letters the person said yes to are "approved": not the ones Autopilot lined up.
    by_autopilot = {
        *report.autopilot_sent,
        *report.addresses.readdressed,
        *report.addresses.redirected,
        *report.reach.switched,
    }
    approved = [name for name in report.send.sent if name not in by_autopilot]
    if approved:
        parts.append(views.plural(len(approved), "approved letter") + " sent")
    if report.complaints:
        parts.append(views.plural(len(report.complaints), "formal complaint") + " sent")
    if report.complaints_waiting:
        parts.append(
            views.plural(len(report.complaints_waiting), "complaint") + " waiting for your OK"
        )
    if report.ico_ready:
        parts.append(f"{len(report.ico_ready)} ready for the ICO")
    parts.extend(line.rstrip(".") for line in report.form_lines)
    if not parts:
        parts.append("Nothing new")
    line = ", ".join(parts)
    line = line[0].upper() + line[1:]
    if needs_you:
        line += f". {needs_you} things need you" if needs_you > 1 else ". 1 thing needs you"
    return " ".join([line + ".", *report.warnings()])
