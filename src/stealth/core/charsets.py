"""Turning the bytes of an email or a web page into words.

Whoever wrote it says which letters it uses, and Python would take their word for it. Some of
those it knows give half a letter, which no page can show (UTF-7), or take time that grows with
the square of the length (punycode). So only the ones in real use are read as what they say they
are. Anything else is read as UTF-8, with a mark for each letter that isn't."""

from __future__ import annotations

import re

KNOWN = frozenset(
    {
        *("iso-8859-1", "latin-1", "latin1", "iso-8859-2", "iso-8859-15", "koi8-r"),
        *("windows-1250", "windows-1251", "windows-1252", "cp1252"),
        *("gb2312", "gbk", "gb18030", "big5", "shift_jis", "euc-jp", "euc-kr", "iso-2022-jp"),
    }
)
HALF_A_LETTER = re.compile("[\ud800-\udfff]")


def decoded(data: bytes, charset: str | None) -> str:
    """The words. Never raises, and takes time in proportion to the length."""
    name = str(charset or "").strip().lower()
    text = data.decode(name if name in KNOWN else "utf-8", errors="replace")
    return HALF_A_LETTER.sub("\N{REPLACEMENT CHARACTER}", text)
