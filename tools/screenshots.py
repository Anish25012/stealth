"""Screenshot every dashboard page in light and dark, from the demo, for the README and reviews.

    pip install playwright        # uses the Edge or Chrome already installed; no download
    python tools/screenshots.py                     # all pages into docs/screenshots
    python tools/screenshots.py --only overview,styleguide --out some/folder

It runs its own server on a throwaway data folder, so a real profile is never opened. Any console
error, failed request or Content-Security-Policy violation is reported, and makes it exit 1.
The same `capture` function backs the visual smoke test in tests/test_visual.py.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]

# (file name, path). The welcome page and the setup steps are taken first, before the demo starts;
# setup is walked through for real, against local mail servers on this computer. "message" and
# "job" are reached by following the app, not a fixed URL; "job" runs a cycle in the demo, so it
# goes last. "error" is a deliberate 400.
SETUP = [
    "setup",
    "setup-details",
    "setup-email",
    "setup-recovery",
    "setup-companies",
    "setup-finish",
]
BEFORE_DEMO = {"welcome", *SETUP, "setup-icloud", "settings-mailbox"}
# The demo's history starts about a month back, so last month has a full report.
_TODAY = datetime.now(ZoneInfo("Europe/London")).date()  # the demo seeds in UK time
_LAST_MONTH = (_TODAY.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
PAGES = [
    ("welcome", "/"),
    ("setup", "/setup"),
    ("setup-details", "/setup/details"),
    ("setup-email", "/setup/email"),
    ("setup-icloud", "/setup/email"),
    ("setup-recovery", "/setup/recovery"),
    ("setup-companies", "/setup/companies"),
    ("setup-finish", "/setup/finish"),
    ("settings-mailbox", "/settings/mailbox"),
    ("overview", "/"),
    ("companies", "/cases"),
    ("brokers", "/brokers"),
    ("activity", "/activity"),
    ("company", "/cases/chatty-data"),
    ("company-refused", "/cases/refusing-corp"),
    ("message", "/cases/chatty-data"),
    ("needs", "/needs"),
    ("approve", "/approve"),
    ("reports", "/reports"),
    ("report-month", f"/reports/monthly/{_LAST_MONTH}"),
    ("settings", "/settings"),
    ("form-review", "/needs"),
    ("people", "/people"),
    ("scan", "/scan"),
    ("protect", "/protect"),
    ("recovery", "/recovery"),
    ("incident", "/recovery/1"),
    ("old-accounts", "/old-accounts"),
    ("add-company", "/companies/add"),
    ("help", "/help"),
    ("details-follow-up", "/details"),
    ("details", "/details"),
    ("error", "/cases/no-such-company"),
    ("styleguide", "/styleguide"),
    ("job", "/"),
]
EXPECTED_STATUS = {"error": 400}
MAIL_PASSWORD = "local-only"  # noqa: S105 - the throwaway local test servers' password


def pages() -> list[tuple[str, str]]:
    """PAGES, less the setup screens and People when the setup wizard isn't part of the app,
    and less the web form's review page while filling in forms is held back."""
    from importlib.util import find_spec

    from stealth.forms import flow

    left_out = set() if flow.AVAILABLE else {"form-review"}
    if find_spec("stealth_app.setup_wizard") is None:
        left_out |= {*SETUP, "setup-icloud", "settings-mailbox", "people"}
    return [p for p in PAGES if p[0] not in left_out]


CHANNELS = ("msedge", "chrome", None)  # None: Playwright's own Chromium, if it's installed


@dataclass
class Shot:
    name: str
    theme: str
    path: str
    file: Path | None
    problems: list[str] = field(default_factory=list)
    background: str = ""  # the page's computed background colour, to prove the theme applied


@contextmanager
def demo_server() -> Iterator[object]:
    """A server with the style guide on, over a throwaway data folder. Restores the environment."""
    saved = {key: os.environ.get(key) for key in ("STEALTH_DEV", "STEALTH_HOME")}
    with tempfile.TemporaryDirectory(prefix="stealth-shots-") as tmp:
        os.environ["STEALTH_DEV"] = "1"
        os.environ["STEALTH_HOME"] = str(Path(tmp) / "default-home")
        from stealth.core.secrets import MemoryStore
        from stealth.profiles.store import ProfileStore
        from stealth_app.server import start_server
        from stealth_app.workspace import RealWorkspace

        server = start_server(
            workspace=RealWorkspace(ProfileStore(MemoryStore(), Path(tmp) / "home"))
        )
        try:
            yield server
        finally:
            server.stop()
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _unseen_form_window(server: object) -> None:
    """Have the demo fill its form in a browser window nobody sees.

    The window is a real one, for the person to watch. A machine with no screen (the Linux
    checks) can't open one, and the picture of the filled form never came."""
    from stealth.scan.assisted import SearchWindow

    unseen = SearchWindow(headless=True)
    server.dashboard.demo.search_window = lambda: unseen  # type: ignore[attr-defined]


