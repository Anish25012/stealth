"""Say what the update did to the made-up profiles, and stop the build if it did harm.

    python packaging/upgrade_check/compare.py [--same] <out folder>
                                              [<released version> <new version>]

Reads what the other scripts wrote: the history (`seed.json`), each profile before the first
day (`before.json`, and `restored.json` just after the update), after one day with the released
version (`after-old.json`, with the
emails it sent in `old/sent.json`), and after the same day with the new version on an
identical copy (`after-new.json`, `new/sent.json`). Needs nothing of Stealth's.

Prints every email the new version sent, in full, and how that differs from the released
version's day. Every difference in what the two versions sent, and in how they left a company, is
marked "DIFFERENT" where it is found and listed again at the very end, for a person to judge. With
`--same`, for a release that must change nothing, any of them is a failure too.

These are always failures:

- a profile that didn't open, lost a case, an event or an email, or wasn't checked today;
- a formal complaint to a company that already had this round's;
- an email only the new version sent, to a company whose request was settled or was already
  with the regulator;
- an email to anyone but a company's own contact address or the person;
- an email the profile has no record of;
- a web form filled in, or a confirmation link opened that goes through another site;
- anything more sent when the app is started a second time the same day.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

SETTLED = {"removed", "no_data", "skipped", "ico_ready", "escalated"}
STATE = ("status", "round", "contact", "deadline_on", "next_action_on", "complaint_on")
FORM_EVENTS = {"form_filled", "form_attempt", "form_ready", "form_blocked"}
RULE = "=" * 78
LOUD = "!" * 78


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def by_name(dump: Any) -> dict[str, Any]:
    return {p["name"]: p for p in dump["people"]}


def by_broker(person: Any) -> dict[str, Any]:
    return {c["broker"]: c for c in person["cases"]}


def sent_on(person: Any, today: str) -> list[tuple[str, str]]:
    """(company, kind) of every email the profile records as sent today."""
    return sorted(
        (m["broker"], m["kind"])
        for m in person["messages"]
        if m["direction"] == "out" and str(m["occurred_at"])[:10] >= today
    )


def new_events(case: Any, today: str) -> list[Any]:
    return [e for e in case["events"] if str(e["at"])[:10] >= today]


def identity(message: Any) -> tuple[Any, ...]:
    return tuple(message[k] for k in ("broker", "direction", "kind", "subject", "occurred_at"))


REFERENCE = re.compile(r"STL-[0-9A-F]{8}")
INSIDE = re.compile(r"/(?![/\\])")  # a path inside the app: "//host" and "/\\host" are not


class Checks:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.differences: list[str] = []  # between the two versions: right or wrong, not to miss

    def __call__(self, ok: bool, what: str, detail: object = "") -> None:
        line = what if not detail else f"{what}: {detail}"
        print(("  ok    " if ok else "  FAIL  ") + line)
        if not ok:
            self.failures.append(line)

    def differs(self, what: str) -> None:
        print(f"  DIFFERENT  {what}")
        self.differences.append(what)


def the_profile(check: Checks, b: Any, r: Any, o: Any, n: Any, today: str) -> None:
    print("\nThe profile after the update")
    if r is not None:
        same = all(r[k] == b[k] for k in ("schema_as_left", "events_total", "messages"))
        same = same and r["settings"] == b["settings"]
        check(same, "the new version started from the history exactly as it was left")
    schemas = f"schema {b['schema_as_left']} to {n['schema_as_left']}"
    if n["schema_now"] > b["schema_as_left"]:
        updated = n["schema_as_left"] > b["schema_as_left"]
        check(updated, "the installed app updated the database", schemas)
    else:  # a version that changes nothing in the database
        same = n["schema_as_left"] == b["schema_as_left"]
        check(same, "the database needed no update, and the installed app made none", schemas)
    check(n["schema_as_left"] == n["schema_now"], "and left nothing for a later opening to update")
    check(n["chain_ok"], "the history's checksums still add up")
    before, after = by_broker(b), by_broker(n)
    counts = f"{len(before)} before, {len(after)} after"
    check(set(before) <= set(after), "every case is still there", counts)
    counts = f"{b['events_total']} before, {n['events_total']} after"
    check(n["events_total"] >= b["events_total"], "no event lost", counts)
    kept = {identity(m) for m in n["messages"]}
    lost = [identity(m) for m in b["messages"] if identity(m) not in kept]
    earlier = f"every earlier letter and reply is still on record ({len(b['messages'])})"
    check(not lost, earlier, lost)
    result = n["settings"]["last_auto_result"] or ""
    check(str(n["settings"]["last_auto_run"])[:10] >= today, "today's check ran", result)
    check(not result.startswith("Couldn't"), "and finished")
    ran = str(o["settings"]["last_auto_run"])[:10] >= today
    check(ran, "so did the released version's, for comparison", o["settings"]["last_auto_result"])
    check(n["settings"].get("forms") in (None, "off"), "web forms are off")


def the_emails(
    check: Checks, person: Any, b: Any, o: Any, n: Any, old: list[Any], new: list[Any], first: Any
) -> None:
    today, (was_version, version) = person["today"], person["versions"]
    before, after = by_broker(b), by_broker(n)
    sent_o, sent_n = sent_on(o, today), sent_on(n, today)
    name = person["name"]
    print(f"\nEmails on the first day: {len(old)} with {was_version}, {len(new)} with {version}")
    only_o = sorted((Counter(sent_o) - Counter(sent_n)).elements())
    only_n = sorted((Counter(sent_n) - Counter(sent_o)).elements())
    for label, rows in (
        (f"only {was_version} sent", only_o),
        (f"only {version} sent", only_n),
        ("both sent", sorted((Counter(sent_n) & Counter(sent_o)).elements())),
    ):
        print(f"  {label}: {len(rows)}")
        for broker, kind in rows:
            c = before.get(broker, {})
            was = f"{c.get('status')}, round {c.get('round')}, complaint {c.get('complaint_on')}"
            print(f"    {kind:<10} {broker:<28} was {was}")
    for whose, rows in ((was_version, only_o), (version, only_n)):
        for broker, kind in rows:
            check.differs(f"{name}: only {whose} sent {broker} an email ({kind})")
    for text in reworded(old, new):
        check.differs(f"{name}: {text}")

    def same_round(broker: str) -> bool:
        return bool(before[broker]["round"] == after[broker]["round"])

    print("\nChecks on what the new version sent")
    counts = f"{len(new)} sent, {len(sent_n)} recorded"
    check(len(new) == len(sent_n), "every email handed over is on record", counts)
    # Each email went to the address of the company it is on record for, and nowhere else
    # (but for the person's own copy). An email belongs to the case whose reference is in its
    # subject.
    owner: dict[str, set[str]] = {}
    for m in n["messages"]:
        for ref in REFERENCE.findall(m["subject"] or ""):
            owner.setdefault(ref, set()).add(m["broker"])
    strays = []
    for m in new:
        brokers = set().union(*(owner.get(ref, set()) for ref in REFERENCE.findall(m["subject"])))
        meant = [after[broker]["contact"] for broker in brokers]
        went = [r for r in m["envelope_to"] if r != person["address"]]
        if len(brokers) != 1 or went != meant:
            strays.append(f"{m['subject']} to {', '.join(went)}")
    check(not strays, "each to the company it is on record for, and no one else", strays)
    twice = [
        x
        for x in sent_n
        if x[1] == "complaint" and before[x[0]]["complaint_on"] and same_round(x[0])
    ]
    check(not twice, "no second formal complaint in a round", twice or "")
    repeated = sorted({x for x in sent_n if sent_n.count(x) > 1})
    check(not repeated, "no company was sent the same kind of email twice", repeated or "")
    woken = [
        x
        for x in sent_n
        if x not in sent_o and before[x[0]]["status"] in SETTLED and same_round(x[0])
    ]
    check(not woken, "nothing new to a settled company", woken or "")
    forms = [
        (c["broker"], e["type"])
        for c in after.values()
        for e in new_events(c, today)
        if e["type"] in FORM_EVENTS
    ]
    check(not forms, "no web form filled in or sent", forms or "")
    # Both versions sending the same proves little if neither read the day's replies.
    earlier = {identity(m) for m in b["messages"]}
    answered = {broker for role, broker in person["roles"].items() if role.startswith("d1_")}
    for whose, day in ((version, n), (was_version, o)):
        read = {
            m["broker"]
            for m in day["messages"]
            if m["direction"] == "in" and identity(m) not in earlier
        }
        unread = sorted(answered - read)
        check(not unread, f"{whose} read every reply that came on the first day", unread)
    relay = after[person["roles"]["d1_relay"]]
    happened = new_events(relay, today)
    opened = [
        e for e in happened if e["type"] == "autopilot" and e["payload"].get("what") == "verify"
    ]
    check(not opened, "the link through another site was not opened")
    todo = n["needs_you"]
    check(todo is not None, "the new version's Needs you list could be read")
    todo = todo or []
    outside = [t["text"] for t in todo if t["external"] or not INSIDE.match(t["href"])]
    check(not outside, "no button under Needs you opens a link from an email", outside)
    if before[relay["broker"]]["status"] == "sent":  # only a waiting case is looked at for a link
        person["tested"].append("link")
        left = [e["payload"] for e in happened if e["type"] == "verify_skipped"]
        reasons = [p.get("reason", "") for p in left]
        check(any("another website" in r for r in reasons), "and was left for the person", reasons)
        check([p.get("held") for p in left] == [True], "as held back, not as refused")
        mine = [t["button"] for t in todo if t["href"] == f"/cases/{relay['broker']}"]
        check(mine == ["Read the reply"], "and its reply is under Needs you to read", mine)
    again = f"{first.get(person['id'])} then, {len(new)} at the end"
    same = first.get(person["id"]) == len(new)
    check(same, "a second start the same day sent nothing more", again)


def reworded(old: list[Any], new: list[Any]) -> list[str]:
    """Where both versions sent an address as many emails, but not in the same words. A reference
    given to a new request that day is different every time, so references aren't compared."""

    def words(mail: list[Any]) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for m in mail:
            text = " ".join(f"{m['subject']} {m['body']}".split())
            found.setdefault(", ".join(sorted(m["envelope_to"])), []).append(
                REFERENCE.sub("STL-", text)
            )
        return {to: sorted(texts) for to, texts in found.items()}

    was, now = words(old), words(new)
    return [
        f"what was sent to {to} isn't worded the same"
        for to in sorted(was.keys() & now.keys())
        if len(was[to]) == len(now[to]) and was[to] != now[to]
    ]


