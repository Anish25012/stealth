"""The form window's only way out: a small proxy of Stealth's own, on this computer.

The browser that opens a company's form is started with this as its proxy for everything, this
computer's own addresses included. The browser can be told not to send something, but a page
has many ways to try (a worker, a socket, a beacon, a redirect), and a rule that has to know
them all misses one. Here there is one door:

- **HTTPS only.** It answers `CONNECT host:443` and nothing else, so it carries traffic it can't
  read, and plain HTTP is refused.
- **Named sites only.** `allow` says which: the company's own while the page loads and while the
  one submission goes, and a robot check's own while one is on the page.
- **Public addresses only.** It looks the name up itself, refuses unless every address is on
  the public internet (the same rule as confirmation links, `inbox.verify`), and connects to
  the address it checked. The answer is kept, so a name can't point somewhere else later.
- **Shut means shut.** `shut` cuts every open connection and refuses new ones. It is shut from
  just before the first detail is typed until the person says send.

What it can't do: see inside the tunnel. Which one submission may go, and what is in it, is
checked in the browser window (`forms.window`).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import select
import socket
import struct
import time
from collections.abc import Callable
from threading import Condition, Lock, Thread

from stealth.inbox import verify

log = logging.getLogger("stealth.forms")

LOOKUP = 10  # seconds to find a site's address
DIAL = 10  # seconds to connect to it
IDLE = 120  # seconds a quiet connection is kept
HEAD = 64 * 1024
# Bytes that can go up a new tunnel with no request in them: the end of the greeting (under 100).
# A form's submission is several hundred.
USED = 200
# The browser talks to its own maker now and then, whatever page is open. None of it is let through,
# or even looked up, so it says nothing about what the page has tried.
MAKERS = tuple(
    f".{name}"
    for name in (
        "microsoft.com", "bing.com", "office.com", "office.net", "live.com", "msn.com", "skype.com",
        "windows.com", "msftauth.net", "google.com", "gstatic.com",
        "gvt1.com", "gvt2.com",
    )
)  # fmt: skip
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}")
_LOOPBACK = re.compile(r"http://127\.0\.0\.1:([1-9]\d{0,4})")

Rule = Callable[[str], bool]


def _dial(host: str, address: str) -> socket.socket:
    """Connect to an address already looked up and checked. `host` is for tests to map."""
    return socket.create_connection((address, 443), timeout=DIAL)


class Gate:
    def __init__(self, loopback: str | None = None) -> None:
        """`loopback` is for the demo and the tests, whose made-up companies are plain web
        servers on this computer: that one address, and nothing else, is let through instead.
        Only `FormWindow(demo_origin=...)` passes it."""
        if loopback is not None and not _LOOPBACK.fullmatch(loopback):
            raise ValueError("only a server on this computer can stand in for a company")
        self._loopback = loopback
        self._rule: Rule | None = None
        self._turn = 0  # goes up at every change, so a connection being made can tell
        self._lock = Lock()
        self._changed = Condition(self._lock)
        self._single: str | None = None  # the site only one connection may be made to
        self._taken = False
        self._live: set[socket.socket] = set()
        self._addresses: dict[str, list[str]] = {}
        self._looking = Lock()
        self._closed = False
        self.used = 0  # connections let through so far: proof the browser does go this way
        self.tried = 0  # connections asked for since the last `hold`, let through or not
        self._held = False
        self._expected: Rule = lambda _host: False
        self._server = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._server.getsockname()[1]}"
        self._thread = Thread(target=self._listen, name="stealth-form-gate", daemon=True)
        self._thread.start()

    # Who may be reached --------------------------------------------------------------------

    def allow(self, rule: Rule) -> None:
        """Let connections to these sites through from now on."""
        self._set(rule, lambda _host: False, held=False)

    def hold(self, expected: Rule) -> None:
        """Let nothing through yet but the sites `expected` to be asked for, a robot check's own,
        and count every try at anything else (`tried`). `allow` then lets the submission go."""
        self._set(expected, expected, held=True)

    def _set(self, rule: Rule, expected: Rule, held: bool) -> None:
        with self._lock:
            if not self._closed:
                self._rule, self._expected, self._held, self.tried = rule, expected, held, 0
                self._turn += 1
                self._single = None
                self._changed.notify_all()

    def shut(self) -> None:
        """Cut every open connection and refuse new ones. When this returns, nothing the page
        does afterwards can leave."""
        with self._lock:
            self._rule = None
            self._cut_all()

    def one(self, host: str) -> None:
        """Cut every open connection, then let a single new one through to `host`, until
        `answered`. When a connection drops, a browser may send the same request again on
        another by itself: there is no other. One asked for meanwhile is kept waiting."""
        with self._lock:
            self._cut_all()
            self._single, self._taken = host.lower(), False

    def another(self) -> None:
        """The site has replied, and its answer leads to another of its pages: let one more
        connection through."""
        with self._lock:
            self._taken = False
            self._changed.notify_all()

    def answered(self) -> None:
        """The site has replied: let connections through as before."""
        with self._lock:
            self._single = None
            self._changed.notify_all()

    def _cut_all(self) -> None:
        self._turn += 1
        self._single = None
        self._changed.notify_all()
        live, self._live = self._live, set()
        for sock in live:
            _cut(sock)

    def close(self) -> None:
        self.shut()
        with self._lock:
            self._closed = True
        with contextlib.suppress(OSError):
            # Wakes the listener: closing a listening socket doesn't, on every system.
            socket.create_connection(self._server.getsockname(), timeout=1).close()
        self._thread.join(timeout=5)
        self._server.close()

    # Connections ---------------------------------------------------------------------------

    def _listen(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                if self._closed:
                    return
                time.sleep(0.05)
                continue
            if self._closed:
                client.close()
                return
            Thread(
                target=self._serve, args=(client,), name="stealth-form-tunnel", daemon=True
            ).start()

    def _serve(self, client: socket.socket) -> None:
        site: socket.socket | None = None
        single, carried = False, Carried()
        try:
            with self._lock:
                self._live.add(client)
            client.settimeout(IDLE)
            head, rest = _head(client)
            with self._lock:
                # What counts is what is allowed now, not when the browser connected: browsers
                # open connections early and keep them for later.
                turn, rule, held = self._turn, self._rule, self._held
            host, first = self._wanted(head)
            if rule is not None and not self._ignored(head, rule):
                with self._lock:
                    self.tried += 1
            anywhere = self._loopback is not None and not held  # there is only one place to go
            if rule is None or host is None or not (anywhere or rule(host)):
                self._refuse(client)
                return
            with self._lock:
                while host == self._single and self._taken and turn == self._turn:
                    self._changed.wait()
                if turn != self._turn:
                    return
                single = host == self._single
                self._taken = self._taken or single
            site = self._reach(host)
            if site is None:
                self._refuse(client)
                return
            with self._lock:
                if turn != self._turn:
                    return  # the rules changed while connecting
                self._live.add(site)
                self.used += 1
            if first is None:
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                carried.count = USED + 1  # the whole request
                site.sendall(first)
            if rest:
                carried.add(rest)
                site.sendall(rest)
            _relay(client, site, carried)
        except (OSError, ValueError):
            pass  # either end went away, or the gate was shut
        finally:
            with self._lock:
                self._live.discard(client)
                if single and turn == self._turn and carried.count <= USED:
                    self._taken = False  # it ended before anything was asked: the next one may
                    self._changed.notify_all()
                if site is not None:
                    self._live.discard(site)
            for sock in (client, site):
                if sock is not None:
                    _finish(sock)

    def _ignored(self, head: bytes, rule: Rule) -> bool:
        """Whether being asked for this site is nothing the page did: a robot check's own, or the
        browser's maker's, which is refused."""
        asked = re.match(rb"CONNECT ([^ :]+):443 ", head)
        host = asked[1].decode("ascii", "replace").lower() if asked else ""
        return self._expected(host) or (f".{host}".endswith(MAKERS) and not rule(host))

    def _refuse(self, client: socket.socket) -> None:
        # The name isn't logged: a page can put what was typed into one.
        log.debug("the form window's gate refused a connection")
        client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    def _wanted(self, head: bytes) -> tuple[str | None, bytes | None]:
        """The site asked for, and (demo and tests only) the request to pass on to it."""
        line, _, headers = head.partition(b"\r\n")
        try:
            method, target, _version = line.decode("ascii").split(" ")
        except ValueError:
            return None, None
        if self._loopback is None:
            host, _, port = target.lower().rpartition(":")
            if method != "CONNECT" or port != "443" or not _HOST.fullmatch(host):
                return None, None
            return host, None
        path = target.removeprefix(self._loopback)
        if method == "CONNECT" or path == target or not path.startswith("/"):
            return None, None
        kept = [
            h
            for h in headers.split(b"\r\n")
            if h and not h.lower().startswith((b"connection:", b"proxy-connection:"))
        ]
        request = f"{method} {path} HTTP/1.1".encode("ascii")
        return "127.0.0.1", b"\r\n".join([request, *kept, b"Connection: close", b"", b""])

    def _reach(self, host: str) -> socket.socket | None:
        if self._loopback is not None:
            port = int(self._loopback.rpartition(":")[2])
            return socket.create_connection(("127.0.0.1", port), timeout=DIAL)
        for address in self._lookup(host):
            with contextlib.suppress(OSError):
                return _dial(host, address)
        return None

    def _lookup(self, host: str) -> list[str]:
        """The site's addresses, if every one is public. Looked up once, then kept."""
        with self._looking:
            if host not in self._addresses:
                try:
                    found = verify._bounded(
                        lambda: verify._resolve(host), time.monotonic() + LOOKUP
                    )
                    public = bool(found) and all(verify._public(a) for a in found)
                except Exception:
                    return []  # not kept: the next try may do better
                self._addresses[host] = list(dict.fromkeys(found)) if public else []
            return self._addresses[host]