def _browser(playwright: object) -> object:
    errors = []
    for channel in CHANNELS:
        try:
            options = {"channel": channel} if channel else {}
            return playwright.chromium.launch(**options)  # type: ignore[attr-defined]
        except Exception as exc:
            errors.append(f"{channel or 'chromium'}: {str(exc).splitlines()[0]}")
    raise RuntimeError("No browser for screenshots. " + "; ".join(errors))


def capture(
    out: Path | None,
    only: Iterable[str] = (),
    themes: Iterable[str] = ("light", "dark"),
    width: int = 1280,
    height: int = 860,
    scale: float = 1,
) -> list[Shot]:
    """Load each page in each theme. Saves PNGs to `out` unless it's None."""
    from playwright.sync_api import sync_playwright

    from stealth.devmail.servers import LocalImap, LocalSmtp

    wanted = set(only)
    chosen = [p for p in pages() if not wanted or p[0] in wanted]
    shots: list[Shot] = []
    with sync_playwright() as playwright:
        browser = _browser(playwright)
        for theme in themes:
            # A fresh server each theme: setup makes a profile, and welcome needs there to be none.
            with (
                demo_server() as server,
                LocalSmtp(password=MAIL_PASSWORD) as smtp,
                LocalImap(MAIL_PASSWORD) as imap,
            ):
                ports = (smtp.port, imap.port)
                shots += _shoot_theme(
                    browser, server, theme, chosen, out, ports, (width, height), scale
                )
        browser.close()  # type: ignore[attr-defined]
    return shots


def _advance_setup(
    page: object, server: object, target: str, done: list[str], ports: tuple[int, int]
) -> None:
    """Fill in the setup steps before `target`, so it shows as a person would see it."""
    base = server.base_url  # type: ignore[attr-defined]
    smtp_port, imap_port = ports
    steps = {
        "setup-details": ("/setup/who", {"for": "me"}),
        "setup-email": (
            "/setup/details",
            {
                "name": "Sam Sample",
                "emails": "sam@example.org",
                "addresses": "2 Test Street, Leeds, LS1 1AA",
            },
        ),
        "setup-recovery": (
            "/setup/email",
            {
                "address": "sam@example.org",
                "provider": "other",
                "password": MAIL_PASSWORD,
                "smtp_host": "127.0.0.1",
                "smtp_port": str(smtp_port),
                "smtp_security": "none",
                "imap_host": "127.0.0.1",
                "imap_port": str(imap_port),
                "imap_security": "none",
            },
        ),
        "setup-companies": ("/setup/recovery", {"kept": "yes"}),
    }
    for name in SETUP[1 : SETUP.index(target) + 1]:
        if name in done:
            continue
        if name == "setup-finish":
            page.goto(base + "/setup/companies")  # type: ignore[attr-defined]
            page.get_by_role("button", name="Continue").click()  # type: ignore[attr-defined]
            # Let that page finish loading: moving on mid-load cancels its scripts and icons,
            # which would be reported as failed requests on the next page.
            page.wait_for_load_state("networkidle")  # type: ignore[attr-defined]
        else:
            url, form = steps[name]
            csrf = server.dashboard.csrf  # type: ignore[attr-defined]
            page.request.post(base + url, form={"csrf": csrf, **form})  # type: ignore[attr-defined]
        done.append(name)


