"""A read-only report on what waits under "Needs you" in a real profile, for the maintainer.

    python tools/needs_report.py OUT.json [--replies]

It opens the database read-only (nothing is migrated, written or sent) and writes company names,
statuses and Stealth's own reasons. With `--replies` it adds each waiting reply's own words, and
every string from the profile, including the stored reading, goes through
`stealth.core.redact.safe` first: the person's details are blanked, and a field where the check
still finds one is withheld whole, never written. To read a reply as it really is, don't use
this: give the stored file to a model on the person's own computer instead.

Run it from the clean worktree kept for the real profile (see CLAUDE.md), never from a build
under test.
"""

from __future__ import annotations

import argparse
import email
import email.policy
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

WITHHELD = "[withheld: blanking missed a detail]"
WAITING = ("replied", "needs_you", "id_requested", "bounced", "awaiting_form")


def _redact() -> Any:
    try:
        from stealth.core import redact

        return redact
    except ImportError:  # an older worktree: use the module beside this tool
        path = Path(__file__).resolve().parents[1] / "src" / "stealth" / "core" / "redact.py"
        spec = importlib.util.spec_from_file_location("stealth_redact", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules["stealth_redact"] = module
        spec.loader.exec_module(module)
        return module


def report(replies: bool) -> dict[str, Any]:
    import sqlcipher3

    from stealth.inbox import classifier
    from stealth.profiles import keys
    from stealth.profiles.store import Profile
    from stealth_cli.main import _store

    redact = _redact()
    store = _store()
    pid = store.active_id()
    folder = store.root / pid
    conn = sqlcipher3.connect(
        f"file:{(folder / 'stealth.db').as_posix()}?mode=ro", uri=True, isolation_level=None
    )
    conn.execute("PRAGMA cipher_log_level = NONE")
    conn.execute(f"""PRAGMA key = "x'{keys.load_db_key(store.secrets, pid).hex()}'" """)
    conn.row_factory = sqlcipher3.Row
    conn.execute("PRAGMA query_only = ON")
    profile = Profile(id=pid, folder=folder, conn=conn, secrets=store.secrets)
    person = profile.person()
    account = profile.mail_account()
    extra = [account.address, account.username or ""] if account else []
    extra += [row["given_by"] or "" for row in profile.consents()]
    withheld = 0

    def clean(value: Any, domain: str) -> Any:
        nonlocal withheld
        try:
            return redact.safe(value, person, [domain], extra)
        except redact.LeakError:
            withheld += 1
            return WITHHELD

    items = []
    marks = ",".join("?" * len(WAITING))
    query = f"SELECT * FROM cases WHERE status IN ({marks}) ORDER BY broker_name"  # noqa: S608
    for case in conn.execute(query, WAITING).fetchall():
        domain = case["broker_domain"] or ""
        item: dict[str, Any] = {
            "company": case["broker_name"],
            "status": case["status"],
            "method": case["method"],
            "category": case["category"],
            "round": case["round"],
        }
        sent = conn.execute(
            "SELECT kind FROM message WHERE case_id = ? AND direction = 'out' ORDER BY occurred_at",
            (case["id"],),
        )
        item["sent"] = [row["kind"] for row in sent]
        got = conn.execute(
            "SELECT * FROM message WHERE case_id = ? AND direction = 'in' ORDER BY occurred_at",
            (case["id"],),
        ).fetchall()
        item["replies"] = len(got)
        if replies:
            item["latest"] = []
            for message in got[-2:]:
                stored = folder / message["path"]
                body = ""
                if stored.is_file():
                    parsed = email.message_from_bytes(
                        stored.read_bytes(), policy=email.policy.default
                    )
                    part = parsed.get_body(preferencelist=("plain", "html"))
                    body = classifier.own_words(str(part.get_content())) if part else ""
                reading = json.loads(message["classification"] or "null")
                sender = (message["sender"] or "").rsplit("@", 1)[-1].strip("> ")
                item["latest"].append(
                    {
                        "kind": message["kind"],
                        "from_domain": clean(sender, domain),
                        "subject": clean(message["subject"] or "", domain),
                        "reading": json.loads(clean(reading, domain))
                        if reading is not None and clean(reading, domain) != WITHHELD
                        else (WITHHELD if reading is not None else None),
                        "words": clean(body[:1500], domain),
                    }
                )
        items.append(item)
    settings = profile.settings()
    conn.close()
    return {
        "autopilot": bool(settings.autopilot),
        "waiting": len(items),
        "withheld_fields": withheld,
        "items": items,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("out", type=Path)
    parser.add_argument("--replies", action="store_true")
    args = parser.parse_args()
    result = report(args.replies)
    args.out.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    # Counts only on the screen: the file is for the person.
    print(f"{result['waiting']} waiting; {result['withheld_fields']} fields withheld")
    return 0


if __name__ == "__main__":
    sys.exit(main())
