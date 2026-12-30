"""No email anybody can write freezes the reader, and none takes it long.

Every pattern in the reader's modules is tried on the same strings, whatever it is for: they are
found by looking, so a new one is tried without being listed. It is done in another process, which
is stopped when one string takes too long: nothing can stop a pattern that has begun."""

import contextlib
import multiprocessing
import re
import sys
import time
from email.message import Message
from multiprocessing.connection import Connection
from types import ModuleType

import pytest

from stealth.inbox import classifier, names, understood

MODULES = (understood, names, classifier)
# Each a mark, a figure or a word, with and without a gap after it.
MARKS = [", ", ",", ". ", ".", "- ", "-", "> ", ">", ":", "; ", "(", '"', "'", "*", "_", "/"]
FIGURES = ["1 ", "1", "1.1.11 ", "1/1/11 ", "01:02 ", "x@x.xx "]
WORDS = [
    "a ",
    "a",
    "a,",
    "ab ",
    "On ",
    "at ",
    "wrote ",
    "the ",
    "and ",
    "or ",
    "not ",
    "your data ",
]
ATOMS = [*MARKS, *FIGURES, *WORDS, "\n", "\t"]
TIMES = (30, 300)
BEFORE = ("", "On ", "Date: ", "From: ", "We have deleted your data.\n", "Regards,\n")
AFTER = ("", "X", "!")
ONE_PATTERN = 0.2  # seconds
ONE_EMAIL = 1.0
STUCK = 20.0  # with nothing heard from the other process: it is in a pattern that won't end


def patterns_in(module: ModuleType) -> dict[str, re.Pattern[str]]:
    """Every compiled pattern a module keeps, those inside its lists, tables and rules too."""
    found: dict[str, re.Pattern[str]] = {}

    def look(name: str, thing: object, deep: int = 0) -> None:
        if isinstance(thing, re.Pattern):
            if isinstance(thing.pattern, str):
                found[name] = thing
        elif deep > 4 or isinstance(thing, (str, bytes, type, ModuleType)):
            return
        elif isinstance(thing, dict):
            for key, value in thing.items():
                look(f"{name}[{key!r}]", value, deep + 1)
        elif isinstance(thing, (list, tuple, set, frozenset)):
            for i, value in enumerate(thing):
                look(f"{name}[{i}]", value, deep + 1)
        elif hasattr(thing, "__dataclass_fields__"):
            for field in thing.__dataclass_fields__:
                look(f"{name}.{field}", getattr(thing, field), deep + 1)

    for name, thing in vars(module).items():
        look(name, thing)
    return found


ALL = {
    f"{module.__name__.rpartition('.')[2]}.{name}": pattern
    for module in MODULES
    for name, pattern in patterns_in(module).items()
}


def words_of(pattern: re.Pattern[str]) -> list[str]:
    """The words written out in a pattern."""
    plain = re.sub(r"\\[a-zA-Z]|\(\?[a-zA-Z<!=]+", " ", pattern.pattern)
    return sorted(set(re.findall(r"[a-z]{2,}", plain.lower())))


def strings(atoms: list[str]) -> list[str]:
    return [
        before + atom * times + after
        for atom in atoms
        for times in TIMES
        for before in BEFORE
        for after in AFTER
    ]


def try_patterns(names_: list[str], said: Connection) -> None:
    common = strings(ATOMS)
    for name in names_:
        pattern = ALL[name]
        # Of its own words, the plain string and the two ends most likely to be tried in vain.
        # A long list of words is one choice among them: every one is tried, but not every way.
        own = [w + " " for w in words_of(pattern)]
        mine = strings(own) if len(own) <= 40 else [a * n + "X" for a in own for n in TIMES]
        for text in (*common, *mine):
            said.send((name, text[:60]))
            for way in (pattern.search, pattern.match, pattern.fullmatch):
                began = time.thread_time()
                way(text)
                if (took := time.thread_time() - began) > ONE_PATTERN:
                    said.send(("SLOW", f"{name} took {took:.2f}s on {text[:60]!r}"))
    said.send(("DONE", ""))


