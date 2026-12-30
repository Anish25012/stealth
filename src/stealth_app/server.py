"""The local web server behind the window.

Broker replies will be shown here, so the server treats every request as possibly hostile. It
listens on 127.0.0.1 only, on a random port, and checks three things:

- the Host header names that exact address, which defeats DNS rebinding;
- a per-launch token, swapped once for a cookie so it never sits in page URLs;
- a CSRF token on every state-changing request (see `dashboard.read_form`).

Errors never show a traceback. Expected failures get their plain-English message; anything else
gets a friendly page with details, scrubbed of personal data, that the person can copy to a helper.
"""

from __future__ import annotations

import asyncio
import logging
import platform
import re
import secrets
import socket
import sys
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Any

import sqlcipher3
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from stealth import __version__
from stealth.core.errors import DatabaseKeyError, StealthError
from stealth.core.logging_scrub import scrub
from stealth.db.connection import is_locked
from stealth_app import (
    dashboard,
    details,
    discover,
    forms,
    old_accounts,
    phone,
    protect,
    recovery,
    setup_wizard,
    styleguide,
)
from stealth_app.turn import BusyError, Status
from stealth_app.workspace import Workspace, unlock_hint

log = logging.getLogger("stealth.app.server")

COOKIE = "stealth_session"
TOKEN_HEADER = "X-Stealth-Token"  # noqa: S105 (a header name, not a secret)
# Pages a browser may reach before it holds the session cookie.
# These check the token themselves.
OPEN_PATHS = frozenset({"/auth", "/health", "/show", "/quit"})


def new_token() -> str:
    return secrets.token_urlsafe(32)


