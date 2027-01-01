"""A company's web form, in a browser window made for it and deleted afterwards.

The page is not trusted, so the window is built round one rule: **nothing leaves before "Send",
and exactly one thing leaves after it.**

- The browser's only way out is Stealth's own gate (`forms.gate`), which reaches the company's
  own sites and nothing else (and a robot check's own, while one is on the page).
- The gate is open while the page loads. It is shut from just before the first detail is typed,
  so nothing typed can leave by any route, however the page tries.
- What the form says and would send is written down once it is filled in, and read again as the
  picture is taken and just before sending: any difference, and it isn't sent.
- After "Send" the gate opens for the sites the form needs, a list made before anything was
  typed, and one submission may go: to the form's own address, with exactly the names and values
  written down and nothing extra in its headers. Anything else is stopped, and the person is told.
- After it, only its own answer may lead anywhere: a redirect on the same site.
- It counts as sent only if that submission itself was answered with success.
- The form is read from a script world of Stealth's own (`forms.page`), so the page's scripts
  can't change what Stealth sees.

All Playwright objects stay on the worker thread. A page that hangs has its browser killed.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import json
import logging
import os
import re
import signal
import sys
import time
from collections.abc import Callable, Iterable
from concurrent.futures import TimeoutError as Late
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import parse_qsl, unquote_plus, urljoin, urlsplit

from stealth.core import clock
from stealth.core.errors import StealthError
from stealth.core.paths import remove_folder
from stealth.forms import page, receipt
from stealth.forms.gate import Gate
from stealth.forms.plan import (
    ROBOT_FIELDS,
    Field,
    Plan,
    Seen,
    allowed,
    heading_of,
    is_removal,
    listed_as,
    show_extras,
    unwanted,
)
from stealth.scan.assisted import WAIT, SearchWindow

log = logging.getLogger("stealth.forms")

T = TypeVar("T")
CHANGED = "The form has changed or the window has closed. Please check it yourself."
STUCK = "The company's page stopped answering, so Stealth closed it."
NOT_OPEN = "The company's page didn't open. Their website may be down, so try again later."
NO_ANSWER = "Their website stopped answering."
COVERED = "Some of the form's words can't be seen any more, so please check it yourself."
STILL_OFF = "The form's send button stays switched off, so it needs something more from you."
NOT_TAKEN = "The form doesn't accept what Stealth put in one of its boxes."
PARSED = "domcontentloaded"
OPENING = 60.0  # seconds a page may take to open, tries included
CLOSING = 30.0  # seconds to close politely before the browser is ended
FORM = 12.0  # seconds to wait for a form to turn up on a page that has opened
ANSWER = 30.0  # seconds to wait for the page to say it has the request
SETTLE = 0.6  # seconds the answer must stand before it is believed
BODY = 4 * 1024 * 1024  # the most a submission may hold
TALLEST = 16000  # the tallest picture a browser will take

READING, SHUT, SENDING, SENT = "reading", "shut", "sending", "sent"

# The exact sites each robot check needs. Reached only while that check is on the page.
ROBOT_HOSTS = {
    "google": ("www.google.com", "www.gstatic.com"),
    "hcaptcha": ("hcaptcha.com", "*.hcaptcha.com"),
    "cloudflare": ("challenges.cloudflare.com",),
}
# The ones that may still be needed once the form is filled in, by name: a wildcard would let a
# page spell out what was typed in front of it.
ROBOT_LATER = {
    "google": ROBOT_HOSTS["google"],
    "hcaptcha": (
        "hcaptcha.com",
        *(f"{name}.hcaptcha.com" for name in ("js", "newassets", "api", "imgs", "imgs3")),
    ),
    "cloudflare": ROBOT_HOSTS["cloudflare"],
}
# What a browser puts on a request itself, and what sites add to prove that it is their own page
# asking. Anything else a page adds is something the person hasn't seen.
HEADERS = re.compile(
    r"accept(?:-language|-encoding|-charset)?|cache-control|connection|content-length|"
    r"content-type|cookie|dnt|host|if-modified-since|if-none-match|origin|pragma|priority|"
    r"referer|save-data|sec-[\w-]+|upgrade-insecure-requests|user-agent|"
    r"x-requested-with|x-[cx]srf[\w-]*"
)

# Ways out past `_route`, switched off in the browser: reports to a site of what its own rules
# stopped, with the whole address in them, and fetches a page leaves for later. The rest are the
# ones Playwright switches off, named again because a browser only listens to the last such list.
SWITCHED_OFF = (
    "Reporting",
    "NetworkErrorLogging",
    "DocumentReporting",
    "FetchLaterAPI",
    "AvoidUnnecessaryBeforeUnloadCheckSync",
    "DestroyProfileOnBrowserClose",
    "HttpsUpgrades",
    "HttpsFirstBalancedModeAutoEnable",
    "LensOverlay",
    "MediaRouter",
    "PaintHolding",
    "SuppressFullscreenFromUnfocusedView",
    "ThirdPartyStoragePartitioning",
    "AvoidCorsURLLoaderRestartOnRedirect",
    "TcpPortRandomizationWin",
    "OptimizationHints",
    "NetworkTimeServiceQuerying",
    "AimEnabled",
    "PreconnectToSearch",
    "msForceBrowserSignIn",
    "msEdgeUpdateLaunchServicesPreferredVersion",
    # Chrome asks its maker's autofill service about every form it sees. The gate refuses that,
    # but would count it as something the page tried (`Gate.tried`), so it isn't asked at all.
    "AutofillServerCommunication",
)

Pairs = tuple[tuple[str, str], ...]
# How a browser sends a file box nobody put a file in: no name for the file, and nothing in it.
EMPTY_FILE = re.compile(
    rb'\r\ncontent-disposition: form-data; name="([^"\r\n]*)"; filename=""'
    rb"\r\ncontent-type: application/octet-stream",
    re.IGNORECASE,
)


def tidy(pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """Browsers send line breaks as \\r\\n, whatever was typed."""
    return sorted((n, re.sub(r"\r\n?", "\n", v)) for n, v in pairs)


def read_body(kind: str, body: bytes) -> list[tuple[str, str]] | None:
    """The names and values in a submission, or None if it can't be read for certain."""
    kind, _, rest = kind.partition(";")
    kind = kind.strip().lower()
    try:
        if kind == "application/x-www-form-urlencoded":
            return parse_qsl(
                body.decode("ascii"), keep_blank_values=True, strict_parsing=True, errors="strict"
            )
        if kind == "application/json":
            found = json.loads(body, object_pairs_hook=list)
            ok = isinstance(found, list) and all(
                isinstance(p, tuple) and isinstance(p[1], str) for p in found
            )
            return found if ok else None
        if kind == "multipart/form-data":
            mark = re.search(r'boundary="?([^";]+)"?', rest)
            return _parts(body, mark[1].encode("ascii")) if mark else None
    except (ValueError, UnicodeError):
        pass
    return None


