# Handoff

**Goal:** in-app updates with consent. At launch, check GitHub Releases, ask "Install now?",
download, check a signed `SHA256SUMS`, then open the normal installer. Branch `in-app-updates`.

**Done:** `src/stealth_app/app_update.py` (download, checks, launch), launch check in
`scheduler.py`, `/updates/*` routes and sheet, signing in the release job, docs.

v0.3.4 is published. The branch is rebased on `main`, with its checks passing locally.

**Security review (2026-12-21):** Codex declined to review the updater, so a separate Claude reviewer
did it. Nothing critical or high. Fixed: a release that fails a check no longer suggests a manual
download, any error deletes the download, downloads stop after an hour, and the release job installs
only the hash-pinned `tools/sign-requirements.txt` and checks every file before signing. Still open,
for the maintainer to decide: `broker-list.yml` still installs the unpinned app beside the same key.

**Codex review (2026-12-21):** Codex then reviewed it after all. Fixed: the installer's file is
locked from its last check until the installer closes (`app_update.locked`), and downloads use
`read1` so the one-hour limit holds against a trickle. Not changed, on purpose: `clean_up` ignoring
whether the folder was deleted (the next download overwrites and rechecks the file).

**Signing keys (branch `signing-keys`, stacked on `in-app-updates`):** updates and the broker
list now have a key each (`registry/signing.py`). The secrets `UPDATE_SIGNING_KEY` and
`BROKER_LIST_SIGNING_KEY` already exist, in the GitHub environments `release-signing` and
`broker-list`. `broker-list.yml` installs only `tools/sign-list-requirements.txt`. The app now reads
`brokers-2.json`, which isn't published yet.

**Next steps, in order.** Ask the maintainer before each one; don't merge, tag or publish without
their go-ahead. The version number is still 0.3.4.
1. The maintainer reviews and merges the `in-app-updates` pull request (#30), then the
   `signing-keys` one. Fix anything CI or review finds.
2. Run the **Test signing** workflow on `main`. Both jobs must pass.
3. Run **Publish broker list** on `main` and check `brokers-2.json` verifies with the app's key.
   This must happen before 0.3.5 is released, or 0.3.5 can't check for a newer list.
4. Delete the old `BROKER_LIST_KEY` repository secret. Leave `brokers.json` and `brokers.json.sig`
   on the `broker-list` release as they are.
5. The maintainer decides on 0.3.5. Check its draft has `SHA256SUMS.sig`.

**Known limits:** the first real in-app update is 0.3.5 to 0.3.6, so the whole journey can only be
tried for real then. No known errors.
