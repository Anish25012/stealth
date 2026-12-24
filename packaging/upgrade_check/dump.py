"""Write down what each made-up person's profile holds, as JSON.

    python packaging/upgrade_check/dump.py <file to write>

Run with the source of the version that last had the profile open. The database is first
opened as it lies, without Stealth's own opening code, so the schema version written down is
the one the installed app left and not one this script brought it to.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import common

import stealth
from stealth.cases.state import all_cases
from stealth.db import events
from stealth.db.connection import open_db
from stealth.profiles import keys


def needs_you(profile: Any) -> list[dict[str, str]] | None:
    """The to-do list as the app shows it (0.5.0 on; earlier versions had no such list)."""
    try:
        from stealth_app import tasks
    except ImportError:
        return None
    return [
        {
            "company": t.company,
            "group": t.group,
            "text": t.text,
            "button": t.button,
            "href": t.href,
            "external": t.external,
        }
        for t in tasks.for_profile(profile)
    ]


def main(out: Path) -> None:
    store = common.store()
    people = []
    for profile_id in store.list_ids():
        database = store.root / profile_id / "stealth.db"
        raw = open_db(database, keys.load_db_key(store.secrets, profile_id))
        schema_as_left = raw.execute("PRAGMA user_version").fetchone()[0]
        raw.close()
        with store.open(profile_id) as profile:
            conn = profile.conn
            settings = profile.settings()
            cases = []
            for c in all_cases(conn):
                cases.append(
                    {
                        "broker": c.broker_id,
                        "name": c.broker_name,
                        "contact": c.contact,
                        "method": c.method,
                        "status": c.status.value,
                        "round": c.round,
                        "deadline_on": c.deadline_on,
                        "complaint_on": c.complaint_on,
                        "last_request_on": c.last_request_on,
                        "next_action_on": c.next_action_on,
                        "events": [
                            {
                                "type": e["type"],
                                "at": e["at"],
                                "actor": e.get("actor"),
                                "payload": e["payload"],
                            }
                            for e in events.for_case(conn, c.id)
                        ],
                    }
                )
            messages = [
                dict(row)
                for row in conn.execute(
                    "SELECT c.broker_id AS broker, m.direction, m.kind, m.occurred_at, m.subject"
                    " FROM message m JOIN cases c ON c.id = m.case_id ORDER BY m.id"
                )
            ]
            people.append(
                {
                    "id": profile_id,
                    "name": profile.person().display_name,
                    "schema_as_left": schema_as_left,
                    "schema_now": conn.execute("PRAGMA user_version").fetchone()[0],
                    "chain_ok": events.verify_chain(conn),
                    "settings": {
                        name: getattr(settings, name, None)
                        for name in (
                            "autopilot",
                            "auto_complaints",
                            "auto_run",
                            "last_auto_run",
                            "last_auto_result",
                            "forms",
                            "daily_send_limit",
                        )
                    },
                    "cases": cases,
                    "messages": messages,
                    "events_total": conn.execute("SELECT COUNT(*) FROM event").fetchone()[0],
                    "needs_you": needs_you(profile),
                }
            )
    common.write_json(out, {"read_with": stealth.__version__, "people": people})
    for p in people:
        print(
            f"{p['name']}: schema {p['schema_as_left']}, {len(p['cases'])} cases, "
            f"last check: {p['settings']['last_auto_result']}"
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
