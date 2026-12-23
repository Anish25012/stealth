# Handoff

**Goal now:** release 0.4.0 (the redesign), then three features, each on its own branch with a
**draft** pull request that the maintainer reviews: multiple emails and "Your details", fewer
and clearer "Needs you" items, and a polish pass.

## Done
- 0.4.0 (the redesign) is published: PRs #34, #35 (macOS jobs optional in CI) and #36. The
  installer, checksums, update-key signature and build record were checked before publishing,
  and 0.3.5's own update check sees 0.4.0. The maintainer installs it themselves from the app.
- This repo's git email is the maintainer's GitHub no-reply address (local git config).

## In progress: multiple emails and the sending mailbox (branch `multiple-emails`)
Draft pull request #37, waiting for the maintainer. **Don't merge or release it.**

What's in it:
- `stealth/emails.py` with migration `0010_emails.sql`: checking an extra address with a
  6-digit code (30 minutes, 5 tries, at most one a minute and 5 a day), and one short follow-up
  (`extra_email.j2` in every country's letters) to companies already written to without a new
  address. Follow-ups go only for the exact (company, address) pairs the person ticked, within
  the daily limit (the rest at the next daily checks, `cycle.run_cycle`), with name, the new
  address and the reference only. A send that fails or stops partway is left as "may have gone"
  (`state = 'sending'`) and is never repeated unless the person presses "Send it again anyway".
- `stealth/profiles/details.py`: `changed_person`, moved from the command line, used by both.
- "Your details" (`stealth_app/details.py`, `/details`, linked from Settings): add, change and
  remove emails, names, addresses and phones. Setup has one box per email and "Add another email".
- The mailbox step (`stealth/mail/providers.py`, `_mailbox_form.html`): asks for the address
  first and shows only what fits (Google, an app password with that provider's steps, or "can't
  be connected" for Microsoft). me.com, mac.com and icloud.com are iCloud. `/settings/mailbox`
  reconnects or changes the mailbox without touching history.
- `docs/mail-sign-in-research.md`: Microsoft sign-in (not built) and Google's 100-user limit.

Decisions made on the way (the maintainer may want to change them):
- An address that isn't verified is still used in letters, so an old address that can't get
  mail any more can be kept. Verifying is a check for the person, not a gate.
- Turning down a follow-up doesn't keep the address out of later letters to that company:
  letters always list the person's current details. The page says so.
- Companies that have already answered (deleted or held nothing) aren't written to again; the
  new address goes in the next repeat request.
- Adding an address always asks before any follow-up goes, with Autopilot on or off.

Known limits:
- After a change to a different mailbox, replies to letters already sent still go to the old
  address; Stealth sees them only if they reach the new mailbox. The page says so. Reading the
  old mailbox as well would need a second stored account.
- After such a change, the "more details" reply letters still say the email comes from the same
  address as the original request (`response.j2`). Not changed here: it is letter wording.
- `stealth details --email ...` can still drop the sending mailbox's address from the list;
  the app refuses to.
- The daily limit is checked per send, not reserved across two copies of Stealth running at once.

## Built, waiting for the maintainer: Needs you (branch `needs-you`, on `multiple-emails`)
Goal: far fewer things under Needs you, and what's left obvious. Ends as a **draft** pull request
with a before-and-after dry run of the maintainer's own list. **Send nothing real; don't merge.**

The maintainer's real list was read once, read-only (`tools/needs_report.py`, run from the clean
worktree; every string goes through `stealth.core.redact.safe`). It had 32 items: 8 form-only
companies, 18 replies waiting to be confirmed, 6 bounced addresses. To read a real reply as it
is, use the coordinator's `--sensitive` route, never this session.

The maintainer's rules for this job (22 December 2026):
1. Reports on a real profile blank every field and fail closed (`tests/test_redact.py`).
2. "We only searched the address you wrote from" (`classifier.SENDER_ONLY`) is never settled as
   held nothing: send a separate request from each of the person's other addresses.
3. Replies settle a case by themselves only on clear, specific wording; the exact reply that
   triggered it is stored (`auto_settled` event); those companies stay in the 60/90-day re-check.
4. Web forms: Stealth fills the form and shows it before submitting, until the maintainer has
   approved a few and says it can go automatic.
5. Bounced addresses: a replacement only from the company's own current privacy or contact
   page, with the source link recorded. Never guess.

Built (all merged into `needs-you`; whole suite, ruff, format and mypy pass):
- New reply types and the `auto_settled` record (`inbox/classifier.py`, `processor.py`).
- Confirmation links through a known email service (`inbox/verify.py`, list `RELAYS`).
- Email first for form-only companies (`reach.py`), source links for found addresses
  (`addresses.py`), "Unlikely to have you" (`relevance.py`).
- Web forms (`stealth/forms/`, screens in `stealth_app/forms.py`): fill, show a picture, wait
  for "Send it". Setting `forms` (off / show), `forms_off` per company.
- Separate requests from the person's other addresses (`stealth/senders.py`, migration 0011,
  "Send from this address too" on Your details; app-password mailboxes only).
- The Needs you to-do list (`stealth_app/tasks.py`), "Check now" wording.
- `tools/needs_dry_run.py`: before and after for a real profile, on a throwaway copy, blanked.

