# Handoff

**Goal now:** release 0.4.0 (the redesign), then three features, each on its own branch with a
**draft** pull request that the maintainer reviews: multiple emails and "Your details", fewer
and clearer "Needs you" items, and a polish pass.

## Done
- The redesign is on `main` (PR #34, squash-merged). Notes on it are in CLAUDE.md and the
  pull request.
- CI: the macOS test and build jobs are optional (PR #35). Windows and Ubuntu are required. A
  release is drafted without a Mac build if none finished. `tests/test_workflows.py` pins this.
- This repo's git email is the maintainer's GitHub no-reply address (local git config).
- With Autopilot on, no page says "nothing is sent without your OK" (test in
  `tests/test_autopilot.py`).

## In progress: 0.4.0
Branch `release-0.4.0`: version 0.4.0 (`pyproject.toml`, `src/stealth/__init__.py`,
`site/index.html`), `packaging/release-notes.md`, fresh `docs/screenshots`, `site/og.jpg` and
`site/dashboard.png`, the website's colours.

Steps, in order:
1. Merge PR #35 when Windows and Ubuntu are green, then the 0.4.0 pull request the same way.
2. `git tag v0.4.0` on the merge commit and push the tag. CI drafts the release.
3. Check the draft: the Windows job's install, upgrade and locked-file steps passed; the
   installer's SHA-256 matches `SHA256SUMS`; `SHA256SUMS.sig` verifies with the update key
   (`stealth.updates` / `tools/sign_checksums.py`); `gh attestation verify`.
4. If all pass, publish the release (the maintainer has said yes for 0.4.0). Check the release
   page, the public download and the website.
5. Confirm an installed 0.3.5 sees 0.4.0, without installing: the maintainer clicks
   "Install now" themselves.

## Next, in this order (maintainer's briefs, 22 December 2026)
Stop only if something would send real letters, publish, cost money or can't be undone. Use
made-up data and local test servers; never the real profile, except the read-only look below.
Codex reviews each. Don't merge or release any of them.

1. **Multiple emails and connecting a mailbox** (branch from `main` after 0.4.0).
   - A "Your details" page reachable from Settings: add, edit and remove emails, names,
     addresses and phones, reusing `stealth_cli.main.changed_person`. No limit of three. Setup
     gets one row per email with "Add another email".
   - Verify each extra email with a short code sent from the connected mailbox; unverified
     addresses can be kept, marked "Not verified".
   - On adding an email: list companies already written to without it and offer one short
     follow-up each, under the Autopilot, approval, daily-limit and minimum-details rules, never
     twice. On removing one: say past letters can't be unsent. Breach checks and previews use
     the new list.
   - The mailbox step: rename it so it doesn't read as an account login; say Stealth has no
     account; ask only "What's your email address?", work out the provider and show the right
     option (Google, or an app password with that provider's steps). Treat me.com, mac.com and
     icloud.com as iCloud, tested with made-up addresses. Changing or reconnecting the mailbox
     in Settings must keep history and replies to earlier letters. The sending mailbox and the
     extra addresses are separate things.
   - Microsoft sign-in is **not** being built. Put the research in `docs/` (free, but needs a
     Microsoft directory, which for most people means an Azure free account that asks for a
     card; an individual can't be a verified publisher; least permissions are Graph `Mail.Send`
     and `Mail.Read`). Also say where Google's 100-user limit stands and the options; change
     nothing there.
2. **Needs you** (may build on 1). First a read-only table of the maintainer's real Needs you
   items from the clean worktree in CLAUDE.md: company, why, could it be automated. Nothing
   sent or changed, nothing of theirs in commits or logs. Then: don't ask for forms on US-only
   people-search sites unless a scan shows a listing ("Unlikely to have you"); email first for
   form-only companies under the four checks; filling official forms in a separate browser
   window with minimum details (submit and keep a picture if there's no robot check, pause for
   the person if there is, never get round one); confirmation links through email services only
   with a proven sender, HTTPS on every hop, the company's own final domain, no private
   addresses, one visit, nothing filled in, and only a clearly labelled confirm button; teach
   the clear reply types. One Autopilot switch for forms, and a per-company off. Never
   automatic: ID, photos, signatures, paying, creating accounts, agreeing to marketing, ICO
   complaints. Redesign Needs you: one plain sentence, time needed and one button per item;
   groups "Quick clicks", "Needs a decision", "Optional"; a one-by-one mode; detail behind
   "Why am I seeing this?". Simplify wording, starting with "Run cycle now". Test with fake
   local sites (robot checks, bad redirects, changed forms). Show the real items before and
   after as a dry run.
3. **Polish** (after 2). Theme switch as one smooth change (for example
   `document.startViewTransition`), the card rise and count-up only when they mean something,
   and no meta refresh on the dashboard, job and Google sign-in pages. Then up to five rounds of
   testing the real window with different kinds of tester, one list with severity and proof,
   fixes worst first. Keep the design. Save the process as a project skill "polish" and add a
   short interface checklist to CLAUDE.md.

## Known limits
- GitHub often has no Mac runner free; the macOS jobs then show as cancelled. That is expected
  and blocks nothing.
- Time a Mac job spends in GitHub's queue isn't covered by the job time limits, so a release
  waits until GitHub gives up on the queue (about 15 minutes when seen).
