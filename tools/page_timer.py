# ruff: noqa: E402 - src/ has to be on the path before Stealth can be imported
"""Measure how fast the app's pages are, on a made-up profile from `tools/big_profile.py`.

    python tools/page_timer.py C:/somewhere/big --out C:/somewhere/times.json     # everything
    python tools/page_timer.py C:/somewhere/big --counts-only                     # no timings
    python tools/page_timer.py C:/somewhere/big --only window --runs 3
    python tools/page_timer.py C:/somewhere/big --profile brokers                 # where time goes

Four measurements, all by default:

server         Each page asked for over HTTP. First with nothing in the way, for the time to the
               last byte; then again with every database statement counted and timed, and the
               opening of the profile (key, `migrate`, the person's names) kept apart from the
               page's own work.
server-check   The same times while daily checks run on the profile, in the same program.
window         What a person feels. The app's real window (pywebview, so WebView2 on Windows) is
               opened, its links are clicked with a real pointer press, and the time runs from
               the pointer going down to the first frame painted with the new page's heading.
window-check   The same while daily checks run.

In the window, "shown" is that first frame, and "solid" is the first with the heading at full
strength: when the new page has finished fading in over the old one, or the dimmed old page has
given way to it. (The sidebar's highlight may slide a little longer.) A page may come as a new
document or be put in place of the old one: both are timed the same way, so a build from before
that change and one from after can be compared. "same_document" in the results says which it was,
and "marked" is when the sidebar's link first showed as chosen, for clicks there. All come from
the page's own clock, so this tool's speed doesn't matter. The mouse button is let go at once: a
person holds it for about 80 ms more, which `--hold 80` adds. Leave the window uncovered while it
runs: a covered window stops painting.

If the window can't be driven, the same is measured in Edge and marked "Edge (fallback)";
`--edge` asks for that.

Everything happens on a copy of the profile, on its own last day, so the profile stays as it was.
The key comes from a file here, not Windows' password store, so that part of opening a profile
is quicker than in the real app; the number of times it is read is right.
"""

from __future__ import annotations

import argparse
import cProfile
import functools
import http.client
import json
import os
import platform
import pstats
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for _folder in (str(ROOT), str(ROOT / "src")):
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

import sqlcipher3

from stealth.cases.state import Status, all_cases, find_case
from stealth.core import clock, paths
from stealth.devmail.servers import LocalImap, LocalSmtp, reply_to
from stealth.profiles import store as profile_store
from stealth_app import runtime
from stealth_app.scheduler import Scheduler
from stealth_app.server import COOKIE, RunningServer, start_server
from tools import big_profile

MODES = ("server", "server-check", "window", "window-check")
SIDEBAR = {
    "Dashboard": "/",
    "Requests": "/cases",
    "Data brokers": "/brokers",
    "Exposure": "/scan",
    "Protect yourself": "/protect",
    "Needs you": "/needs",
    "Reports": "/reports",
    "Settings": "/settings",
    "Help": "/help",
}


# A copy of the profile, and the app on it ----------------------------------------------------


@dataclass
class Running:
    made: big_profile.MadeUp
    workspace: big_profile.MadeUpWorkspace
    server: RunningServer
    smtp: LocalSmtp
    imap: LocalImap


@contextmanager
def app_on(home: Path) -> Iterator[Running]:
    """The app's own server on a throwaway copy of the made-up profile, on its last day."""
    big_profile.read(home)  # refuses anything this tool's partner didn't make
    folder = Path(tempfile.mkdtemp(prefix="page-timer-"))
    saved = os.environ.get(paths.HOME_ENV)
    try:
        shutil.copytree(home, folder / "copy")
        made = big_profile.read(folder / "copy")
        os.environ[paths.HOME_ENV] = str(made.home)
        with (
            clock.frozen_at(made.noon),
            LocalSmtp() as smtp,
            LocalImap(big_profile.PASSWORD) as imap,
        ):
            workspace = made.workspace(smtp, imap)
            server = start_server(workspace=workspace)
            try:
                yield Running(made, workspace, server, smtp, imap)
            finally:
                server.stop()
                workspace.close()
    finally:
        if saved is None:
            os.environ.pop(paths.HOME_ENV, None)
        else:
            os.environ[paths.HOME_ENV] = saved
        if not paths.remove_folder(folder):
            print(f"Couldn't remove {folder}. It holds only made-up data.", file=sys.stderr)