def _parts(body: bytes, boundary: bytes) -> list[tuple[str, str]] | None:
    found = []
    pieces = (b"\r\n" + body).split(b"\r\n--" + boundary)
    if pieces[0] or pieces[-1].strip() != b"--":
        return None
    for piece in pieces[1:-1]:
        head, blank, value = piece.partition(b"\r\n\r\n")
        name = re.fullmatch(
            rb'\r\ncontent-disposition: form-data; name="([^"\r\n]*)"', head, re.IGNORECASE
        )
        if blank and not name and not value and (empty := EMPTY_FILE.fullmatch(head)):
            found.append((empty[1].decode("utf-8"), ""))  # a file box with no file in it
            continue
        if not blank or not name:
            return None  # a file, or something else Stealth doesn't expect
        found.append((name[1].decode("utf-8"), value.decode("utf-8")))
    return found


def difference(agreed: Pairs, going: list[tuple[str, str]], robot: bool = False) -> str:
    """What is different between the form the person agreed to and what the page is sending."""
    agreed_list, going = tidy(agreed), tidy(going)
    if robot:
        agreed_list = [p for p in agreed_list if p[0] not in ROBOT_FIELDS]
        going = [p for p in going if p[0] not in ROBOT_FIELDS]
    if agreed_list == going:
        return ""
    before, after = {n for n, _ in agreed_list}, {n for n, _ in going}
    for names, what in (
        (after - before, "added something you hadn't seen"),
        (before - after, "left something out"),
        ({n for n, _ in set(going) ^ set(agreed_list)}, "changed something"),
    ):
        if names:
            shown = ", ".join(sorted(re.sub(r"[^\w .\[\]-]", "", n)[:40] for n in names)[:3])
            return f"it {what} (\u201c{shown}\u201d)"
    return "it sent something twice"


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().rstrip(".")


class Blocked(StealthError):
    """The form can't be sent by Stealth. Nothing has left, and the person can do it."""


