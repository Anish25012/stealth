"""Where companies' removal forms really are, as last seen.

The broker list names a page on the company's site, which is often only the page that links to
the form, and some companies keep the form on somebody else's site. `forms.json` holds, by
company, the exact address of the form (`url`), the page on the company's own site it was reached
from (`linked_from`), where the form is sent if that is another site again (`sends_to`), the
company's new name on the web if its own site has moved (`moved_to`), and the date it was `seen`.

A record is used only while `stealth.forms.flow.AVAILABLE` is on, and then only if `url` and
`sends_to` are both on the company's own site, by the same test as the broker list's address, and
there is no `moved_to`: all it changes is which page of that site is opened first. Any other
record needs `stealth.forms.flow.OTHER_SITES_ALLOWED` as well."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any


@dataclass(frozen=True)
class FormRecord:
    url: str
    linked_from: str
    seen: str
    sends_to: str = ""
    moved_to: str = ""

    @property
    def pages(self) -> frozenset[str]:
        """The form's own address, and the one it is sent to if that is another site."""
        return frozenset({self.url, self.sends_to} - {""})


def document() -> dict[str, Any]:
    text = (resources.files("stealth.registry") / "forms.json").read_text("utf-8")
    data: dict[str, Any] = json.loads(text)
    return data


@cache
def records() -> dict[str, FormRecord]:
    return {company: FormRecord(**record) for company, record in document().items()}
