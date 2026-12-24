"""Stand in for an installed Stealth, to try the other scripts without an installer.

    python packaging/upgrade_check/tick.py

Does what the app's scheduler does a minute and a half after it starts: one daily check for
every person who is due. The check proper (the `upgrade` job) starts the installed app
instead; this is only for a dry run on a developer's computer, with $STEALTH_HOME and
$UPGRADE_CHECK_SECRETS pointing at throwaway places. It refuses any connection that isn't to
this computer.
"""

from __future__ import annotations

import socket
from datetime import timedelta
from typing import Any

import common

import stealth
from stealth_app.scheduler import STARTUP_GRACE, Scheduler
from stealth_app.workspace import RealWorkspace

_connect = socket.socket.connect


def _local_only(self: socket.socket, address: Any) -> Any:
    host = address[0] if isinstance(address, tuple) else address
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise OSError(f"the dry run doesn't go online (it was asked for {host})")
    return _connect(self, address)


def main() -> None:
    socket.socket.connect = _local_only  # type: ignore[method-assign]
    scheduler = Scheduler(RealWorkspace(common.store()))
    scheduler.started -= STARTUP_GRACE + timedelta(seconds=1)
    for outcome in scheduler.tick():
        print(f"Stealth {stealth.__version__}: {outcome.name}: ran={outcome.ran}: {outcome.result}")


if __name__ == "__main__":
    main()