def _head(client: socket.socket) -> tuple[bytes, bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        more = client.recv(4096)
        if not more or len(data) > HEAD:
            raise ValueError("not a request")
        data += more
    head, _, rest = data.partition(b"\r\n\r\n")
    return head, rest


class Carried:
    """How much a browser has sent through a tunnel after the greetings. It can't be read, but
    TLS marks each piece with its kind and its length in the clear."""

    def __init__(self) -> None:
        self.count = 0
        self._head, self._left, self._kind = b"", 0, 0

    def add(self, data: bytes) -> None:
        while data:
            if self._left:
                part, data = data[: self._left], data[self._left :]
                self._left -= len(part)
                if self._kind == 0x17:  # application data
                    self.count += len(part)
                continue
            need = 5 - len(self._head)
            self._head, data = self._head + data[:need], data[need:]
            if len(self._head) == 5:
                self._kind, self._left = self._head[0], int.from_bytes(self._head[3:])
                self._head = b""


def _relay(a: socket.socket, b: socket.socket, carried: Carried) -> None:
    for sock in (a, b):
        sock.settimeout(IDLE)
    while True:
        ready, _, _ = select.select([a, b], [], [], IDLE)
        if not ready:
            return
        for sock in ready:
            data = sock.recv(64 * 1024)
            if not data:
                return
            if sock is a:
                carried.add(data)  # before it goes: a line can drop with the data on it
            (b if sock is a else a).sendall(data)


# The two numbers of SO_LINGER are shorts on Windows and ints elsewhere.
_NO_LINGER = struct.pack("hh" if os.name == "nt" else "ii", 1, 0)


def _cut(sock: socket.socket) -> None:
    """Close at once, dropping anything still waiting to go."""
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, _NO_LINGER)
    _finish(sock)


def _finish(sock: socket.socket) -> None:
    """Close, letting what was already passed on arrive."""
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()