class Process:
    """A running program that can be ended for certain. On Windows it is held open, so that its
    number can't come to mean another program."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        if sys.platform == "win32":
            self._api = ctypes.WinDLL("kernel32", use_last_error=True)
            self._api.OpenProcess.restype = ctypes.c_void_p
            may = 0x0001 | 0x00100000  # end it, and wait for it
            self._handle = ctypes.c_void_p(self._api.OpenProcess(may, False, pid))
            if not self._handle:
                raise StealthError("Stealth can't control this browser, so it stopped.")

    def end(self) -> bool:
        """End it now. Its helpers go with it."""
        if sys.platform == "win32":
            self._api.TerminateProcess(self._handle, 1)
            return bool(self._api.WaitForSingleObject(self._handle, 60000) == 0)
        with contextlib.suppress(ProcessLookupError):
            os.kill(self.pid, signal.SIGKILL)
        return True

    def forget(self) -> None:
        if sys.platform == "win32":
            self._api.CloseHandle(self._handle)
            self._handle = ctypes.c_void_p()


class FormWindow(SearchWindow):
    """One company's form. See the top of this file for the rule it keeps.

    Service workers, downloads, pop-ups, dialogs and file pickers are refused.
    """

    LAUNCH: dict[str, Any] = {"service_workers": "block", "accept_downloads": False}  # noqa: RUF012

    # Nothing goes round the gate: no name is looked up by the browser itself (a look-up can
    # carry what was typed), and nothing uses UDP or a worker shared between pages.
    ARGS = (
        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
        "--dns-prefetch-disable",
        "--disable-quic",
        "--disable-shared-workers",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--no-pings",
        "--disable-background-networking",
        "--disable-features=" + ",".join(SWITCHED_OFF),
    )

    def __init__(self, *, headless: bool = False, demo_origin: str | None = None) -> None:
        super().__init__(headless=headless)
        self.demo_origin = demo_origin
        self.domains: set[str] = set()
        # Exact addresses on other companies' sites that this form is known to use: the form's
        # own first, and where it is sent if that is somewhere else (`registry/forms.py`).
        self.listed: tuple[str, ...] = ()
        self.robot_after = False  # a robot check turned up after the send button was pressed
        self.doubt = ""  # why an answer that sounds like a receipt isn't one
        # How many submissions have left, once the way out has been opened for one. None until
        # then, and None is "Stealth can't say", never "nothing".
        self.passed: int | None = None
        self.left_at: datetime | None = None  # when that submission left
        self.stopped = ""  # what was different about a submission Stealth stopped
        self.pressed = False  # the page's own button was tried while nothing could leave
        self.before = ""  # what the page said before anything was sent
        self._gate: Gate | None = None
        self._stage = READING
        self._robots: tuple[str, ...] = ()
        self._agreed: Pairs = ()
        self._words = ""
        self._names: list[str] = []  # the boxes Stealth filled in, as the form calls them
        self._hosts: frozenset[str] = frozenset()  # the only ones reached after "Send"
        self._posted: Any = None  # the one submission
        self._to = ""  # the site it went to
        self._statuses: list[int] = []  # how it was answered, and what that led to
        self._typed: list[str] = []  # what Stealth typed, to know it if it turns up elsewhere
        self._clear: set[str] = set()  # words that were plainly on show
        self._watching = False
        self._native = False  # the form went as a page of its own, not from a script
        self._unseen = False  # something on the page could send without Stealth seeing it
        self._opened = False  # the way out has been opened for sending, at any time
        self._left = False
        self._moving = False  # on its way to another page: it can't be read until it arrives
        self._page: Any = None
        self._cdp: Any = None
        self._browser: Process | None = None  # the browser's, to end it if it hangs
        self._until = 0.0  # when opening the page has taken too long
        self._seen: Seen | None = None
        self._ending = False

    # What may be reached ---------------------------------------------------------------------

    def accepts(self, url: str) -> bool:
        return (
            allowed(url, self.domains, self.demo_origin)
            or self._listed(url)
            # What the submission's own answer leads to, on the site it went to and no other.
            or (
                self._stage == SENT
                and url.startswith(f"https://{self._to}/")
                and self._listed(url, site=True)
            )
        )

    def _listed(self, url: str, site: bool = False) -> bool:
        """Whether this is one of the listed addresses, or only on the exact `site` of one."""
        if self.demo_origin:
            return False
        if not site:
            return listed_as(url, self.listed)
        return any(url.startswith(f"https://{host_of(one)}/") for one in self.listed)

    def _company(self, host: str) -> bool:
        """A site the page may be put together from, before anything is typed."""
        return allowed(f"https://{host}/", self.domains) or (
            not self.demo_origin and host in {host_of(one) for one in self.listed[:1]}
        )

    def _robot(self, host: str) -> bool:
        return any(host.endswith(r[1:]) if r.startswith("*") else host == r for r in self._robots)

    def _robot_later(self, host: str) -> bool:
        """Whether a robot check may still reach this site once the form is filled in: only one
        on the list made before anything was typed. Any other name could carry what was."""
        return self._robot(host) and host in self._hosts

    def _robot_url(self, url: str) -> bool:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        # Google's two sites hold much more than its robot check, so only that part of them.
        its_own = host not in ROBOT_HOSTS["google"] or parts.path.startswith("/recaptcha/")
        return parts.scheme == "https" and self._robot(host) and its_own

    # Threads and hanging pages ------------------------------------------------------------------

    def _call(self, fn: Callable[[], T]) -> T:
        try:
            return self._worker.submit(fn).result(timeout=WAIT)
        except StealthError:
            raise
        except Late:
            self._kill()
            if self.passed is not None:
                self.passed = None  # it hung with the way out open: Stealth can't say
            raise StealthError(STUCK) from None
        except Exception:
            log.debug("the form window failed", exc_info=True)
            raise StealthError(CHANGED) from None

    def _start(self) -> None:
        self._gate = Gate(self.demo_origin)
        base = type(self).LAUNCH
        self.LAUNCH = {
            **base,
            "args": [*base.get("args", ()), *self.ARGS],
            "proxy": {"server": self._gate.url, "bypass": "<-loopback>"},
        }
        super()._start()
        # Without this a page that hangs could not be ended, so no form is opened.
        found = self._context.browser.new_browser_cdp_session().send("SystemInfo.getProcessInfo")
        self._browser = Process(
            next(p["id"] for p in found["processInfo"] if p["type"] == "browser")
        )

    def _furnish(self, folder: Path) -> None:
        """Never fetch a page before it is asked for: a page can name one with what was typed in
        its address, and the browser would fetch it by itself, past `_route`."""
        (folder / "Default").mkdir()
        settings = {"net": {"network_prediction_options": 2}}
        (folder / "Default" / "Preferences").write_text(json.dumps(settings), encoding="utf-8")

    def _kill(self) -> None:
        """End a browser that no longer answers, and everything it started."""
        self._ending = True
        if self._gate:
            self._gate.shut()
        if self._browser is None:
            return
        log.warning("a company's form page stopped answering: closing its browser")
        if self._browser.end():
            self._browser = None
        else:
            log.warning("the browser couldn't be closed")

    def close(self) -> None:
        self._ending = True
        folder = self._folder
        if self._gate:
            self._gate.shut()  # so a page can't send anything as it is closed
        try:
            self._worker.submit(self._close).result(timeout=min(WAIT, CLOSING))
        except Late:
            self._kill()
            with contextlib.suppress(Exception):
                self._worker.submit(self._close).result(timeout=20)
        except Exception:
            log.debug("the form window didn't close cleanly", exc_info=True)
            self._kill()
        finally:
            self._worker.shutdown(wait=False)
            if self._browser:
                self._browser.forget()
                self._browser = None
            if self._gate:
                self._gate.close()
            self._folder = None
            # A browser that had to be ended can hold on to its files for a moment.
            for _try in range(40):
                if folder is None or not folder.exists() or remove_folder(folder):
                    break
                time.sleep(0.5)

    def _keep_going(self) -> None:
        """The browser asks Stealth about every request and dialog, and only gets an answer
        while Playwright is being used. So use it, a little at a time, while the person is
        looking at the window."""
        if self._ending or self._context is None:
            return
        try:
            self._page.wait_for_timeout(100)
            self._worker.submit(self._keep_going)
        except Exception:
            log.debug("the form window is no longer watched", exc_info=True)

    # Opening and reading -------------------------------------------------------------------------

    def open(self, url: str) -> None:
        self._call(lambda: self._open(url))

    def _open(self, url: str) -> None:
        if self._page is not None or not self.accepts(url):
            raise StealthError("This is not an approved form address.")
        self._start()
        assert self._gate
        self._gate.allow(self._company)
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()

        def popup(opened: Any) -> None:
            if opened != self._page:  # not the page leaving: it stays where it is
                with contextlib.suppress(Exception):
                    opened.close()

        def dialog(box: Any) -> None:
            with contextlib.suppress(Exception):
                box.dismiss()

        def watch(frame: Any) -> None:
            # The browser's own "this page isn't working" page is not another site.
            failed = frame.url.startswith("chrome-error:")
            if frame == self._page.main_frame and not failed and not self.accepts(frame.url):
                self._left = True
            self._moving = False

        def ended(request: Any) -> None:
            if request.is_navigation_request():
                self._moving = False

        self._context.route("**/*", self._route)
        with contextlib.suppress(AttributeError):  # older Playwright has no WebSocket routing
            self._context.route_web_socket("**/*", lambda ws: ws.close())
        self._context.on("page", popup)
        self._page.on("dialog", dialog)
        self._page.on("filechooser", lambda _chooser: None)  # taken, so no picker ever opens
        self._page.on("framenavigated", watch)
        self._page.on("response", self._answered)
        self._page.on("worker", self._worker_seen)
        self._page.on("requestfailed", ended)
        self._until = time.monotonic() + OPENING
        self._visit(lambda limit: self._page.goto(url, wait_until=PARSED, timeout=limit))
        if not self._gate.used:
            # Something on this computer sends the browser another way, so there is no gate.
            raise StealthError("Stealth can't control this browser's connection, so it stopped.")
        if not self.demo_origin:
            found = self._apart(page.ROBOTS)
            self._robots = tuple(h for k, hosts in ROBOT_HOSTS.items() if found[k] for h in hosts)
            if self._robots:
                # Nothing has been typed: load the page again with its robot check working.
                self._gate.allow(lambda host: self._company(host) or self._robot(host))
                self._visit(lambda limit: self._page.reload(wait_until=PARSED, timeout=limit))
        self._apart(page.GROW)
        self._page.bring_to_front()
        if not self.headless:
            self._raise_window(self._page)

    def _visit(self, go: Callable[[float], Any]) -> None:
        # A freshly started browser sometimes aborts or stalls its first navigation: try again.
        # Nothing has been typed yet, so a second look sends nothing twice.
        for attempt in range(3):
            left = self._until - time.monotonic()
            if left <= 1:
                raise StealthError(NOT_OPEN)
            try:
                answer = go(min(20.0, left) * 1000)
                break
            except Exception:
                if self._left or self._ending:
                    raise StealthError("The window left the company's approved site.") from None
                if attempt == 2:
                    raise StealthError(NOT_OPEN) from None
                log.debug("a form page didn't open, trying again", exc_info=True)
        self._guard()
        if answer is not None and answer.status >= 400:
            raise StealthError(NOT_OPEN)
        self._wait_for_form()

    def _wait_for_form(self) -> None:
        """Wait until the form is there and has stopped changing, or the page has finished. Not
        for every picture and advert: many pages never finish loading those."""
        start = time.monotonic()
        seen, since = None, start
        while (now := time.monotonic()) < min(self._until, start + FORM):
            try:
                found = None if self._moving else self._apart(page.READY)
            except StealthError:
                found = None  # the page is moving on, to another of the company's own
            if self._left:
                break
            if found != seen:
                seen, since = found, now
            if found:
                done, boxes, _shape = found
                if boxes and now - since >= (0.5 if done else 1.5):
                    break
                if done and now - since >= 3.0:
                    break
            self._page.wait_for_timeout(200)
        self._guard()

    def _answered(self, response: Any) -> None:
        request = response.request
        navigating = request.is_navigation_request()
        first = request
        while first.redirected_from:
            first = first.redirected_from
        if self._posted is not None and first == self._posted:
            self._statuses.append(response.status)
        if navigating and response.status in (204, 205):
            self._moving = False  # an answer with no page: it stays where it is
        if (
            navigating
            and response.frame == self._page.main_frame
            and 300 <= response.status < 400
            and "location" in response.headers
            and not self.accepts(urljoin(response.url, response.headers["location"]))
        ):
            self._left = True

    def _guard(self) -> None:
        if self._page.url.startswith("chrome-error:") and not self._left:
            raise StealthError(NOT_OPEN if self._stage == READING else NO_ANSWER)
        if self._left or not self.accepts(self._page.url):
            raise StealthError("The window left the company's approved site.")

    # Every request the page makes -----------------------------------------------------------------

    def _route(self, r: Any) -> None:
        try:
            if self._may_go(r.request):
                self._moving = self._moving or r.request.is_navigation_request()
                r.continue_()
            else:
                # "aborted" and not "failed": a page the person is looking at stays as it is.
                r.abort("aborted")
        except Exception:
            log.debug("a request from a form page was dropped", exc_info=True)
            with contextlib.suppress(Exception):
                r.abort("aborted")

    def _may_go(self, request: Any) -> bool:
        url, posting = request.url, request.method != "GET"
        navigating = request.is_navigation_request()
        top = request.frame == self._page.main_frame
        if self._robot_url(url):
            # The robot check's own frame, talking to its own maker. Once a detail is typed,
            # nothing else may: a frame that isn't at its maker's address already, such as one
            # the page made, counts as the page.
            if self._stage == READING:
                return not (top and (navigating or posting))
            return self._stage == SENDING and not top and self._robot_url(request.frame.url)
        if self._stage == READING:
            if self.accepts(url):
                return True
            if not navigating and self._listed(url, site=True):
                return self._company(host_of(url))  # what the listed page is made of
            if navigating and top:
                self._left = True
            return False
        if self._stage == SHUT:
            if posting and (navigating or request.resource_type in ("fetch", "xhr")):
                self.pressed = True
            return False
        if self._stage == SENDING:
            return self._submission(request)
        return False  # SENT: what its answer leads to doesn't come this way (`_replied`)

    def _submission(self, request: Any) -> bool:
        """The one thing that may leave: the form, exactly as the person saw it."""
        if request.method != "POST":
            return False
        native = request.is_navigation_request()
        if not native and request.resource_type not in ("fetch", "xhr"):
            return False  # a beacon or the like: never the form
        assert self._seen
        parts = urlsplit(request.url)
        here = request.url.split("#")[0] == self._seen.action.split("#")[0]
        if not self.accepts(request.url) or not here:
            self.stopped = self.stopped or "it was going to a different address"
            return False
        if any(not HEADERS.fullmatch(name.lower()) for name in request.headers):
            self.stopped = self.stopped or "it added something you hadn't seen"
            return False
        body = request.post_data_buffer
        readable = body and len(body) <= BODY
        going = read_body(request.headers.get("content-type", ""), body) if readable else None
        if going is None:
            self.stopped = self.stopped or "Stealth couldn't read what it was sending"
            return False
        changed = difference(self._agreed, going, robot=self._seen.robot_check)
        if changed:
            self.stopped = self.stopped or changed
            return False
        self._stage, self._native, self.passed = SENT, native, 1
        self.left_at = clock.now()
        self._posted, self._to = request, (parts.hostname or "").lower()
        assert self._gate
        self._gate.allow(lambda host: host == self._to and host in self._hosts)
        self._gate.one(self._to)  # the browser can't send it twice by itself
        return True

    def _replied(self, paused: dict[str, Any]) -> None:
        """Every answer that comes back once the way out is open, before the page gets it. A
        redirect is followed without asking anybody, so it is stopped here, unless it is the
        submission's own answer, leading to another page of the same site."""
        status = paused.get("responseStatusCode") or 0
        to = [
            h["value"] for h in paused.get("responseHeaders", ()) if h["name"].lower() == "location"
        ]
        ask, how = {"requestId": paused["requestId"]}, "Fetch.continueRequest"
        if 300 <= status < 400 and to:
            if self._may_follow(paused, urljoin(paused["request"]["url"], to[-1])):
                assert self._gate
                self._gate.another()
            else:
                ask, how = {**ask, "errorReason": "Aborted"}, "Fetch.failRequest"
        with contextlib.suppress(Exception):
            self._cdp.send(how, ask)

    def _may_follow(self, paused: dict[str, Any], to: str) -> bool:
        plain = unquote_plus(to).lower()
        return (
            self._stage == SENT
            and self._native
            and paused.get("resourceType") == "Document"
            and host_of(paused["request"]["url"]) == self._to == host_of(to)
            and self.accepts(to)
            and not any(word in plain for word in self._typed)
        )

    def _succeeded(self) -> bool:
        """The submission's own answer was a success, and so was everything it led to."""
        return (
            bool(self._statuses)
            and all(status < 400 for status in self._statuses)
            and 200 <= self._statuses[-1] < 300
        )

    # Reading and filling --------------------------------------------------------------------------

    def _frames(self) -> list[tuple[str, str]]:
        """Every frame in the page, the page itself first: wherever it is, a shadow root the
        page keeps to itself included."""
        if self._cdp is None:
            self._cdp = self._context.new_cdp_session(self._page)
        found, look = [], [self._cdp.send("Page.getFrameTree")["frameTree"]]
        while look:
            tree = look.pop(0)
            found.append((tree["frame"]["id"], tree["frame"]["url"]))
            look += tree.get("childFrames", [])
        return found

    def _inner(self) -> list[str]:
        """The frames inside the page that aren't a robot check's or an error's own."""
        frames = [(i, url) for i, url in self._frames()[1:] if not self._elsewhere(url)]
        if len(frames) < sum(not self._elsewhere(f.url) for f in self._page.frames[1:]):
            raise StealthError("Part of the page can't be checked, so please look at it yourself.")
        return [i for i, _ in frames]

    def _elsewhere(self, url: str) -> bool:
        return url.startswith("chrome-error:") or self._robot_url(url)

    def _apart(self, script: str, arg: Any = None, frame: str = "") -> Any:
        """Run `script` in a script world of Stealth's own, which the page's scripts can't touch."""
        frame = frame or self._frames()[0][0]
        world = self._cdp.send("Page.createIsolatedWorld", {"frameId": frame})
        answer = self._cdp.send(
            "Runtime.evaluate",
            {
                "expression": f"({script})({json.dumps(arg)})",
                "contextId": world["executionContextId"],
                "returnByValue": True,
            },
        )
        if "exceptionDetails" in answer:
            log.debug("a script failed in a form page: %s", answer["exceptionDetails"].get("text"))
            raise StealthError(CHANGED)
        return answer["result"].get("value")

    def _aside(self) -> str:
        """Words on the page that its own scripts can hide from the reading of it: in a frame of
        another of the company's sites, or in a shadow root the page keeps to itself."""
        said = [self._apart(page.APART, frame=i) for i in self._inner()]
        look = [(self._cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})["root"], False)]
        while look:
            node, hidden = look.pop()
            if hidden and node["nodeType"] == 3:
                said.append(node["nodeValue"])
            if node["nodeName"] in ("STYLE", "SCRIPT"):
                continue
            for root in node.get("shadowRoots", ()):
                look.append((root, hidden or root.get("shadowRootType") == "closed"))
            look += [(child, hidden) for child in reversed(node.get("children", ()))]
            if inner := node.get("contentDocument"):
                look.append((inner, hidden))
        return "\n".join(s for s in said if s.strip())

    def _read(self, full: bool = False) -> Seen:
        raw = self._apart(page.READ, full)
        self._guard()
        aside = "" if raw["huge"] else self._aside()
        fields = [
            Field(**{**f, "options": [(v, t) for v, t in f["options"]]}) for f in raw["fields"]
        ]
        heading = heading_of(raw.pop("headings"), raw.pop("legends"))
        return Seen(
            **{
                **raw,
                "fields": fields,
                "hidden": tuple(raw["hidden"]),
                "sends": tuple((n, v) for n, v in raw["sends"]),
                "heading": heading,
                "purpose": is_removal(heading, fields, raw["buttons"].values()),
                "near": tuple((text, bool(head)) for text, head in raw["near"]),
                "clear": tuple(raw["clear"]),
                "off": tuple(raw["off"]),
                "others": tuple(raw["others"]),
                "invalid": tuple(raw["invalid"]),
                "aside": aside,
            }
        )

    def read(self) -> Seen:
        self._seen = self._call(lambda: self._read(full=True))
        self._clear = set(self._seen.clear)
        return self._seen

    def within(self, work: Callable[[], T]) -> T:
        """Work on what the page said, kept to the same time limit as the page itself."""
        return self._call(work)

    def _element(self, key: str) -> Any:
        return self._page.evaluate_handle(page.ELEMENT, key).as_element()

    def _same(self, expected: Seen, full: bool = False) -> Seen:
        """Read the form again: only what Stealth has just done may be different."""
        now = self._read(full)

        def shape(seen: Seen) -> Seen:
            quiet = replace(seen, sends=(), words="", near=(), page="", aside="", clear=())
            return replace(quiet, off=(), invalid=())  # which filling the form in may change

        if shape(now) != shape(expected):
            raise StealthError(CHANGED)
        return now

    def _type(self, seen: Seen, f: Field, value: str | bool) -> Seen:
        box = self._element(f.key)
        if f.type in ("checkbox", "radio") and value is True:
            box.check(timeout=3000)
            done = replace(f, checked=True, value=next(v for n, v in self._read_box(f.key)))
        elif f.type == "select":
            box.select_option(value=value, timeout=3000)
            done = replace(f, value=str(value))
        elif f.type in ("text", "textarea", "email", "tel"):
            box.fill(value, timeout=3000)
            done = replace(f, value=str(value))
        else:
            raise StealthError(CHANGED)

        def after(item: Field) -> Field:
            if item.key == f.key:
                return done
            if f.type == "radio" and item.type == "radio" and item.name == f.name:
                return replace(item, checked=False, value="")
            return item

        return self._same(replace(seen, fields=[after(item) for item in seen.fields]))

    def _read_box(self, key: str) -> list[tuple[str, str]]:
        return [(f.name, f.value) for f in self._read().fields if f.key == key]

    def fill(self, plan: Plan) -> None:
        def work() -> None:
            seen = self._seen
            if not seen or plan.blockers or not self.accepts(seen.action):
                raise StealthError(CHANGED)
            seen = self._same(seen)
            assert self._gate
            # From here until the person says send, nothing leaves by any route.
            self._stage = SHUT
            self._gate.shut()
            self._list_hosts(seen)
            self._lock()
            for f in seen.fields:
                if f.key in plan.values:
                    seen = self._type(seen, f, plan.values[f.key])
            seen = self._same(seen, full=True)
            for _wait in range(10):  # a page may take a moment to switch its button on
                if plan.send not in seen.off or seen.robot_check:
                    break
                self._page.wait_for_timeout(200)
                seen = self._same(seen, full=True)
            else:
                raise StealthError(STILL_OFF)
            if plan.values.keys() & set(seen.invalid):
                raise StealthError(NOT_TAKEN)
            # Typing can change what a form says or would send: check both again.
            ours = [f for f in seen.fields if f.key in plan.values]
            pairs = [(f.name, f.value) for f in ours]
            if found := unwanted(seen, pairs):
                raise StealthError(found[0])
            show_extras(plan, seen, pairs)
            typed = {f.name for f in ours}
            self._typed = [
                f.value.strip().lower()
                for f in ours
                if f.type not in ("checkbox", "radio", "select") and f.value.strip()
            ]
            self._seen = seen
            self._agreed, self._words = seen.sends, seen.words
            self._clear |= set(seen.clear)
            self._names = sorted(typed - {""})
            self._page.wait_for_timeout(100)  # let anything the page tried on its own be refused
            self.pressed = False
            self.before = self._state()["text"]
            self._worker.submit(self._keep_going)

        self._call(work)

    def _list_hosts(self, seen: Seen) -> None:
        """Every site that may be reached from now on, by its exact name."""
        own = {host_of(u) for u in (self._page.url, seen.url, seen.action)}
        robots = {
            host
            for kind, hosts in ROBOT_LATER.items()
            for host in hosts
            if ROBOT_HOSTS[kind][0] in self._robots
        }
        self._hosts = (
            frozenset(
                h
                for h in own
                if self.demo_origin or self._company(h) or self._listed(f"https://{h}/", site=True)
            )
            | robots
        )

    def _lock(self) -> None:
        own = sorted(f"https://{h}" for h in self._hosts if not self._robot(h))
        sites = [self.demo_origin] if self.demo_origin else own
        for frame in [self._frames()[0][0], *self._inner()]:
            self._apart(page.LOCK, sites, frame)

    def picture(self) -> bytes:
        def work() -> bytes:
            with contextlib.suppress(StealthError):
                self._apart(page.GROW)
            if self._stage == SHUT and not self._opened:
                return self._picture_of_agreed()
            return bytes(self._page.screenshot(full_page=True, timeout=30000))

        return self._call(work)

    def _picture_of_agreed(self) -> bytes:
        """The picture the person decides by. The page's scripts stand still and the window is
        already as tall as the page, so the page can't show one thing for the picture and
        another before and after it: the form is read again at both ends."""
        wide, high, tall = self._apart(page.SIZE)
        assert self._cdp
        size = {"width": wide, "deviceScaleFactor": 0, "mobile": False}
        shape = "Emulation.setDeviceMetricsOverride"
        self._cdp.send("Emulation.setScriptExecutionDisabled", {"value": True})
        try:
            self._cdp.send(shape, {**size, "height": min(max(tall, high), TALLEST)})
            self._unchanged()
            png = base64.b64decode(self._cdp.send("Page.captureScreenshot")["data"])
            self._unchanged()
        except StealthError as exc:
            raise Blocked(exc.message) from None
        finally:
            with contextlib.suppress(Exception):
                if self.headless:  # which has a size of its own to go back to
                    self._cdp.send(shape, {**size, "height": high})
                else:
                    self._cdp.send("Emulation.clearDeviceMetricsOverride")
                self._cdp.send("Emulation.setScriptExecutionDisabled", {"value": False})
        return png

    def _unchanged(self) -> None:
        """The form still says and would send what was written down, in plain sight."""
        assert self._seen
        now = self._same(self._seen, full=True)
        if now.sends != self._agreed:
            what = difference(self._agreed, list(now.sends)) or "it changed something"
            raise StealthError(f"The form changed after you checked it: {what}.")
        if now.words != self._words or (now.near, now.aside) != (self._seen.near, self._seen.aside):
            raise StealthError("The words on the form changed after you checked it.")
        if not self._clear <= set(now.clear):
            raise StealthError(COVERED)

    # Sending --------------------------------------------------------------------------------------

    def _path(self) -> list[int]:
        keys = [*self._seen.buttons, *(f.key for f in self._seen.fields)] if self._seen else []
        return list(json.loads(keys[0])[:-1]) if keys else []

    def _state(self) -> dict[str, Any]:
        found: dict[str, Any] = self._apart(page.STATE, [self._path(), self._names])
        self._guard()
        if not self.accepts(found["url"]):
            raise StealthError(CHANGED)
        return found

    def result(self) -> tuple[str, str]:
        def work() -> tuple[str, str]:
            found = self._state()
            return found["url"], found["text"]

        return self._call(work)

    def _ready_to_send(self, plan: Plan) -> None:
        seen = self._seen
        if (
            self.passed is not None
            or self._stage != SHUT
            or plan.blockers
            or not plan.send
            or not seen
            or plan.send not in seen.buttons
        ):
            raise StealthError(CHANGED)
        self._unchanged()
        self._lock()  # any frame made since is locked as well
        if self._unseen or any(not self._elsewhere_worker(w) for w in self._page.workers):
            raise StealthError("The page is running something Stealth can't check.")

    def _check_first(self, plan: Plan) -> Any:
        """The button to press, if the form is still as it was. Whatever goes wrong here, such as
        the window having been closed, nothing has left: the gate has been shut since before the
        first detail was typed."""
        try:
            self._ready_to_send(plan)
            return self._element(plan.send or "")
        except Exception:
            if self.passed is None and self._stage == SHUT and not self._opened:
                self.passed = 0
            raise

    @property
    def nothing_sent(self) -> bool:
        """Whether Stealth knows for certain that nothing left this window: no submission, and
        no try of any other kind since the way out was opened, as the gate itself saw it."""
        if not self._opened:
            return self.passed == 0
        tried = self._gate.tried if self._gate else 0
        return self.passed == 0 and not self._unseen and not tried

    def _open_for_one(self) -> None:
        assert self._gate
        if not self._watching:
            self._cdp.on("Fetch.requestPaused", self._replied)
            every = [{"urlPattern": "*", "requestStage": "Response"}]
            self._cdp.send("Fetch.enable", {"patterns": every})
            self._watching = True
        self._opened, self.passed = True, 0
        self._stage = SENDING
        # Still shut to everything but the robot check: it opens when the submission itself has
        # been checked (`_submission`). The browser has ways to fetch that aren't asked about.
        self._gate.hold(self._robot_later)

    def _shut_again(self) -> None:
        self._stage = SHUT
        if self._gate:
            self._gate.shut()

    def _elsewhere_worker(self, worker: Any) -> bool:
        return self._robot(host_of(worker.url.removeprefix("blob:")))

    def _worker_seen(self, worker: Any) -> None:
        """A worker sends by itself, where Stealth can't see it."""
        if self._stage != READING and not self._elsewhere_worker(worker):
            self._unseen = True

    def send(self, plan: Plan) -> tuple[str, str]:
        """Press the form's button and wait for the page's answer."""

        def work() -> tuple[str, str]:
            if plan.robot_check or not self._seen or self._seen.robot_check:
                raise StealthError(CHANGED)
            button = self._check_first(plan)
            self._open_for_one()
            try:
                button.click(timeout=5000, no_wait_after=True)
                return self._wait_for_answer()
            finally:
                self._shut_again()

        return self._call(work)

    def hand_over(self, plan: Plan) -> None:
        """For a form with a robot check, which only the person may tick: open the way out for
        the one submission, and let them press the company's own button."""

        def work() -> None:
            self._check_first(plan)
            self._open_for_one()
            try:
                self._page.bring_to_front()
            except Exception:
                self._shut_again()  # closed at this very moment: nobody can finish it now
                raise

        self._call(work)

    def answer(self) -> tuple[str, str]:
        """What the page says once the person has pressed its button."""

        def work() -> tuple[str, str]:
            if not self.passed and not self.stopped:
                found = self._state()
                return found["url"], found["text"]
            try:
                return self._wait_for_answer()
            finally:
                self._shut_again()

        return self._call(work)

    def stop(self) -> None:
        """Shut the way out again: the person changed their mind."""
        try:
            self._call(self._shut_again)
        except StealthError:
            self.passed = None

    def _wait_for_answer(self) -> tuple[str, str]:
        """Look until the page gives a clear answer and has settled, for up to ANSWER seconds."""
        hand = bool(self._seen and self._seen.robot_check)
        start = time.monotonic()
        url, text, since, said = self._page.url, "", 0.0, ""
        while True:
            self._page.wait_for_timeout(200)
            took = time.monotonic() - start
            if self.stopped and not self.passed:
                raise StealthError(f"The form changed as it was sent: {self.stopped}.")
            if self._moving and not self._left:
                if took > ANSWER:
                    raise StealthError(NO_ANSWER)
                continue
            try:
                found = self._state()
            except StealthError:
                if self._left or took > ANSWER or self._page.url.startswith("chrome-error:"):
                    raise
                continue  # between two pages
            url, text = found["url"], found["text"]
            # A page that never finishes loading still says what it says, a little later.
            ready = found["ready"] or (found["parsed"] and took > ANSWER / 3)
            if ready and self.passed:
                if found["robot"] and not hand:
                    self.robot_after = True
                    return url, text
                verdict = receipt.verdict(text, self.before)
                self.doubt = ""
                failed = any(status >= 400 for status in self._statuses)
                if verdict == receipt.RECEIVED and not self._succeeded():
                    # What the page says is only as good as the answer to the form itself.
                    self.doubt = "Their website reported a problem." if failed else NO_ANSWER
                elif self._native and found["form"]:
                    self.doubt = "The form came back without saying it had arrived."
                if verdict and (failed or not (verdict == receipt.RECEIVED and self.doubt)):
                    if verdict != said:
                        said, since = verdict, time.monotonic()
                    elif time.monotonic() - since >= SETTLE:
                        return url, text
                else:
                    said = ""
            if took > (ANSWER if self.passed else ANSWER / 3):
                return url, text
