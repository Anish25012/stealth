# Handoff

**Goal:** release Stealth 0.3.5, the first version with in-app updates (ask, download from GitHub,
check a signed `SHA256SUMS`, open the normal installer) and a signing key each for updates and the
broker list.

**Done**
- In-app updates (#30) and separate signing keys (#31) are on `main`. Reviewed by Codex; its
  findings are fixed.
- The secrets `UPDATE_SIGNING_KEY` and `BROKER_LIST_SIGNING_KEY` exist in the GitHub environments
  `release-signing` and `broker-list`. The **Test signing** workflow passed on `main` with both.
- `brokers-2.json` and its signature are published on the `broker-list` release and verify with
  the app's broker-list key. `brokers.json` and `brokers.json.sig` there are unchanged, for copies
  up to 0.3.4.
- This change: version 0.3.5, its notes in `packaging/release-notes.md` (the release job now uses
  that file), and the same wording about automatic checks in the privacy page, README, Settings
  and guides.

**Next steps, in order.** Don't publish or delete anything without the maintainer's go-ahead.
1. After this is merged: `git tag v0.3.5` on `main` and push the tag. CI makes a **draft** release.
2. Check the draft has `SHA256SUMS.sig`, and that it verifies with `UPDATE_PUBLIC_KEY` in
   `src/stealth/registry/signing.py` and covers the Windows installer.
3. The maintainer installs the draft's Windows installer by hand, then publishes the release.
4. Once 0.3.5 is out and confirmed working, the maintainer decides on deleting the old
   `BROKER_LIST_KEY` repository secret. Leave `brokers.json` and its signature as they are.

**Known limits:** the first real in-app update is 0.3.5 to 0.3.6, so the whole journey can only be
tried for real then. macOS jobs in CI are often cancelled for lack of a runner: rerun the failed
jobs. No known errors.
