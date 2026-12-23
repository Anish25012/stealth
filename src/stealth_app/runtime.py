"""How a second launch finds the agent that's already running.

The agent writes its port and token to `agent.json` in the private data folder. Anyone who can
read that file is already this user, with access to everything Stealth holds.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from stealth.core import paths
from stealth_app.server import TOKEN_HEADER


@dataclass(frozen=True)
class AgentInfo:
    port: int
    token: str
    pid: int

    @property
    def login_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/auth?t={self.token}"


def runtime_file(home: Path | None = None) -> Path:
    return (home or paths.app_home()) / "agent.json"


def write(info: AgentInfo, home: Path | None = None) -> Path:
    path = runtime_file(home)
    paths.ensure_private_dir(path.parent)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(asdict(info)), "utf-8")
    os.replace(temp, path)
    return path


def read(home: Path | None = None) -> AgentInfo | None:
    try:
        data = json.loads(runtime_file(home).read_text("utf-8"))
        return AgentInfo(port=int(data["port"]), token=str(data["token"]), pid=int(data["pid"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def remove(info: AgentInfo, home: Path | None = None) -> None:
    """Delete the file, unless a newer agent has already replaced it."""
    current = read(home)
    if current is not None and current.token == info.token:
        runtime_file(home).unlink(missing_ok=True)


def is_alive(info: AgentInfo, timeout: float = 2.0) -> bool:
    """True if a Stealth agent holding this token answers on this port."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{info.port}/health", headers={TOKEN_HEADER: info.token}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read())
    except (OSError, ValueError):
        return False
    return bool(body.get("app") == "stealth")


def request_show(info: AgentInfo, timeout: float = 5.0) -> bool:
    """Ask the running agent to bring up its window. False if it didn't answer."""
    return _post(info, "/show", timeout)


def request_quit(info: AgentInfo, timeout: float = 5.0) -> bool:
    """Ask the running agent to quit. False if it didn't answer."""
    return _post(info, "/quit", timeout)


def _post(info: AgentInfo, path: str, timeout: float) -> bool:
    request = urllib.request.Request(
        f"http://127.0.0.1:{info.port}{path}",
        data=b"",
        method="POST",
        headers={TOKEN_HEADER: info.token},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return bool(response.status == 200)
    except OSError:
        return False


def running_agent(home: Path | None = None) -> AgentInfo | None:
    info = read(home)
    return info if info is not None and is_alive(info) else None


AGENT_LOCK = "agent.lock"


@contextmanager
def only_agent(home: Path | None = None) -> Iterator[bool]:
    """Hold the place of this person's one running Stealth. Gives False if another copy has it.

    Looking for a running copy and then starting leaves a gap: launches that arrive together,
    as when an antivirus holds each for a minute and lets them all go at once, each find nothing
    and each start. The place is a lock on an open file, taken before anything is started, so
    only one launch can have it, and the operating system lets go of it when that copy ends,
    however it ends.
    """
    folder = paths.ensure_private_dir(home or paths.app_home())
    with open(folder / AGENT_LOCK, "a+b") as handle:
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True  # closing the file lets go of it


def agent_starting(home: Path | None = None) -> bool:
    """Whether a copy of Stealth holds the place right now, reachable yet or not."""
    if not ((home or paths.app_home()) / AGENT_LOCK).exists():
        return False  # no copy has ever started here; asking mustn't make the data folder
    with only_agent(home) as free:
        return not free


def wait_for_agent(home: Path | None = None, wait: float = 60.0) -> AgentInfo | None:
    """The running copy, once it can be reached. None if nothing holds the place, or in time."""
    deadline = time.monotonic() + wait
    while True:
        info = running_agent(home)
        if info is not None or not agent_starting(home) or time.monotonic() >= deadline:
            return info or running_agent(home)
        time.sleep(0.2)


def quit_running_agent(home: Path | None = None, wait: float = 20.0) -> bool:
    """Ask a running agent to quit and wait until it has. True if none is left running.

    A copy that has started but can't be reached yet is waited for, then asked: taking it for
    "nothing is running" would leave it holding the files an installer is about to replace.
    """
    info = wait_for_agent(home, wait)
    if info is None:
        return not agent_starting(home)
    request_quit(info)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if not is_alive(info, timeout=1.0):
            return True
        time.sleep(0.2)
    return False


def self_command(*args: str) -> list[str]:
    """The command line that runs this app again with `args`, frozen or from source."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, "-m", "stealth_app", *args]
