# Handoff

**Goal:** in-app updates with consent. At launch, check GitHub Releases, ask "Install now?",
download, check a signed `SHA256SUMS`, then open the normal installer. Branch `in-app-updates`.

**Done:** `src/stealth_app/app_update.py` (download, checks, launch), launch check in
`scheduler.py`, `/updates/*` routes and sheet, signing in the release job, docs.

**Next steps, in order**
1. Run every check in `CLAUDE.md`.
2. Open the PR only once v0.3.4 is published (`gh release view v0.3.4 --json isDraft`).
3. The maintainer reviews and merges, then decides on 0.3.5. Don't merge, tag or publish without
   asking. The version number is still 0.3.4.

**Known limits:** the first real in-app update is 0.3.5 to 0.3.6, so the whole journey can only be
tried for real then. No known errors.