def pages(app: Running) -> dict[str, str]:
    """The pages to measure: name to path. The company is the same one whatever the size."""
    company = big_profile.companies(app.made.companies)[min(1, app.made.companies - 1)].broker.id
    with app.workspace.store.open() as profile:
        case = find_case(profile.conn, company)
        message = profile.conn.execute(
            "SELECT max(id) FROM message WHERE case_id = ?", (case.id,)
        ).fetchone()[0]
    month = app.made.today.replace(day=1)
    month = month.replace(year=month.year - (month.month == 1), month=(month.month - 2) % 12 + 1)
    return {
        **SIDEBAR,
        "A company": f"/cases/{company}",
        "A message": f"/cases/{company}/messages/{message}",
        "Needs you, one by one": "/needs/one",
        "Activity": "/activity",
        "A monthly report": f"/reports/monthly/{month:%Y-%m}",
        "Your details": "/details",
        "People": "/people",
        "Letters to approve": "/approve",
        "Sent automatically": "/sent-automatically",
        "Add a company": "/companies/add",
        "Old accounts": "/old-accounts",
        "Recovery": "/recovery",
    }


class Client:
    """Asks for pages over one kept-open connection, as the window does."""

    def __init__(self, server: RunningServer) -> None:
        self.connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=60)
        self.headers = {"Cookie": f"{COOKIE}={server.token}"}

    def get(self, path: str) -> tuple[float, bytes]:
        """How long the page took to the last byte, in milliseconds, and the page."""
        began = time.perf_counter()
        self.connection.request("GET", path, headers=self.headers)
        response = self.connection.getresponse()
        body = response.read()
        took = (time.perf_counter() - began) * 1000
        if response.status != 200:
            raise RuntimeError(f"{path} answered {response.status}")
        return took, body


# Counting ------------------------------------------------------------------------------------


@dataclass
class Tally:
    """What one request did. Times are in milliseconds."""

    queries: int = 0
    query_ms: float = 0.0
    opening_queries: int = 0  # of `queries`, those before the page's own work
    openings: int = 0
    opening_ms: float = 0.0
    key_reads: int = 0
    key_ms: float = 0.0
    unlock_ms: float = 0.0  # `open_db`: connect, key, first read
    migrate_ms: float = 0.0
    statements: Counter[str] = field(default_factory=Counter)


