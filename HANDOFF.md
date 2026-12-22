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

## In progress: Needs you (branch `needs-you`, built on `multiple-emails`)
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

Work split (each Codex worker in its own worktree, merged into `needs-you` after checks):
- `needs-replies` (`../stealth-needs-replies`): new reply types in `inbox/classifier.py`, the
  `auto_settled` event, a repeated question isn't handed to the person twice.
- `needs-links` (`../stealth-needs-links`): confirmation links that go through an email
  service (`inbox/verify.py`): every hop HTTPS and public, final page on the company's domain,
  one visit, only a clearly labelled confirm button pressed.
- `needs-reach` (`../stealth-needs-reach`): email first for form-only companies
  (`stealth/reach.py`), the source link for replacement addresses (`addresses.py`), and
  "Unlikely to have you" for US-only people-search sites (`stealth/relevance.py`).
- Still to do after those: separate requests from other addresses (rule 2), form filling in a
  separate browser window (rule 4), the Needs you redesign ("Quick clicks", "Needs a decision",
  "Optional", one-by-one mode, "Why am I seeing this?"), simpler wording ("Run cycle now"),
  the before-and-after dry run, a Codex safety review of links and forms.
Briefs and worker reports are in the session scratchpad, not the repo.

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
