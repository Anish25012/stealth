"""Local mail servers for one day of an installed Stealth, and a record of what it sends.

    python packaging/upgrade_check/serve.py <out folder> <name of this run>

Run with the RELEASED version's source, before the installed app is started: it points each
made-up person's mailbox at the servers it has just started (their port numbers change every
run), which means opening the profiles, and that must not be what updates them.

The servers themselves are this build's (`src/stealth/devmail/servers.py`, loaded by its path),
because they answer both the released version's way of reading a mailbox and the new one's.

Puts back what each mailbox held at the end of the history, in the same order, and the first
day's new replies after that: a new reply must not get the number of an email Stealth has read,
or Stealth takes it for that one and leaves it. Writes `<run>/ready`, then records every
email the servers are handed until `<run>/stop` appears. When `<run>/mark` appears it notes
how many have come so far (`first.json`), so a second start of the app the same day can be
shown to send nothing more. Nothing is passed on: these servers keep what they are given.
"""

from __future__ import annotations

import importlib.util
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from email import message_from_bytes, policy
from pathlib import Path
from typing import Any

import common


def _this_builds_servers() -> Any:
    path = Path(__file__).resolve().parents[2] / "src" / "stealth" / "devmail" / "servers.py"
    spec = importlib.util.spec_from_file_location("upgrade_check_servers", path)
    assert spec is not None and spec.loader is not None, path
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their own module up
    spec.loader.exec_module(module)
    return module


_servers = _this_builds_servers()
LocalImap, LocalSmtp, reply_to = _servers.LocalImap, _servers.LocalSmtp, _servers.reply_to

# The link goes through an email service's tracking address (HubSpot's): the kind this version
# leaves for the person. If Stealth opened it, this check would see the case settled.
RELAY_LINK = "https://d2x4q04.na1.hubspotlinks.com/Ctc/GH+113/d2x4Q04/confirm-your-request-7Qm2"
DAY_ONE = {
    "d1_nothing": "We have removed you from our mailing list. We do not have anything else "
    "about you.",
    "d1_marketing": "We have removed you from our mailing list.",
    "d1_relay": "Please confirm your request by clicking this link:\n\n" + RELAY_LINK + "\n\n"
    "We cannot process your request until you have confirmed it.",
    "d1_id": "Before we can process your request, please send us a copy of your passport or "
    "driving licence so that we can verify your identity.",
    "d1_deleted": "We confirm that we have erased all of your personal data from our systems.",
    "d1_ack": "Thank you for your email. We have received your request and will respond "
    "within one month.",
}


def main(out: Path, run: str) -> None:
    seed = common.read_json(out / "seed.json")
    folder = out / run
    folder.mkdir(parents=True, exist_ok=True)
    store = common.store()
    now = datetime.now(UTC)
    servers = []
    for person in seed["people"]:
        smtp, imap = LocalSmtp(), LocalImap(common.PASSWORD)
        smtp.__enter__()
        imap.__enter__()
        with store.open(person["id"]) as profile:
            account = profile.mail_account()
            assert account is not None
            profile.save_mail_account(replace(account, smtp_port=smtp.port, imap_port=imap.port))
        for earlier in person["inbox"]:
            imap.add(Path(earlier).read_bytes())
        for role, text in DAY_ONE.items():
            contact = person["contacts"][role]
            original = next(
                Path(letter["file"]).read_bytes()
                for letter in reversed(person["letters"])
                if contact in letter["to"]
            )
            imap.add(reply_to(original, contact, text, day=now))
        servers.append((person, smtp, imap))
    (folder / "ready").write_text("ready", encoding="utf-8")
    print(f"{run}: local mail servers ready for {len(servers)} people", flush=True)
    while not (folder / "stop").exists():
        if (folder / "mark").exists() and not (folder / "first.json").exists():
            # The app is about to be started a second time the same day: note the count.
            common.write_json(
                folder / "first.json", {p["id"]: len(s.delivered) for p, s, _ in servers}
            )
        # For whoever is waiting for the day's check to finish: how many have come so far.
        (folder / "count.txt").write_text(
            str(sum(len(s.delivered) for _, s, _ in servers)), encoding="utf-8"
        )
        time.sleep(1)
    sent = []
    for person, smtp, imap in servers:
        for i, d in enumerate(list(smtp.delivered)):
            path = folder / person["id"] / f"{i:04d}.eml"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(d.data)
            message = message_from_bytes(d.data, policy=policy.default)
            body = message.get_body(preferencelist=("plain",))
            sent.append(
                {
                    "person": person["name"],
                    "envelope_to": list(d.recipients),
                    "to": str(message["To"]),
                    "subject": str(message["Subject"]),
                    "body": body.get_content() if body else "",
                    "file": str(path),
                }
            )
        smtp.__exit__(None, None, None)
        imap.__exit__(None, None, None)
    common.write_json(folder / "sent.json", sent)
    print(f"{run}: {len(sent)} emails were handed to the local servers", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