class Counting:
    """Counts and times every statement on every connection the store opens, from outside.

    The store's connections are made with a subclass that notes each call. Only requests are
    counted: a daily check on another thread is left out by naming the thread in `ignore`."""

    def __init__(self) -> None:
        self.tally = Tally()
        self.opening = 0
        self.ignore: set[int] = set()

    def _counts(self) -> bool:
        return threading.get_ident() not in self.ignore

    def timed(self, attribute: str, call: Callable[[], Any], *, statement: str = "") -> Any:
        if not self._counts():
            return call()
        if statement:
            self.tally.queries += 1
            self.tally.opening_queries += bool(self.opening)
            self.tally.statements[" ".join(statement.split())] += 1
        began = time.perf_counter()
        try:
            return call()
        finally:
            took = (time.perf_counter() - began) * 1000
            setattr(self.tally, attribute, getattr(self.tally, attribute) + took)

    def _connection_class(self) -> type:
        count = self.timed

        class CountedCursor(sqlcipher3.Cursor):  # type: ignore[misc]
            def execute(self, sql: str, *args: Any) -> Any:
                return count("query_ms", lambda: super(CountedCursor, self).execute(sql, *args),
                             statement=sql)  # fmt: skip

            def executemany(self, sql: str, *args: Any) -> Any:
                return count("query_ms", lambda: super(CountedCursor, self).executemany(sql, *args),
                             statement=sql)  # fmt: skip

            def executescript(self, sql: str) -> Any:
                return count("query_ms", lambda: super(CountedCursor, self).executescript(sql),
                             statement=sql)  # fmt: skip

            def fetchone(self) -> Any:
                return count("query_ms", super().fetchone)

            def fetchall(self) -> Any:
                return count("query_ms", super().fetchall)

            def __next__(self) -> Any:
                return count("query_ms", super().__next__)

        class CountedConnection(sqlcipher3.Connection):  # type: ignore[misc]
            # `connection.execute` makes its cursor through this too.
            def cursor(self, factory: type = CountedCursor) -> Any:
                return super().cursor(factory)

        return CountedConnection

    @contextmanager
    def on(self, store: profile_store.ProfileStore) -> Iterator[Counting]:
        connect, open_db, migrate = sqlcipher3.connect, profile_store.open_db, profile_store.migrate
        read_key, open_profile = store.secrets.get, store.open

        @contextmanager
        def opened(*args: Any, **kwargs: Any) -> Iterator[Any]:
            if not self._counts():
                with open_profile(*args, **kwargs) as profile:
                    yield profile
                return
            self.opening += 1
            self.tally.openings += 1
            began = time.perf_counter()
            opening = open_profile(*args, **kwargs)
            try:
                profile = opening.__enter__()
            finally:
                self.opening -= 1
                self.tally.opening_ms += (time.perf_counter() - began) * 1000
            try:
                yield profile
            except BaseException:
                if not opening.__exit__(*sys.exc_info()):
                    raise
            else:
                opening.__exit__(None, None, None)

        def key(name: str) -> str | None:
            self.tally.key_reads += self._counts()
            found: str | None = self.timed("key_ms", lambda: read_key(name))
            return found

        sqlcipher3.connect = functools.partial(connect, factory=self._connection_class())
        profile_store.open_db = lambda path, k: self.timed("unlock_ms", lambda: open_db(path, k))
        profile_store.migrate = lambda conn: self.timed("migrate_ms", lambda: migrate(conn))
        store.secrets.get = key  # type: ignore[method-assign]
        store.open = opened  # type: ignore[method-assign, assignment]
        try:
            yield self
        finally:
            sqlcipher3.connect = connect
            profile_store.open_db, profile_store.migrate = open_db, migrate
            del store.secrets.get, store.open  # type: ignore[attr-defined]

    def one(self, ask: Callable[[], Any]) -> Tally:
        self.tally = Tally()
        ask()
        return self.tally


def count_queries(home: Path) -> dict[str, Tally]:
    """What each page asks of the database. The same on any machine, busy or not."""
    with app_on(home) as app:
        listed, client, counting = pages(app), Client(app.server), Counting()
        for path in listed.values():  # the first look at a page can settle things once a day
            client.get(path)
        with counting.on(app.workspace.store):
            return {
                name: counting.one(functools.partial(client.get, path))
                for name, path in listed.items()
            }


# A daily check that keeps going ---------------------------------------------------------------


