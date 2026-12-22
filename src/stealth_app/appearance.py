"""The look the person chose: dark, light, or whatever Windows is set to.

It's kept in a small file in Stealth's data folder, not in the window's own storage. The window
runs in private mode and the server takes a new port each launch, so anything the page saved
itself was gone the next time Stealth opened. The server writes the choice into each page, so
the right colours are there from the first paint.
"""

from __future__ import annotations

import json
from pathlib import Path

from stealth.core import paths

THEMES = ("dark", "light", "system")
DEFAULT = "dark"


def _file(home: Path | None) -> Path:
    return (home or paths.app_home()) / "appearance.json"


def theme(home: Path | None = None) -> str:
    try:
        chosen = json.loads(_file(home).read_text("utf-8")).get("theme")
    except (OSError, ValueError, AttributeError):
        return DEFAULT
    return chosen if chosen in THEMES else DEFAULT


def set_theme(chosen: str, home: Path | None = None) -> str:
    """Save the choice. Anything unknown is ignored, and the current choice returned."""
    if chosen not in THEMES:
        return theme(home)
    paths.ensure_private_dir(_file(home).parent)
    _file(home).write_text(json.dumps({"theme": chosen}, indent=1), "utf-8")
    return chosen
