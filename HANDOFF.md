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

**Next steps, in order**
1. Waiting for the maintainer's review of the pull request from `in-app-updates`. Fix anything
   CI or the review finds.
2. The maintainer decides on merging and on 0.3.5. Don't merge, tag or publish without asking. The
   version number is still 0.3.4.

**Known limits:** the first real in-app update is 0.3.5 to 0.3.6, so the whole journey can only be
tried for real then. No known errors.