def bind_socket() -> socket.socket:
    """Reserve a random free port on loopback. Binding first means no race over the port."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    return sock


class GuardMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: Any, *, token: str, port: int) -> None:
        super().__init__(app)
        self.token = token
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.headers.get("host", "") not in self.allowed_hosts:
            return PlainTextResponse(
                "Wrong host.", status_code=421, headers={"Cache-Control": "no-store"}
            )
        if request.url.path not in OPEN_PATHS:
            cookie = request.cookies.get(COOKIE, "")
            if not secrets.compare_digest(cookie, self.token):
                return PlainTextResponse(
                    "Open Stealth from its tray icon or Start menu entry.",
                    status_code=401,
                    headers={"Cache-Control": "no-store"},
                )
        try:
            response = await call_next(request)
        except Exception as exc:
            # In a thread: it looks at the profile, and one held elsewhere keeps it waiting.
            response = await asyncio.to_thread(error_page, request, exc)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        if (
            request.url.path.startswith("/static/")
            and response.status_code == 200
            and request.query_params.get("v") == dashboard.STATIC_VERSION
        ):
            # Asked for by its version: the same bytes every time, so the window keeps them and
            # the icons and styles are there at once on every page.
            response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return response


def diagnostics(exc: BaseException) -> str:
    """What a helper needs to see, with personal data scrubbed out. Never local variables."""
    frames = traceback.extract_tb(exc.__traceback__)[-8:]
    lines = [
        f"Stealth {__version__}",
        f"{platform.platform()}, Python {platform.python_version()}",
        f"Installed build: {'yes' if getattr(sys, 'frozen', False) else 'no'}",
        f"Error: {type(exc).__name__}: {exc}",
        "Where:",
        # File names only: full paths include the person's user name.
        *(f"  {PurePath(f.filename).name}:{f.lineno} in {f.name}" for f in frames),
    ]
    return scrub("\n".join(lines))


# Fields whose value never goes back into a page. By name, and by everything that says "secret".
SECRET_FIELD = re.compile(r"passw|secret|token|code|(^|_)key$|(^|_)pin$", re.IGNORECASE)


def busy_page(request: Request, exc: BusyError) -> Response:
    """It isn't this action's turn: say so calmly, and keep what was sent so it can go again."""
    posted = request.method == "POST"
    form = getattr(request.state, "form", {}) if posted else {}
    pairs = (
        [(name, value) for name, values in form.items() for value in values]
        if posted
        else list(request.query_params.multi_items())
    )
    fields = [(name, value) for name, value in pairs if name != dashboard.CSRF_FIELD]
    secret = any(SECRET_FIELD.search(name) for name, _value in fields)
    query = f"?{request.url.query}" if posted and request.url.query else ""
    return dashboard.render(
        request,
        "busy.html",
        409,
        title="One moment",
        now=exc.status.sentence,
        alone=exc.alone,
        method="post" if posted else "get",
        action=request.url.path + query,
        fields=[] if secret else fields,
        secret=secret,
        # As it was sent: still the token of the person whose page it was on.
        sent_with=dashboard.first(form, dashboard.CSRF_FIELD),
        final=dashboard.final_action(request.url.path, form) if posted else "",
    )


def error_page(request: Request, exc: BaseException) -> Response:
    # Something else is writing: "not now", never "went wrong". (A `StealthError` says its own.)
    if is_locked(exc) and not isinstance(exc, StealthError):
        exc = BusyError(Status(busy=True))
    if isinstance(exc, BusyError):
        try:
            return busy_page(request, exc)
        except Exception:
            log.exception("busy page failed")  # then the plain one below
    if isinstance(exc, StealthError):
        status = 403 if isinstance(exc, dashboard.CsrfError) else 400
        heading, message, hint, details = "That didn't work", exc.message, exc.hint, ""
        if isinstance(exc, DatabaseKeyError):
            hint = unlock_hint(request.app.state.dashboard.workspace.store)
    else:
        log.exception("page failed: %s", request.url.path, exc_info=exc)
        status, heading = 500, "Something went wrong"
        message = "Stealth hit a problem it didn't expect. Your data is safe."
        hint = "Try again. If it keeps happening, copy the details below."
        if type(exc) is sqlcipher3.DatabaseError:
            # The database says it is damaged, or isn't a database: exactly this kind of error,
            # none of the kinds below. "Safe" is more than Stealth knows.
            message = "Stealth couldn't read this person's information."
            hint = (
                "Try again. If it keeps happening, the information may be damaged: copy the "
                "details below."
            )
        elif isinstance(exc, sqlcipher3.Error):
            # "Not now": locked by another program, no room on the disk, the disk misbehaving.
            # These last as long as their cause does, and say nothing about damage.
            message = "Stealth couldn't read or save this person's information just now."
            hint = (
                "Another program may be using it, or the disk may be full. Close anything else "
                "that's using Stealth, check there is free space, and try again. If it keeps "
                "happening, copy the details below."
            )
        details = diagnostics(exc)
    # After an error nobody expected, it may be the profile on show that is damaged.
    # A profile that won't unlock isn't tried again: held by another program, each
    # try waits five seconds, and this one would hold every other page up too.
    people = status == 500 or isinstance(exc, DatabaseKeyError) or _showing_wont_open(request)
    try:
        return dashboard.render(
            request,
            "error.html",
            status,
            title=heading,
            heading=heading,
            message=message,
            hint=hint,
            details=details,
            people=people,
            nav_counts={} if people else dashboard.numbers_now(request.app.state.dashboard),
        )
    except Exception:  # the error page itself failed: fall back to plain text
        log.exception("error page failed")
        return PlainTextResponse(f"{heading}. {message}", status_code=status)


def _showing_wont_open(request: Request) -> bool:
    """True if the profile on show can't be opened and read: then hardly a page but People
    works, and the error page has to lead there."""
    store = request.app.state.dashboard.workspace.store
    try:
        if not store.list_ids():
            return False
        with store.open() as profile:
            profile.person()  # every page reads this first; setup may have stopped before it
            return False
    except Exception:
        return True


def _has_token(request: Request, token: str) -> bool:
    return secrets.compare_digest(request.headers.get(TOKEN_HEADER, ""), token)


def create_app(
    token: str,
    port: int,
    on_show: Callable[[], None] | None = None,
    workspace: Workspace | None = None,
    on_quit: Callable[[], None] | None = None,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(GuardMiddleware, token=token, port=port)

    @app.get("/health")
    def health(request: Request) -> JSONResponse:
        # Callers without the token learn only that something is listening.
        if not _has_token(request, token):
            return JSONResponse({"ok": True})
        return JSONResponse({"ok": True, "app": "stealth", "version": __version__})

    @app.get("/auth")
    def auth(t: str = "") -> Response:
        if not secrets.compare_digest(t, token):
            return PlainTextResponse("This link has expired. Open Stealth again.", status_code=401)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", path="/")
        return response

    @app.post("/show")
    def show(request: Request) -> Response:
        """A second launch asks the running agent for its window instead of opening another."""
        if not _has_token(request, token) or on_show is None:
            return PlainTextResponse("No.", status_code=403)
        on_show()
        return JSONResponse({"ok": True})

    @app.post("/quit")
    def quit_app(request: Request) -> Response:
        """The installer asks a running copy to quit, so it can replace the files it holds open."""
        if not _has_token(request, token) or on_quit is None:
            return PlainTextResponse("No.", status_code=403)
        on_quit()
        return JSONResponse({"ok": True})

    @app.exception_handler(405)
    async def not_a_page(request: Request, exc: Exception) -> Response:
        """Going back to the answer to a form asks for the form's own address, where there is
        nothing to show: the first page, not a line of code."""
        if request.method == "GET":
            return RedirectResponse("/", status_code=303)
        return JSONResponse(
            {"detail": "Method Not Allowed"},
            status_code=405,
            headers=getattr(exc, "headers", None),
        )

    @app.get("/static/{name}")
    def static_file(name: str) -> Response:
        return dashboard.static_response(name)

    state = dashboard.install(app, workspace)
    setup_wizard.install(app, state)
    discover.install(app, state)
    protect.install(app, state)
    recovery.install(app, state)
    old_accounts.install(app, state)
    details.install(app, state)
    forms.install(app, state)
    phone.install(app, state)
    if styleguide.enabled():
        styleguide.install(app)
    return app


@dataclass
class RunningServer:
    token: str
    port: int
    dashboard: dashboard.State
    _server: uvicorn.Server
    _thread: threading.Thread = field(repr=False)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def login_url(self) -> str:
        return f"{self.base_url}/auth?t={self.token}"

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)
        if self.dashboard.phone is not None:
            self.dashboard.phone.stop()
            self.dashboard.phone = None
        # A demo left open when the app quits still gets its folder and mail servers cleaned up.
        demo, self.dashboard.demo = self.dashboard.demo, None
        if demo is not None:
            demo.close()


def start_server(
    token: str | None = None,
    on_show: Callable[[], None] | None = None,
    workspace: Workspace | None = None,
    on_quit: Callable[[], None] | None = None,
) -> RunningServer:
    """Run the server on a background thread and return once it accepts connections."""
    token = token or new_token()
    sock = bind_socket()
    port = sock.getsockname()[1]
    app = create_app(token, port, on_show, workspace, on_quit)
    config = uvicorn.Config(
        app,
        log_config=None,  # our scrubbed logging, not uvicorn's console handlers
        access_log=False,
        lifespan="off",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, name="stealth-server", daemon=True
    )
    thread.start()
    for _ in range(200):
        if server.started:
            break
        if not thread.is_alive():
            raise RuntimeError("the local server stopped during startup")
        threading.Event().wait(0.05)
    else:
        raise RuntimeError("the local server didn't start within 10 seconds")
    threading.Thread(target=_warm_up, args=(server,), name="stealth-warm-up", daemon=True).start()
    return RunningServer(token, port, app.state.dashboard, server, thread)


WARM_AFTER = 1.0  # seconds: the first page comes first


def _warm_up(server: uvicorn.Server) -> None:
    """Make every page's template ready, a moment after starting, so that the first visit to a
    page is as quick as the next. A little at a time: a page asked for meanwhile isn't held up."""
    stop = threading.Event()
    if stop.wait(WARM_AFTER):
        return
    try:
        for name in dashboard.TEMPLATES.list_templates():
            if server.should_exit:
                return
            dashboard.TEMPLATES.get_template(name)
            stop.wait(0.002)
    except Exception as exc:  # a page that needs it says what is wrong; this only saves time
        log.debug("Templates weren't made ready early: %s", type(exc).__name__)
