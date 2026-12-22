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
A **draft** pull request, waiting for the maintainer. **Don't merge or release it.**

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