class Checking:
    """Real daily checks on the profile, one after another, on their own thread.

    Each round, a few settled companies come due for a repeat request, and the last round's
    companies answer. Then the app's own scheduler runs its check with the workspace's lock held:
    it reads the replies, writes to the database and sends letters, with `gap` seconds between
    letters. The app waits 20, so this is a busier check than a real one."""

    def __init__(self, app: Running, letters: int = 3, gap: float = 2.0) -> None:
        self.app, self.letters, self.gap = app, letters, gap
        self.rounds = self.sent = 0
        self.failure: BaseException | None = None
        self.thread_id = 0
        self._ready, self._stop = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, name="made-up-checks", daemon=True)

    def __enter__(self) -> Checking:
        with self.app.workspace.store.open() as profile:
            profile.save_settings(daily_send_limit=100_000)
        # The app sleeps its 20 seconds in short pieces, giving way between them: each is cut down
        # in proportion, so that a whole gap comes to `gap`.
        self.app.workspace.pause = lambda piece: self._stop.wait(self.gap * piece / 20) and None
        self._thread.start()
        if not self._ready.wait(120):
            self._stop.set()
            raise RuntimeError(f"the daily check didn't start: {self.failure}")
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(120)
        if self.failure is not None:
            raise RuntimeError("the daily check stopped during the measurements") from self.failure

    def _run(self) -> None:
        self.thread_id = threading.get_ident()
        scheduler = Scheduler(self.app.workspace, notify=None)
        try:
            while not self._stop.is_set():
                self._next_round()
                before = len(self.app.smtp.delivered)
                for outcome in scheduler.tick(force=True):
                    if not outcome.ran or outcome.result.startswith("Couldn't"):
                        raise RuntimeError(outcome.result)
                self.sent += len(self.app.smtp.delivered) - before
                self.rounds += 1
                self._ready.set()
        except BaseException as exc:
            self.failure = exc

    def _next_round(self) -> None:
        big_profile.put_away(self.app.imap)
        for letter in self.app.smtp.delivered[-self.letters :] if self.rounds else ():
            text = big_profile.TEXTS["deleted"] + big_profile.SIGN_OFF
            answer = reply_to(letter.data, letter.recipients[0], text, day=clock.now())
            self.app.imap.add(answer)
        today = self.app.made.today.isoformat()
        with self.app.workspace.lock, self.app.workspace.store.open() as profile:
            settled = [
                case.id
                for case in all_cases(profile.conn)
                if case.status in (Status.REMOVED, Status.NO_DATA) and case.contact
            ]
            for case_id in settled[: self.letters]:
                profile.conn.execute(
                    "UPDATE cases SET next_action_on = ? WHERE id = ?", (today, case_id)
                )


# Mode 1: the server ----------------------------------------------------------------------------


def summary(values: list[float]) -> dict[str, float]:
    return {"median": round(statistics.median(values), 1), "worst": round(max(values), 1)}


def measure_server(home: Path, runs: int, *, checking: bool, gap: float) -> dict[str, Any]:
    with app_on(home) as app:
        listed, client, counting = pages(app), Client(app.server), Counting()
        for path in listed.values():
            client.get(path)
        check = Checking(app, gap=gap) if checking else None
        times: dict[str, list[float]] = {name: [] for name in listed}
        tallies: dict[str, list[Tally]] = {name: [] for name in listed}
        size: dict[str, int] = {}

        def every_page() -> None:
            # Page after page, not one page ten times: a slow moment is then shared out.
            for _ in range(runs):
                for name, path in listed.items():
                    took, body = client.get(path)
                    times[name].append(took)
                    size[name] = len(body)
            with counting.on(app.workspace.store):
                for _ in range(min(runs, 5)):
                    for name, path in listed.items():
                        tallies[name].append(counting.one(functools.partial(client.get, path)))

        if check is None:
            every_page()
        else:
            with check:
                counting.ignore.add(check.thread_id)
                every_page()
        found: dict[str, Any] = {}
        for name, path in listed.items():
            each = tallies[name]
            middle = {
                key: round(statistics.median(getattr(t, key) for t in each), 1)
                for key in ("query_ms", "opening_ms", "key_ms", "unlock_ms", "migrate_ms")
            }
            last = each[-1]
            found[name] = {
                "path": path,
                "server_ms": summary(times[name]),
                "runs_ms": [round(t, 1) for t in times[name]],
                "queries": last.queries,
                "opening_queries": last.opening_queries,
                "openings": last.openings,
                "key_reads": last.key_reads,
                "html_bytes": size[name],
                **middle,
            }
        return {"pages": found, **_check_note(check)}