def left_differently(old: Any, new: Any) -> str:
    """How two versions left one company's request, if not the same."""
    keys = [k for k in STATE if old.get(k) != new.get(k)]
    return ", ".join(f"{k} {old.get(k)} or {new.get(k)}" for k in keys)


def the_companies(check: Checks, person: Any, b: Any, o: Any, n: Any) -> None:
    today, (was_version, version) = person["today"], person["versions"]
    before, old, new = by_broker(b), by_broker(o), by_broker(n)
    print("\nThe companies with a part to play: before, then after each version's day")
    for role, broker in person["roles"].items():
        row = f"{before[broker]['status']:<15} {old[broker]['status']:<15} {new[broker]['status']}"
        print(f"  {role:<18} {broker:<26} {row}")
        for e in new_events(new[broker], today):
            p = e["payload"]
            detail = p.get("reason") or p.get("what") or p.get("reading") or p.get("outcome") or ""
            print(f"      {version}: {e['type']} {detail}")
    moved = sorted(
        (x, before[x]["status"], old[x]["status"], new[x]["status"])
        for x in before
        if old[x]["status"] != new[x]["status"] and x not in person["roles"].values()
    )
    print(f"\nOther companies left in a different state by the two versions: {len(moved)}")
    for x, was, with_old, with_new in moved:
        print(f"  {x:<28} was {was:<15} {was_version}: {with_old:<15} {version}: {with_new}")
    for x in sorted(old.keys() | new.keys()):
        if x not in old or x not in new:
            whose = version if x in new else was_version
            check.differs(f"{person['name']}: only {whose} has a request to {x}")
        elif how := left_differently(old[x], new[x]):
            check.differs(f"{person['name']}: {x} was left with {how} ({was_version} or {version})")
    if n["needs_you"] is not None:
        print(f"\nNeeds you, after the new version's day: {len(n['needs_you'])}")
        for t in n["needs_you"]:
            print(f"  [{t['group']}] {t['text']}  ({t['button']})")