An independent Codex safety review of links and forms found 26 points. Fixed: links (unknown
first hops, sender proof, exact button labels, specific "done" wording, robot checks,
timeouts); forms (page read from a separate script world, removal wording required, hidden
sign-up fields and unseen boxes refused, nothing off the company's site once a detail is typed,
form destination locked in the browser, pop-ups, dialogs, downloads, service workers and file
pickers refused, robot check after sending is not a receipt, attempt recorded before sending).
**Still open, so automatic form sending is locked off (`flow.AUTO_ALLOWED = False`):**
1. The form window relies on the browser's own DNS: no address pinning or private-address
   check as `verify.py` has (review finding 2).
2. Redirect hops after a GET navigation are noticed, not prevented (finding 4); form posts
   are covered by the browser-enforced `form-action` lock.
3. Field values are typed into the live page before the person says yes (finding 1): the same
   exposure as filling it in by hand, but worth a trusted preview later.
4. Select and radio values are judged by their labels (finding 16); shared-hosting suffixes
   are not excluded for forms as they are for links (finding 15).
5. The link and form fixes have not had a second independent review (Codex hit its limit).
Do not set `AUTO_ALLOWED` to True without that second review and the maintainer's say-so.

Next steps, in order:
1. Maintainer looks at the draft pull request, the screenshots and the dry-run table.
2. Second Codex safety review of `inbox/verify.py` and `stealth/forms/*` (read-only brief in
   this file's history: same rules as the first), then close the five points above.
3. Only then, and only if the maintainer says so, real use: nothing real has been sent.
4. Job 3 (Polish), below.
Worktrees `../stealth-needs-*` and `../stealth-emails-*` are merged and can be removed.

## In progress: Polish (branch `polish`, built on `needs-you`; draft PR #38 is its base)
Process: `.claude/skills/polish/SKILL.md` (type `/polish`). Helper: `tools/polish_lab.py`.
Limits: keep the design; most movement under 250 ms; respect reduced motion; don't touch
sending rules, letters, encryption, signing or the updater; demo only; draft PR; no merge.

Done:
- Theme switch is one view transition of the whole window (200 ms), other transitions paused
  (`.theme-changing`), fast clicks safe, saves sent in order (`static/app.js`).
- Blocks rise and numbers count from nought only on the first page of a session
  (`static/first.js` sets `html.arriving`); a changed number counts from its old value.
  Page to page is a 70/110 ms cross-fade.
- Dashboard, job and Google sign-in pages patch themselves in place (`meta name="stealth-live"`)
  instead of reloading; `<noscript>` keeps the old refresh.
- Tests: `tests/test_motion.py`. Checklist in CLAUDE.md. Before/after clips (GIFs and frames) in
  `C:\Users\anish\projects\stealth-redesign-shots\polish`.

Loop (up to 5 rounds; stop when a round finds nothing a normal user would notice). The one list,
with proof and status for every problem, is `C:\Users\anish\projects\stealth-redesign-shots\polish\rounds.md`.
- Round 1 (done, commit 997d04b): six testers found 47 problems; all fixed except those listed
  under "Left" in the list. Tests: `tests/test_polish.py`, `tests/test_motion.py`.
  One finding was deliberately not fixed: the form review page lists what was filled in without
  the values (they are only in the picture), because `tests/test_forms_app.py::test_review`
  guards that. A screen reader user can't check the values: the maintainer decides.
  Reported, not changed (sending rules): a complaint sent after the deadline still shows the
  old "Reply due" date; history says "clock stopped until ID is supplied" for a details request.
- Round 2 (done): six fresh testers and Codex's read-only code review. 29 fixes; see the list.
  **Reported, not fixed (sending rules):** `engine.send_complaint` sends the email before it
  checks the case's status, so the same request twice sends two complaints. The interface now
  drops a second press of any button (`static/app.js`, "One press is one action"), which closes
  the double-click route only. Also reported: December's monthly report status for a late
  company, "Next check" dates in the past, totals that differ between pages, a web form done
  shown as "Letter sent", no way to un-skip a company.
- Round 3 (done): six fresh testers, no blockers, 25 fixes (live updates rebuilt rows after a
  new one; one-by-one lost its place; sheets shut on a double-click; code names in history;
  skipping letters now asks first). Whole suite, ruff and mypy pass.
- Round 4 (cut short, 23 Dec): the session restarted with one of six testers reported (small
  screens: no blockers or majors). Codex reviewed round 3's code, read-only: its six real
  findings are fixed (a second download was blocked by the one-press guard; the breach check
  said "Saved" before it ran; focus after an error; one-by-one after the last thing; Recent
  activity rows in a live update; a refused company with no address), and two tests tightened.
  Not re-run: the other five round-4 testers. Round 5 was not run.
- The branch is pushed and has a draft PR (base `needs-you`).
- At the end: push `polish`, open a draft PR based on `needs-you` with what each round found and
  fixed, the clips, decisions made, and anything left. Ask "push to sync/wip?" once.

## Next, in this order (maintainer's briefs, 22 December 2026)
Stop only if something would send real letters, publish, cost money or can't be undone. Use
made-up data and local test servers; never the real profile, except the read-only look below.
Codex reviews each. Don't merge or release any of them.

1. **Multiple emails and connecting a mailbox**: built, see above.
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