def _check_note(check: Checking | None) -> dict[str, Any]:
    return {} if check is None else {"checks_run": check.rounds, "letters_sent": check.sent}


# Mode 2: the window ----------------------------------------------------------------------------

# Runs in every page before the page's own scripts. A press is noted with the time of the pointer
# event itself. The new page counts as shown at the end of the first frame that is drawn with its
# address and its heading in place, whether it came as a new document or was swapped in.
WATCH = """
(() => {
  const KEY = 'page-timer';
  const wall = (t) => performance.timeOrigin + t;
  const heading = () => document.querySelector('main h1');
  let before = null, asked = false, watching = null, marked = null;

  // How see-through the heading is, with everything it is inside.
  function strength() {
    let all = 1;
    for (let e = heading(); e; e = e.parentElement) all *= Number(getComputedStyle(e).opacity);
    return all;
  }

  function frame() {
    return new Promise((done) => requestAnimationFrame(() => {
      const after = new MessageChannel();
      after.port1.onmessage = done;
      after.port2.postMessage(0);
    }));
  }

  function finish(start) {
    asked = true;
    if (watching) watching.disconnect();
    frame().then(async () => {
      const shown = wall(performance.now()) - start.at;
      let solid = shown;
      const moving = document.getAnimations()
        .filter((a) => (a.effect?.pseudoElement || '').startsWith('::view-transition-new(root)'));
      await Promise.allSettled(moving.map((a) => a.finished));
      if (moving.length) solid = wall(performance.now()) - start.at;
      while (strength() < 1) {
        await frame();
        solid = wall(performance.now()) - start.at;
      }
      sessionStorage.removeItem(KEY);
      window.__pageTimer = {id: start.id, shown, solid, marked: marked ?? shown,
        animations: moving.length, sameDocument: before !== null, path: location.pathname,
        heading: heading().textContent.trim(), visible: document.visibilityState};
    });
  }

  // The sidebar's own answer to the click: the link shown as chosen, before the page or with it.
  function mark(start) {
    if (marked !== null) return;
    const chosen = document.querySelector('.sidebar .nav a[aria-current="page"]');
    if (!start || !start.at || chosen?.getAttribute('href') !== start.to) return;
    marked = -1;
    frame().then(() => { marked = wall(performance.now()) - start.at; });
  }

  function look() {
    const start = JSON.parse(sessionStorage.getItem(KEY) || 'null');
    const h1 = heading();
    mark(start);
    if (asked || !start || !start.at || !h1 || location.pathname !== start.to) return;
    if (before && before.h1 === h1 && before.text === h1.textContent) return;
    finish(start);
  }

  function watch() {
    if (watching) watching.disconnect();
    watching = new MutationObserver(look);
    watching.observe(document, {childList: true, subtree: true, characterData: true,
      attributes: true, attributeFilter: ['aria-current']});
    look();
  }

  function begin(at) {
    const start = JSON.parse(sessionStorage.getItem(KEY) || 'null');
    if (!start || start.at) return;
    start.at = wall(at);
    sessionStorage.setItem(KEY, JSON.stringify(start));
    before = {h1: heading(), text: heading()?.textContent};
    asked = false;
    marked = null;
    watch();
  }

  window.__pageTimerBack = () => { begin(performance.now()); history.back(); };
  addEventListener('pointerdown', (e) => { if (e.isTrusted) begin(e.timeStamp); }, true);
  // A page kept whole by the browser and brought back is shown without being made again.
  addEventListener('pageshow', (e) => {
    if (e.persisted) { asked = false; before = null; watch(); }
  });
  watch();
})();
"""

WINDOW = """
import sys, webview
webview.settings['REMOTE_DEBUGGING_PORT'] = int(sys.argv[1])
from stealth_app.window import run_window
raise SystemExit(run_window())
"""


class CannotDrive(Exception):
    """The app's window didn't open, or gave no way in."""


