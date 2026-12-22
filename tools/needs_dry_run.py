"""Needs you, before and after, for the maintainer's own profile. A dry run: nothing is sent.

    python tools/needs_dry_run.py OUT.md

The real profile is only read: its folder is copied to a throwaway folder, and everything
else happens to the copy (the database changes this version brings, reading stored replies again
with today's rules, working out the new Needs you list). No mailbox is opened, no website is
read, and the copy is deleted at the end. The copy keeps no keychain: it can't sign in to
anything. Every line written goes through `stealth.core.redact.safe`, which blanks the
person's details and refuses to write a line that still holds one.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

from stealth import addresses, autopilot, followups, reach
from stealth.cases.state import Status, all_cases
from stealth.core import redact
from stealth.core.paths import remove_folder
from stealth.core.secrets import MemoryStore
from stealth.custom import store as custom
from stealth.db.connection import migrate, open_db
from stealth.inbox import reread
from stealth.profiles import keys
from stealth.profiles.store import Profile
from stealth.registry.loader import load_registry
from stealth_app import tasks, views
from stealth_cli.main import _store

HANDLED = {
    Status.SENT: "Back to waiting for their answer. Nothing for you to do.",
    Status.EXTENDED: "Back to waiting for their answer. Nothing for you to do.",
    Status.REMOVED: "Recorded as deleted. Stealth asks again at the usual re-check.",
    Status.NO_DATA: "Recorded as holding nothing. Stealth asks again at the usual re-check.",
    Status.QUEUED: "Stealth writes to them by email.",
}


def run(out: Path) -> tuple[int, int, int]:
    store = _store()
    pid = store.active_id()
    key = keys.load_db_key(store.secrets, pid)
    scratch = Path(tempfile.mkdtemp(prefix="stealth-dryrun-"))
    try:
        folder = scratch / pid
        shutil.copytree(store.root / pid, folder)
        conn = open_db(folder / "stealth.db", key)
        try:
            migrate(conn)
            profile = Profile(id=pid, folder=folder, conn=conn, secrets=MemoryStore())
            lines, before, must, optional = _compare(profile)
        finally:
            conn.close()
    finally:
        remove_folder(scratch)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return before, must, optional


def _compare(profile: Profile) -> tuple[list[str], int, int, int]:
    person = profile.person()
    account = profile.mail_account()
    extra = [account.address, account.username or ""] if account else []

    def clean(text: str, domain: str = "") -> str:
        try:
            return redact.safe(text, person, [domain] if domain else [], extra)
        except redact.LeakError:
            return "[withheld: blanking missed a detail]"

    old = views.grouped(views.rows(profile))
    before = {row.case.id: row for key in ("you", "problem") for row in old[key]}
    profile.save_settings(forms="show")  # the setting the maintainer asked for
    reread.reread(profile, live=True)  # on the copy: records what today's rules read
    brokers = custom.with_custom(profile, load_registry())
    email_first = {case.id for case in reach.due(profile)}
    answers = {item.case.id for item in followups.due(profile)}
    look_up = {case.id for case in addresses.bounced_due(profile)}
    on = autopilot.is_on(profile.settings())
    after = {int(t.key.rsplit("-", 1)[1]): t for t in tasks.for_profile(profile) if "-" in t.key}
    cases = {case.id: case for case in all_cases(profile.conn)}
    lines = [
        "| Company | Before | After | Where it ends up |",
        "|---|---|---|---|",
    ]
    must = optional = 0
    for case_id, row in sorted(before.items(), key=lambda item: item[1].case.broker_name.lower()):
        case = cases[case_id]
        domain = case.broker_domain or ""
        task = after.get(case_id)
        if case_id in email_first and case.status is Status.AWAITING_FORM:
            now, where = (
                "Stealth looks for a privacy address on their own website first; the form only "
                "if that fails.",
                "Handled" if autopilot.is_on(profile.settings()) else "Needs Autopilot",
            )
            if task and task.group != tasks.OPTIONAL:
                where += f", else {tasks.GROUPS[task.group][0]}"
        elif case_id in answers and on:
            now, where = "Autopilot answers them at the next daily check.", "Handled"
        elif case_id in look_up and on:
            now, where = (
                "Stealth looks for a new address on their own privacy or contact page at the "
                "next daily check, and writes only if it finds one there.",
                "Handled, else Optional",
            )
        elif task is None:
            now, where = HANDLED.get(case.status, f"Now: {case.status.value}."), "Handled"
        else:
            now, where = f"{task.text} ({task.time})", tasks.GROUPS[task.group][0]
        if where == "Handled, else Optional":
            optional += 1
        elif where.startswith("Handled") or where.startswith("Needs Autopilot"):
            pass
        elif task and task.group == tasks.OPTIONAL:
            optional += 1
        else:
            must += 1
        lines.append(
            f"| {clean(case.broker_name, domain)} | {clean(row.explanation, domain)} "
            f"| {clean(now, domain)} | {where} |"
        )
    del brokers
    return lines, len(before), must, optional


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    before, must, optional = run(args.out)
    print(f"before: {before}; after: {must} need you, {optional} optional")
    return 0


if __name__ == "__main__":
    sys.exit(main())