def main(out: Path, versions: list[str], *, same: bool = False) -> int:
    seed = read(out / "seed.json")
    today = str(seed["today"])
    dumps = [read(out / f) for f in ("before.json", "after-old.json", "after-new.json")]
    before, old, new = (by_name(d) for d in dumps)
    old_mail, new_mail = read(out / "old" / "sent.json"), read(out / "new" / "sent.json")
    first = read(out / "new" / "first.json")
    restored = by_name(read(out / "restored.json")) if (out / "restored.json").exists() else {}
    if versions:
        assert restored, "no restored.json: was the profile looked at after the update?"
    read_with = [dumps[1]["read_with"], dumps[2]["read_with"]]
    check = Checks()
    tested: list[str] = []

    print(f"History made with Stealth {seed['made_with']}; first day after the update: {today}")
    print(f"Compared: one day with {read_with[0]}, the same day with {read_with[1]}")
    if versions:  # each script ran with the source it was meant to
        check(seed["made_with"] == versions[0], f"the history was made by {versions[0]}'s code")
        ok = read_with == versions
        check(ok, "each version's day was read back with its own code", read_with)
    for entry in seed["people"]:
        name = entry["name"]
        person = {**entry, "today": today, "versions": read_with, "tested": tested}
        b, o, n = before[name], old[name], new[name]
        mine_old = [m for m in old_mail if m["person"] == name]
        mine_new = [m for m in new_mail if m["person"] == name]
        began = f"first letters {person['first_day']}, {person['months']} month(s) ago"
        print(f"\n{RULE}\n{name}  ({began})")
        the_profile(check, b, restored.get(name), o, n, today)
        the_emails(check, person, b, o, n, mine_old, mine_new, first)
        the_companies(check, person, b, o, n)
        print(f"\nEvery email {read_with[1]} sent for {name} on its first day")
        for m in mine_new:
            print(f"\n--- To: {m['to']}   (delivered to {', '.join(m['envelope_to'])})")
            print(f"    Subject: {m['subject']}\n")
            print("\n".join("    " + line for line in m["body"].strip().splitlines()))

    print(f"\n{RULE}")
    check("link" in tested, "a link through another site was put to the test for someone")
    if check.differences:
        found = len(check.differences)
        print(f"\n{LOUD}\nTHE TWO VERSIONS DID NOT DO THE SAME ({found}). Read each of these:")
        for difference in check.differences:
            print(f"!! {difference}")
        print(LOUD)
        if same:
            check.failures.append(f"{found} differences, in a release that must change nothing")
    else:
        print("The two versions sent the same emails and left every company the same.")
    if check.failures:
        print(f"{len(check.failures)} FAILED:")
        for failure in check.failures:
            print("  " + failure)
        return 1
    print("All checks passed" + (", but see the differences above." if check.differences else "."))
    return 0


if __name__ == "__main__":
    given = [a for a in sys.argv[1:] if a != "--same"]
    raise SystemExit(main(Path(given[0]), given[1:3], same="--same" in sys.argv[1:]))