@contextmanager
def _app_window(app: Running, playwright: Any) -> Iterator[Any]:
    """The app's window process, started as the launcher does (`agent.json`, then
    `window.run_window`), plus one thing: WebView2 is asked to listen for a debugger."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    runtime.write(runtime.AgentInfo(app.server.port, app.server.token, os.getpid()))
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    process = subprocess.Popen([sys.executable, "-c", WINDOW, str(port)], env=env)  # noqa: S603
    try:
        deadline = time.monotonic() + 45
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2).close()
                break
            except OSError:
                if process.poll() is not None:
                    raise CannotDrive(f"the window closed at once ({process.returncode})") from None
                if time.monotonic() > deadline:
                    raise CannotDrive("WebView2 never answered on its debugging port") from None
                time.sleep(0.2)
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        while not (found := [p for c in browser.contexts for p in c.pages]):
            if time.monotonic() > deadline:
                raise CannotDrive("the window has no page")
            time.sleep(0.2)
        page = found[0]
        page.wait_for_selector("main h1", timeout=30_000)
        yield page
    finally:
        # Only this process, which this tool started. WebView2's own go when it does.
        process.terminate()
        process.wait(30)


@contextmanager
def _edge(app: Running, playwright: Any) -> Iterator[Any]:
    browser = playwright.chromium.launch(channel="msedge", headless=False)
    try:
        page = browser.new_context(viewport={"width": 1084, "height": 721}).new_page()
        page.goto(app.server.login_url())
        yield page
    finally:
        browser.close()


class Clicker:
    def __init__(self, page: Any, base_url: str, hold: float) -> None:
        self.page, self.base_url, self.hold = page, base_url, hold
        self.number = 0
        page.context.add_init_script(WATCH)
        page.goto(base_url + "/")  # so the page showing has the script too

    def _expect(self, path: str) -> None:
        self.number += 1
        self.page.evaluate(
            "([id, to]) => sessionStorage.setItem('page-timer', JSON.stringify({id, to}))",
            [self.number, path],
        )

    def _result(self, path: str) -> dict[str, Any]:
        try:
            self.page.wait_for_function(
                "(id) => window.__pageTimer && window.__pageTimer.id === id",
                arg=self.number,
                polling=50,
                timeout=30_000,
            )
        except Exception as exc:
            raise RuntimeError(
                f"{path} was never seen to show. Was the window covered or made small?"
            ) from exc
        found: dict[str, Any] = self.page.evaluate("window.__pageTimer")
        self.page.wait_for_timeout(300)  # let it finish, as a person's glance would
        return found

    def click(self, path: str, *, inside: str) -> dict[str, Any]:
        link = self.page.locator(f'{inside} a[href="{path}"]').first
        link.scroll_into_view_if_needed()
        box = link.bounding_box()
        if box is None:
            raise RuntimeError(f"there is no link to {path} on {self.page.url}")
        mouse = self.page.mouse
        mouse.move(box["x"] + min(box["width"] / 2, 60), box["y"] + box["height"] / 2)
        self.page.wait_for_timeout(100)
        self._expect(path)
        mouse.down()
        if self.hold:
            self.page.wait_for_timeout(self.hold)
        mouse.up()
        return self._result(path)

    def back(self, path: str) -> dict[str, Any]:
        self._expect(path)
        self.page.evaluate("window.__pageTimerBack()")
        return self._result(path)


def journeys(listed: dict[str, str]) -> list[tuple[str, str, str, str]]:
    """(name, start page, link, which part of the page has it). An empty link means Back."""
    steps = [(name, "", path, ".sidebar") for name, path in SIDEBAR.items()]
    company, message = listed["A company"], listed["A message"]
    return [
        *steps,
        ("Requests to a company", "/cases", company, "main"),
        ("Back to Requests", "", "", "/cases"),
        ("A company to a message", company, message, "main"),
        ("Needs you to one by one", "/needs", "/needs/one", "main"),
        ("Reports to a month", "/reports", listed["A monthly report"], "main"),
        ("Settings to Your details", "/settings", "/details", "main"),
    ]


def measure_window(
    home: Path, runs: int, *, checking: bool, gap: float, hold: float, edge: bool
) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    with app_on(home) as app, sync_playwright() as playwright:
        listed = pages(app)
        if edge:
            return _clicks(app, _edge(app, playwright), "Edge (fallback)", listed, runs,
                           checking=checking, gap=gap, hold=hold)  # fmt: skip
        return _clicks(app, _app_window(app, playwright), "the app's window", listed, runs,
                       checking=checking, gap=gap, hold=hold)  # fmt: skip


def _clicks(
    app: Running, window: Any, name: str, listed: dict[str, str], runs: int,
    *, checking: bool, gap: float, hold: float,
) -> dict[str, Any]:  # fmt: skip
    with window as page:
        clicker = Clicker(page, app.server.base_url, hold)
        steps = journeys(listed)
        found: dict[str, list[dict[str, Any]]] = {step[0]: [] for step in steps}

        def every_step() -> None:
            for run in range(runs + 1):  # the first round fills the browser's cache: not kept
                for step, start, link, where in steps:
                    on = page.evaluate("location.pathname")
                    if on == link:  # the link to the page on show goes nowhere
                        start = "/help"
                    if start and on != start:
                        page.goto(app.server.base_url + start)
                        page.wait_for_timeout(300)
                    seen = clicker.click(link, inside=where) if link else clicker.back(where)
                    if run:
                        found[step].append(seen)

        check = Checking(app, gap=gap) if checking else None
        if check is None:
            every_step()
        else:
            with check:
                every_step()
        return {
            "measured_in": name,
            "browser": page.evaluate("navigator.userAgent"),
            "clicks": {
                step: {
                    "shown_ms": summary([s["shown"] for s in seen]),
                    "solid_ms": summary([s["solid"] for s in seen]),
                    "marked_ms": summary([s["marked"] for s in seen]),
                    "heading": seen[-1]["heading"],
                    "same_document": seen[-1]["sameDocument"],
                    "runs_ms": [round(s["shown"], 1) for s in seen],
                }
                for step, seen in found.items()
            },
            **_check_note(check),
        }


# Where one page's time goes ---------------------------------------------------------------------


def profile_page(home: Path, path: str, lines: int) -> None:
    """cProfile of the page's own function, on the thread that runs it."""
    import fastapi.routing

    real = fastapi.routing.run_in_threadpool
    profiler = cProfile.Profile()

    async def watched(func: Any, *args: Any, **kwargs: Any) -> Any:
        return await real(functools.partial(profiler.runcall, func, *args, **kwargs))

    with app_on(home) as app:
        client = Client(app.server)
        client.get(path)
        fastapi.routing.run_in_threadpool = watched  # type: ignore[assignment]
        try:
            client.get(path)
        finally:
            fastapi.routing.run_in_threadpool = real
    stats = pstats.Stats(profiler)
    for order in ("cumulative", "tottime"):
        stats.sort_stats(order).print_stats(lines)