def _shoot_theme(
    browser: object,
    server: object,
    theme: str,
    chosen: list[tuple[str, str]],
    out: Path | None,
    ports: tuple[int, int],
    viewport: tuple[int, int],
    scale: float = 1,
) -> list[Shot]:
    shots: list[Shot] = []
    # The person's choice is kept by the server, so pin it there as Settings would.
    from stealth_app import appearance

    appearance.set_theme(theme)
    context = browser.new_context(  # type: ignore[attr-defined]
        viewport={"width": viewport[0], "height": viewport[1]},
        device_scale_factor=scale,
        color_scheme=theme,
        reduced_motion="reduce",  # the ring shows its final value, not mid-animation
    )
    page = context.new_page()
    problems: list[str] = []
    page.on(
        "console",
        lambda m, p=problems: (
            m.type in ("error", "warning") and p.append(f"console {m.type}: {m.text}")
        ),
    )
    page.on("pageerror", lambda e, p=problems: p.append(f"script error: {e}"))
    page.on("requestfailed", lambda r, p=problems: p.append(f"request failed: {r.url}"))
    page.on(
        "response",
        lambda r, p=problems: r.status >= 400 and p.append(f"HTTP {r.status}: {r.url}"),
    )
    # Browsers ask for /favicon.ico on their own; the app window never shows one.
    page.route("**/favicon.ico", lambda route: route.fulfill(status=204))
    page.goto(server.login_url())  # type: ignore[attr-defined]
    # Let each page settle before moving on: leaving one mid-load cancels its requests, which would
    # be reported as failed ones on the next page.
    page.wait_for_load_state("networkidle")
    base = server.base_url  # type: ignore[attr-defined]

    def post(url: str, **form: str) -> None:
        # The token is for whoever is open now, and the demo is somebody else.
        csrf = server.dashboard.csrf  # type: ignore[attr-defined]
        # Stopping the demo closes the form's browser first, which has 30 seconds to go
        # politely and can take more.
        page.request.post(base + url, form={"csrf": csrf, **form}, timeout=120_000)

    demo_started = False
    setup_done: list[str] = []
    for name, path in chosen:
        if name not in BEFORE_DEMO and not demo_started:
            post("/demo/start")
            demo_started = True
        target = {"setup-icloud": "setup-email", "settings-mailbox": "setup-recovery"}.get(
            name, name
        )
        if target in SETUP:
            _advance_setup(page, server, target, setup_done, ports)
        if name == "form-review":
            post("/settings/forms", forms="show")
            _unseen_form_window(server)
        problems.clear()
        page.goto(base + path)
        if name == "form-review":
            page.locator('form[action="/forms/orbit-data/fill"] button').click()
            page.get_by_role("link", name="Continue").click(timeout=60000)
            page.locator(".form-picture").wait_for()
        page.wait_for_load_state("networkidle")
        if name == "setup-icloud":
            page.locator("#f-address").fill("sam@icloud.com")
            with page.expect_navigation():  # a form asks whether it's its turn before it goes
                page.get_by_role("button", name="Continue").click()
        if name == "details-follow-up":  # adding an address leads to the offer of a follow-up
            page.locator("#add-email").fill("alex.old@example.test")
            with page.expect_navigation():
                page.locator('form:has(#add-email) button[type="submit"]').click()
        if name == "message":
            page.locator('a[href*="/messages/"]').first.click()
            page.wait_for_url("**/messages/*")  # it comes in place of the company's page
        elif name == "job":
            page.get_by_role("button", name="Check now").click()
            # The job page refreshes itself until the cycle is done; shoot the result.
            page.get_by_role("link", name="Continue").wait_for(timeout=30_000)
        page.wait_for_load_state("networkidle")
        # A page put in place of another brings its pictures after the document was last idle:
        # wait for those too, or leaving cancels them and the next page is blamed.
        page.wait_for_function("() => [...document.images].every((picture) => picture.complete)")
        expected = EXPECTED_STATUS.get(name)
        if expected:  # the browser reports the page's own status as a failed load
            problems[:] = [p for p in problems if f"{expected}" not in p]
        file = None
        if out is not None:
            out.mkdir(parents=True, exist_ok=True)
            file = out / f"{name}-{theme}.png"
            page.screenshot(path=str(file), full_page=True)
        background = page.evaluate("getComputedStyle(document.body).backgroundColor")
        shots.append(Shot(name, theme, page.url, file, list(problems), background))
    if demo_started:
        post("/demo/stop")
    context.close()
    return shots


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "docs" / "screenshots")
    parser.add_argument("--only", default="", help="comma-separated page names")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=860)
    parser.add_argument("--scale", type=float, default=1)
    args = parser.parse_args()
    only = [n for n in args.only.split(",") if n]
    shots = capture(args.out, only, width=args.width, height=args.height, scale=args.scale)
    failed = False
    for shot in shots:
        print(f"{'FAIL' if shot.problems else 'ok  '} {shot.name}-{shot.theme}  {shot.file}")
        for problem in shot.problems:
            print(f"       {problem}")
        failed = failed or bool(shot.problems)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
