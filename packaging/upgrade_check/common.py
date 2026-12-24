"""Shared by the upgrade check's scripts. Made-up people only; mail goes to local servers only.

The check (see the `upgrade` job in .github/workflows/ci.yml) installs the last released
version with its real installer, gives it a made-up profile with months of history, updates it
with the new installer, and records every email the new version's first daily check sends.

Each script runs with the source of one version on PYTHONPATH: the released one to make the
history, the matching one to read a profile back. So everything here keeps to the parts of
Stealth that both versions have.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from stealth.core.secrets import KeyringStore
from stealth.profiles.store import ProfileStore

# The local test servers' password. No real mailbox has it.
PASSWORD = "made-up-mailbox-password"  # noqa: S105
PEOPLE = [
    # (name, email, home address, months since the first letters)
    # Three months: most companies never answered, had a formal complaint and are ready for
    # the regulator; some settled and have just been asked again; one was given more time
    # after its complaint and is late again today.
    ("Alex Example", "alex.example@example.org", "1 Example Road, London, SW1A 1AA", 3),
    # One month: the deadline passes today for every company that hasn't answered, so the
    # first day after the update is the day their formal complaints fall due.
    ("Sam Sample", "sam.sample@example.org", "2 Sample Street, Leeds, LS1 1AA", 1),
]


class FileStore:
    """Secrets in a file, for trying these scripts on a developer's own computer without
    touching its real password store. The check itself uses the real store of a throwaway
    machine, because that is where an installed Stealth looks."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        values: dict[str, str] = json.loads(self.path.read_text(encoding="utf-8"))
        return values

    def get(self, name: str) -> str | None:
        return self._read().get(name)

    def set(self, name: str, value: str) -> None:
        values = self._read()
        values[name] = value
        self.path.write_text(json.dumps(values), encoding="utf-8")

    def delete(self, name: str) -> None:
        values = self._read()
        if values.pop(name, None) is not None:
            self.path.write_text(json.dumps(values), encoding="utf-8")


def secrets() -> Any:
    path = os.environ.get("UPGRADE_CHECK_SECRETS")
    return FileStore(Path(path)) if path else KeyringStore()


def store() -> ProfileStore:
    """The data folder an installed Stealth uses (or $STEALTH_HOME), with its password store."""
    return ProfileStore(secrets())


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1, default=str), encoding="utf-8")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))