# The report --------------------------------------------------------------------------------------


def machine_speed() -> float:
    """A fixed piece of work, in milliseconds: if it changes, so did the machine's other work."""

    def work() -> float:
        began = time.perf_counter()
        sum(n * n % 7 for n in range(400_000))
        return (time.perf_counter() - began) * 1000

    return round(statistics.median(work() for _ in range(7)), 1)


def show(results: dict[str, Any]) -> None:
    for mode, found in results["measurements"].items():
        print(f"\n{mode}" + (f", in {found['measured_in']}" if "measured_in" in found else ""))
        if "failed" in found:
            print(f"  not measured: {found['failed']}")
        elif "pages" in found:
            print(f"  {'':26}{'median':>8}{'worst':>8}{'queries':>9}{'in them':>9}"
                  f"{'opening':>9}{'HTML':>9}")  # fmt: skip
            for name, p in found["pages"].items():
                print(f"  {name:26}{p['server_ms']['median']:8.0f}{p['server_ms']['worst']:8.0f}"
                      f"{p['queries']:9}{p['query_ms']:9.0f}{p['opening_ms']:9.0f}"
                      f"{p['html_bytes'] / 1024:7.0f}KB")  # fmt: skip
        else:
            print(f"  {'':26}{'shown':>8}{'worst':>8}{'solid':>8}{'worst':>8}{'marked':>8}")
            for name, c in found["clicks"].items():
                print(f"  {name:26}{c['shown_ms']['median']:8.0f}{c['shown_ms']['worst']:8.0f}"
                      f"{c['solid_ms']['median']:8.0f}{c['solid_ms']['worst']:8.0f}"
                      f"{c['marked_ms']['median']:8.0f}")  # fmt: skip
        if "checks_run" in found:
            print(f"  {found['checks_run']} daily checks ran, {found['letters_sent']} letters sent")
    before, after = results["machine_speed_ms"]
    print(f"\nTimes are in ms. The same fixed work took {before} ms before and {after} ms after.")


