"""Loading and choosing brokers."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

import jsonschema

from stealth.core import paths
from stealth.core.errors import RegistryError
from stealth.core.jurisdictions import Jurisdiction
from stealth.profiles.models import Settings


@dataclass(frozen=True)
class Broker:
    id: str
    name: str
    domain: str
    region: str
    category: str
    method: str
    email: str | None
    form_url: str | None
    notes: str
    source: str
    last_verified: str
    laws: tuple[str, ...]
    tier: str
    confidence: float
    reply_domains: tuple[str, ...] = field(default=())

    @property
    def all_domains(self) -> tuple[str, ...]:
        """Every domain a genuine reply from this company might come from."""
        own = (self.email.rsplit("@", 1)[1].lower(),) if self.email else ()
        return (self.domain.lower(), *own, *(d.lower() for d in self.reply_domains))


@dataclass(frozen=True)
class Selection:
    """A broker chosen for a person, and how to approach it."""

    broker: Broker
    tier: str  # "core": a law clearly applies. "extended": only if they reach into the UK.


def _schema() -> dict[str, Any]:
    text = (resources.files("stealth.registry") / "schema.json").read_text("utf-8")
    data: dict[str, Any] = json.loads(text)
    return data


def validate(document: Any, origin: str) -> None:
    try:
        jsonschema.validate(document, _schema())
    except jsonschema.ValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path)
        raise RegistryError(
            f"The broker list in {origin} is invalid at {where}: {exc.message}"
        ) from exc


def _to_broker(raw: dict[str, Any]) -> Broker:
    fields = {
        **raw,
        "laws": tuple(raw["laws"]),
        "reply_domains": tuple(raw.get("reply_domains", ())),
    }
    return Broker(**fields)


def _packaged_file() -> Traversable:
    return resources.files("stealth.registry") / "data" / "brokers.json"


def packaged_document() -> dict[str, Any]:
    text = _packaged_file().read_text("utf-8")
    data: dict[str, Any] = json.loads(text)
    return data


_checked: set[str] = set()


def _checked_packaged() -> dict[str, Any]:
    """The list that came with the app, checked against the schema once for each distinct
    content: it can't change while Stealth runs, and checking takes about a second, which every
    page that asked would otherwise pay. Different bytes are always checked again."""
    data = packaged_document()
    mark = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    if mark not in _checked:
        validate(data, "the app")
        _checked.add(mark)
    return data


def current_document(home: Path | None = None) -> dict[str, Any]:
    """The newest genuine list: a signed download if it's newer, else the one in the app."""
    return _current(home)[0]


def _current(home: Path | None = None) -> tuple[dict[str, Any], bool]:
    """`current_document`, and whether the answer holds while the files stay as they are."""
    from stealth.registry import updater

    packaged = _checked_packaged()
    downloaded, settled = updater.read_cached(home)
    if downloaded is not None and downloaded["version"] > packaged["version"]:
        return downloaded, settled
    return packaged, settled


# The files last read, as they were just before, and the brokers in them.
_loaded: tuple[object, dict[str, Broker]] | None = None


def _mark(path: Path) -> tuple[str, int, int] | None:
    """A file's place, time and size, which tell whether it has changed. None if there's none."""
    try:
        found = path.stat()
    except OSError:
        return None
    return str(path), found.st_mtime_ns, found.st_size


def load_registry(extra_path: Path | None = None) -> dict[str, Broker]:
    """The full registry, with the person's own `brokers_extra.json` layered over it. Read
    again only when one of its files, or the key a download must be signed with, changes."""
    global _loaded
    from stealth.registry import signing, updater

    extra = extra_path or paths.extra_brokers_file()
    downloaded = updater.folder()
    marks = (
        packaged_document,
        signing.BROKER_LIST_PUBLIC_KEY,
        _mark(Path(str(_packaged_file()))),
        _mark(downloaded / "brokers.json"),
        _mark(downloaded / "brokers.json.sig"),
        _mark(extra),
    )
    held = _loaded
    if held is None or held[0] != marks:
        # Noted before they are read: a file that changes meanwhile is read again next time.
        brokers, settled = _read_registry(extra)
        held = (marks, brokers)
        # A download that couldn't be read this once is tried again at the next call. Until
        # then the list in the app stands in, and nothing remembers that.
        _loaded = held if settled else None
    return dict(held[1])


def _read_registry(extra: Path) -> tuple[dict[str, Broker], bool]:
    """The brokers, and whether the downloaded list could be read (`_current`)."""
    document, settled = _current()
    merged = {b["id"]: b for b in document["brokers"]}
    if extra.exists():
        try:
            # utf-8-sig: PowerShell and some Windows editors start the file with a byte order mark.
            extras = json.loads(extra.read_text("utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise RegistryError(
                f"{extra.name} isn't valid JSON.",
                hint=f"Line {exc.lineno}: {exc.msg}",
            ) from exc
        validate(extras, extra.name)
        merged.update({b["id"]: b for b in extras["brokers"]})
    return {k: _to_broker(v) for k, v in merged.items()}, settled


def _choose(
    brokers: dict[str, Broker],
    jurisdiction: Jurisdiction,
    *,
    skip: frozenset[str] = frozenset(),
    include_extended: bool = False,
) -> list[Selection]:
    chosen = []
    seen_contacts: set[str] = set()
    # Best entries first, so when several share an address the most reliable one represents them.
    ordered = sorted(brokers.values(), key=lambda b: (b.tier != "core", -b.confidence, b.id))
    for broker in ordered:
        if broker.id in skip:
            continue
        core = broker.tier == "core" and bool(jurisdiction.law_tags & set(broker.laws))
        if not core and not include_extended:
            continue
        # Networks of sites often share one privacy inbox. One letter covers them all, and twelve
        # identical letters to the same address would only look like spam.
        contact = broker.email.lower() if broker.email else None
        if contact and contact in seen_contacts:
            continue
        if contact:
            seen_contacts.add(contact)
        chosen.append(Selection(broker, "core" if core else "extended"))
    return sorted(chosen, key=lambda s: s.broker.id)


def select_brokers(
    brokers: dict[str, Broker], jurisdiction: Jurisdiction, settings: Settings
) -> list[Selection]:
    """Choose who to write to.

    Core means a high-confidence entry under a law this person can actually use. Everything else
    is extended: writing to it shares personal details with a company that may owe them nothing,
    so it happens only if they opt in.
    """
    return _choose(
        brokers,
        jurisdiction,
        skip=frozenset(settings.skip_brokers),
        include_extended=settings.include_extended,
    )


def counts(brokers: dict[str, Broker], jurisdiction: Jurisdiction) -> dict[str, int]:
    """The honest numbers the app and README quote: distinct contacts, not list entries."""
    default = [s.broker for s in _choose(brokers, jurisdiction)]
    everything = _choose(brokers, jurisdiction, include_extended=True)
    return {
        "total": len(everything),
        "default": len(default),
        "default_email": sum(b.method == "email" for b in default),
        "default_form": sum(b.method == "form" for b in default),
        "optional": len(everything) - len(default),
    }