def try_emails(chosen: list[str], said: Connection) -> None:
    headers = Message()
    headers["From"] = "Privacy <privacy@acme.example>"
    letter = "Subject: Erasure request\nPlease erase all personal data you hold about me."
    for text in chosen:
        for body in (text, f"<p>{text}</p>"):
            for subject, words in (("Re: Erasure request", body), (text, "We deleted your data.")):
                said.send(("classify", text[:60]))
                began = time.thread_time()
                # "It can't be read" is an answer too, and a quick one: the person is shown it.
                with contextlib.suppress(classifier.UnreadableError):
                    classifier.classify(
                        subject,
                        words,
                        headers,
                        (),
                        "Acme Ltd",
                        ("sam@example.org",),
                        lambda: letter,
                    )
                if (took := time.thread_time() - began) > ONE_EMAIL:
                    said.send(("SLOW", f"classify took {took:.2f}s on {text[:60]!r}"))
    said.send(("DONE", ""))


def watched(work, given: list[str]) -> list[str]:
    """What was slow. One that never ends is stopped, and named: each string is said before it is
    tried, straight into the pipe, since a pattern lets nothing else in its process run."""
    context = multiprocessing.get_context("spawn")
    ours, theirs = context.Pipe(duplex=False)
    child = context.Process(target=work, args=(given, theirs), daemon=True)
    child.start()
    theirs.close()
    slow, last = [], ("starting", "")
    try:
        while ours.poll(120 if last[0] == "starting" else STUCK):
            heard = ours.recv()  # EOFError if the process died, which fails the test
            if heard[0] == "DONE":
                return slow
            if heard[0] == "SLOW":
                slow.append(heard[1])
            else:
                last = heard
        return [*slow, f"never ended: {last[0]} on {last[1]!r}"]
    finally:
        child.kill()
        child.join()


def test_the_patterns_are_found():
    assert len(ALL) > 150
    for name in ("understood._ANSWER", "understood._WHEN", "names._NAME_WORD", "classifier.ECHO"):
        assert name in ALL
    assert any(name.startswith("classifier.RULES[") for name in ALL)


@pytest.mark.parametrize("part", range(6))
def test_no_pattern_takes_long_on_anything(part):
    assert watched(try_patterns, sorted(ALL)[part::6]) == []


@pytest.mark.parametrize("part", range(4))
def test_no_email_takes_long_to_read(part):
    assert watched(try_emails, strings(ATOMS)[part::4]) == []


def test_one_that_never_ends_is_stopped_and_named(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "STUCK", 3.0)
    assert watched(never_ends, ["a"]) == ["never ended: a bad pattern on 'a'"]


def never_ends(given: list[str], said: Connection) -> None:
    said.send(("a bad pattern", given[0]))
    re.fullmatch(r"(a|a)+b", "a" * 60)
    said.send(("DONE", ""))


DELETED = "<p>We have deleted your data.</p>"
HTML = {
    "tags inside tags": "<b>" * 29_000,
    "ends that nothing opened": "<b>" * 499 + "</i>" * 29_000,
    "settings that never end": "<!--[if mso]>" + "<xml>" * 20_000 + "-->",
    "settings again and again": "<!--[if mso]>" + "<xml></xml>" * 9_000 + "-->",
    "a comment again and again": "<!--[if a]>x<![endif]-->" * 9_000,
    "a style of comments": f"<p style='{'/* ' * 20_000}'>x</p>",
    "a style of colours": f"<p style='{'color:rgba(250,250,' * 20_000}'>x</p>",
    "a style of backgrounds": f"<p style='{'background:' * 20_000}'>x</p>",
    "many style sheets": "".join(f"<style>.a{i}{{display:none}}</style>" for i in range(9_000)),
    "attributes without end": f"<p {'a ' * 240_000}>x</p>",
    "attributes in every tag": f"<p {'a ' * 400}>x</p>" * 550,
    "lines": "<br>x" * 25_000,
}


@pytest.mark.parametrize("name", HTML)
def test_no_layout_takes_long_to_read(name):
    assert watched(try_emails, [DELETED + HTML[name]]) == []