def show_counts(home: Path) -> dict[str, Any]:
    print(f"{'':26}{'queries':>9}{'opening':>9}{'openings':>9}{'key reads':>10}")
    counts = count_queries(home)
    for name, t in counts.items():
        print(f"{name:26}{t.queries:9}{t.opening_queries:9}{t.openings:9}{t.key_reads:10}")
    return {
        name: {
            "queries": t.queries,
            "opening_queries": t.opening_queries,
            "openings": t.openings,
            "key_reads": t.key_reads,
            "statements": dict(t.statements.most_common()),
        }
        for name, t in counts.items()
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="a profile made by tools/big_profile.py")
    parser.add_argument("--out", type=Path, help="write everything measured here, as JSON")
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--only", choices=MODES, action="append", help="just this measurement")
    parser.add_argument("--counts-only", action="store_true", help="database queries, no timings")
    parser.add_argument("--profile", metavar="PATH", help="cProfile one page, such as brokers")
    parser.add_argument("--lines", type=int, default=30, help="how much of the profile to show")
    parser.add_argument("--hold", type=float, default=0, help="ms the mouse button stays down")
    parser.add_argument("--gap", type=float, default=2.0, help="seconds between a check's letters")
    parser.add_argument("--edge", action="store_true", help="use Edge, not the app's window")
    args = parser.parse_args()
    made = big_profile.read(args.folder)
    if args.profile:
        profile_page(args.folder, "/" + args.profile.lstrip("/"), args.lines)
        return 0
    results: dict[str, Any] = {
        "companies": made.companies,
        "today": made.today.isoformat(),
        "machine": platform.platform(),
        "python": platform.python_version(),
    }
    if args.counts_only:
        results["counts"] = show_counts(args.folder)
    else:
        before = machine_speed()
        results |= {"runs": args.runs, "hold_ms": args.hold, "letter_gap_s": args.gap}
        measured = results["measurements"] = {}
        for mode in args.only or MODES:
            checking = mode.endswith("-check")
            print(f"Measuring: {mode}", file=sys.stderr)
            if mode.startswith("server"):
                measured[mode] = measure_server(
                    args.folder, args.runs, checking=checking, gap=args.gap
                )
                continue
            click = functools.partial(
                measure_window, args.folder, args.runs, checking=checking, gap=args.gap,
                hold=args.hold,
            )  # fmt: skip
            try:
                measured[mode] = click(edge=args.edge)
            except CannotDrive as exc:
                print(f"The app's window couldn't be used: {exc}. Using Edge.", file=sys.stderr)
                measured[mode] = {**click(edge=True), "why_not_the_window": str(exc)}
        results["machine_speed_ms"] = [before, machine_speed()]
        show(results)
    if args.out:
        args.out.write_text(json.dumps(results, indent=1), encoding="utf-8")
        print(f"Written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
