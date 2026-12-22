# Handoff

**Goal:** Stealth 0.3.5, the first version with in-app updates (ask, download from GitHub, check a
signed `SHA256SUMS`, open the normal installer) and a signing key each for updates and the broker
list. This is finished.

**Done**
- In-app updates (#30), separate signing keys (#31) and version 0.3.5 (#32) are on `main`.
- **0.3.5 is published** (22 December 2026). Its `SHA256SUMS.sig` verifies with
  `UPDATE_PUBLIC_KEY`, the Windows installer matches it and has a build attestation, and the
  maintainer installed it by hand first. A 0.3.4 copy's update check reports 0.3.5.
- `brokers-2.json` and its signature are on the `broker-list` release and verify with
  `BROKER_LIST_PUBLIC_KEY`. `brokers.json` and `brokers.json.sig` there are left as they were, for
  copies up to 0.3.4; nothing can sign them again.
- Secrets: `UPDATE_SIGNING_KEY` (environment `release-signing`) and `BROKER_LIST_SIGNING_KEY`
  (environment `broker-list`). The old `BROKER_LIST_KEY` repository secret is deleted.

**In progress:** nothing.

**Next steps**
1. The next release (0.3.6) is the first real in-app update. Before publishing it, install the
   draft over 0.3.5 by hand as usual; after publishing, check that a 0.3.5 copy offers
   "Install now?" and that the installer opens and updates it.
2. To release: follow "For maintainers: making a release" in `docs/installing.md` (version,
   `packaging/release-notes.md`, tag). Run **Publish broker list** by hand whenever
   `brokers.json` in the repo changes.
3. Phase 4 is plan-only: ask the maintainer before building.

**Known limits:** in-app updates are Windows only and have never run for real from an installed
copy. macOS jobs in CI are often cancelled for lack of a runner: rerun the failed jobs. No known
errors.
