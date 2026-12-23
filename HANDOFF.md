# Handoff

**Goal now:** one release candidate that combines every open draft pull request, for the
maintainer to try and decide on. **Nothing may be merged, tagged, released or sent** without
the maintainer saying so. This file, on the `release-candidate` branch, is the handoff of record.

## Where things stand: 23 December 2026 (newest; read this first)

**0.4.1 is released.** The maintainer gave permission for exactly that: #43 was merged
(`main` is c0e21d1, tag `v0.4.1`), the installer, checksums and signature were checked, an
upgrade of a 0.4.0 demo profile and three half-finished 0.4.0 profiles were tested with made-up
data, and 0.4.0 sees 0.4.1 as an update. That permission is used up: everything else stays a
draft.

**The release candidate** is the branch `release-candidate`, draft pull request #44. It is
`polish` (which holds #37, #38 and #40) with these merged in, in this order:
`loop/status-consistency` (#42), `loop/recover-guard` (no pull request of its own),
`loop/no-duplicate-complaint` (#39), `loop/reply-reading` (#41), `loop/installer-test` (tests only,
no pull request of its own). Version 0.5.0 and its release notes are a suggestion for the
maintainer to change.

| PR | Branch (tip) | Base | State |
|----|--------------|------|-------|
| #37 | `multiple-emails` (74a5bcd) | `main` | Draft. Whole suite and GitHub's required jobs pass. |
| #38 | `needs-you` (8eeac6a) | `multiple-emails` | Draft. Same. Its second safety review of `inbox/verify.py` and `forms/` is still owed. |
| #40 | `polish` (d2ac2b9) | `needs-you` | Draft. Same. |
| #42 | `loop/status-consistency` (f724ffe) | `needs-you` | Draft. Findings A1, A2, A5 to A9 fixed and reviewed. |
| #39 | `loop/no-duplicate-complaint` (aca17c9) | `main` | Draft, NEEDS the maintainer. A3 and the test gap fixed; A4 queued. |
| #41 | `loop/reply-reading` (72cea93) | `needs-you` | Draft, NEEDS the maintainer. Twelve review rounds in all; see its description. |
| none | `loop/recover-guard` (e7b797b) | `main` | Pushed, no pull request of its own; reviewed (ready). In the release candidate. |
| none | `loop/installer-test` (306d4b0) | `main` | Pushed, no pull request of its own; tests only, reviewed (ready). In the release candidate. |
| #43 | (merged) | `main` | Released as 0.4.1. |

All of them carry 0.4.1. #39 to #42 and the release candidate are labelled **Codex review
pending**: Codex was out of usage until 27 December 2026, so a fresh Claude reviewer that took
no part in each change reviewed it instead.

**Overlaps settled in the release candidate**
- `src/stealth/followups.py`: both `file_repeat` (#38) and `_details_give_phone` (#39) are kept.
- `src/stealth_app/templates/error.html`: with `people` set the page offers "Open People" and
  "Try the dashboard again" (#42); otherwise polish's "Go back and try again" button (#40).
- `src/stealth/profiles/store.py`: #42's delete, 0.4.1's rotation and the recover fix merged
  without conflict; delete removes the pending and previous keys.

**Checks on the release candidate**
- On this computer at 94d7817 (the code is unchanged since; later commits only touch this file):
  whole suite 2,389 passed, 1 skipped (a Linux and Mac permissions test), 3 failed (the
  antivirus-only `test_loopback_tls` cases, see below); `ruff check`, `ruff format --check` and
  `mypy` pass.
- A copy of a 0.4.0 demo profile (made-up data) opened with this code: schema 9 to 11, every
  case, letter and reply still there, the database opens, the recovery code can be changed and
  used, a person can be deleted. 31 checks, all good.
- Screenshots of every page, light and dark, from the demo: 70, no console errors.
- Reviews: each part by a fresh Claude reviewer that took no part in it. The combined result
  had five more rounds; the last verdict was "ready once the suite is green".
- GitHub's own run (tests on Linux and Windows, and the Windows installer build) is on the pull
  request. **The installer has not been run on this computer** (the antivirus); try it on the
  laptop.

**Working on this computer.** Worktrees are under `C:\Users\anish\Desktop\Stealth-wt\<name>`;
one virtual environment in the main clone (`C:\Users\anish\Desktop\Stealth\.venv`), run with
`PYTHONPATH` set to the worktree's `src`.

**The antivirus on this computer** (BT Cyber Threat Protect, Norton underneath). Never turn it
off, change it or add exceptions.
- `tests/test_verify_relay.py::test_loopback_tls` (3 cases) fails here on every branch that
  holds #38 and passes on GitHub: the antivirus swaps the test server's certificate for its own
  ("Norton Web/Mail Shield Self-signed Root"), and Stealth is right to refuse it. Don't count it.
- `tests/test_app_update.py::test_a_locked_installer_still_runs` used to copy Windows'
  `whoami.exe` under an installer's name; the antivirus reported `IDP.SideLoad.whoami1` and held
  the copy, so the tests' temporary folder couldn't be deleted. Fixed on `loop/installer-test`
  (in the release candidate). **On a branch without that fix, leave the test out locally**
  (`--deselect tests/test_app_update.py::test_a_locked_installer_still_runs`); GitHub runs it.
  What the fix no longer proves: that a file in the private `updates` folder can really be
  started. A real update ("Install now") covers that.
- Leftover folders `%TEMP%\stealth-tests-*` each hold one blocked copy. They are the
  maintainer's to delete or leave.
- **What it does to a connection, and what that means for people who use Stealth.** It sits in
  the middle of every TLS connection, even one to 127.0.0.1: it connects to the server itself
  and hands the program a certificate of its own. For a server it can vouch for, that
  certificate chains to "Norton Web/Mail Shield Root", which it has put in Windows' trusted
  roots; Stealth checks certificates with Windows (`core/tls.py`, `truststore`), so such a
  connection is accepted, as in a browser. For a server it can't vouch for (the tests' own
  certificate), it hands over one from "Norton Web/Mail Shield Self-signed Root", which nothing
  trusts, and Stealth refuses it. Tried with local servers and made-up details: every path
  refuses and sends nothing (mailbox, sending, update check, update download, breach check,
  website reader, safety lists). Mail says "Norton is blocking Stealth's connection to ..."
  with where to look; the others say "Couldn't reach ... Check your internet connection".
  **Not tried: a real mailbox or GitHub through this antivirus** (the maintainer asked for local
  servers only), so "real connections work" rests on the design and on Windows trusting that
  root, not on a live test. Never loosen or switch off certificate checks to get round this.
 The whole suite takes
7 to 11 minutes: run one at a time. pytest's summary line is often hidden: go by the exit code.

### Next steps, in this order

1. The maintainer tries the installer from the release candidate's GitHub run and decides (see
   "For the maintainer" below). **Do nothing to `main` and tag nothing until then.**
2. From 27 December 2026 Codex is back: have it review the release candidate (and each pull
   request labelled "Codex review pending"), and do the second safety review of
   `src/stealth/inbox/verify.py` and `src/stealth/forms/` that #38 asks for. Fix what is real,
   with a failing test first, on the branch the fault belongs to; merge that branch into
   `release-candidate` again.
3. Start no new improvements until the maintainer has decided. New problems go in the queue
   (the maintainer's own notes, not in git).
4. If the maintainer says to release: merge order is #37, #38, #40, then #42, #39, #41 (or the
   release candidate as one), then tag from `main`; the release job makes a DRAFT release.

### Queue (not started; none may be started without the maintainer)

1. A second formal complaint can go in one round (`cycle._complaint_due` doesn't look at
   `complaint_on`). A sending rule, so it waits for the maintainer.
2. A recovery-code box in the app for a profile whose key is lost (only the command line can
   do it, and the installed app has no command line).
3. Remember a send that failed or may have gone (#39's A4: an address refused every day takes
   a place every day; an email that may have gone is sent again at the next check).
4. File a reply only when every sentence is known to be harmless (a list of bad wordings can't
   be complete).
5. Reading again never re-finds an ask after an earlier reread or an extension moved the case.
6. The general error page says "Nothing was sent", which can be untrue after a form was sent.
7. A read-only `recovery.lock` makes `stealth recover` fail with a raw error.
8. `store.open` with `stealth.db` away, an old half-finished change of code and its spare key:
   an empty database is made and the spare key tidied away (see "For the maintainer" 3).
9. Requests from another address (`cycle._extra_mail`) go before the automatic answers, so one
   can take an answer's last place on its last day.
10. A phone number added later still goes in the relationship, ID and "details" answers
    (`senders.message_for`); only the "number with its country code" answer is limited.
11. A case that `reread` settles gets no `auto_settled` event.
12. `delete` neither takes nor checks `recovery.lock`: safe on Windows (the open lock file
    blocks the rename), not shown safe on Linux or macOS.
13. A repeated question is still filed when only the subject, an attachment or text below the
    quoted letter is new.
14. "We have removed your details from our mailing list" is recorded as deleted (`ERASED`
    matches "removed your details"; older than #41).
15. "We have removed you from our mailing list. We do not have anything else about you." is
    still chased by Autopilot (0.4.1 recorded it as deleted). See "For the maintainer" 6.
16. No test now starts a file from inside the private `updates` folder (the old one did, with
    a copied Windows program that the antivirus blocked). A real update covers it.
17. When a certificate can't be trusted, only the mail paths name the antivirus. Update check,
    update download, breach check and the website reader say "check your internet connection"
    with Windows' raw wording after it; mail with STARTTLS gives the general message, because
    the look at who signed the certificate (`tls.presented_issuer`) can't speak STARTTLS.
18. The mail message says "Norton" and "Settings, Antivirus, Email Protection" to someone whose
    product is called BT Cyber Threat Protect.

### For the maintainer (each with a recommendation; none acted on)

1. **Try the release candidate, then say whether to release it as 0.5.0.** Recommend: not
   before Codex has reviewed it (from 27 December) and the links and forms code has had its
   second safety review. Web forms are off unless switched on, and sending a form unseen is
   locked off in code.
2. **Reply reading shows more harmless replies** (about 13 more of 60 everyday acknowledgements
   than #41 as first opened). Recommend: accept; a filed ask costs far more than a look.
3. **Opening a profile whose `stealth.db` file is away can lose a spare key** left by a
   half-finished change of recovery code from 0.4.0 or earlier. In 0.4.1 too. Rare. Recommend:
   fix before 0.5.0 (refuse to open a missing or empty database when a recovery file exists).
4. **A second formal complaint can go in one round.** Recommend: fix, as its own reviewed
   change (it is a sending rule).
5. **The version number and the release notes** are suggestions: 0.5.0, `packaging/release-notes.md`.
6. **Should Autopilot chase "you only stopped marketing" answers at all?** It now chases
   only when the reply says nothing else about the data, which five review rounds showed a
   list of words can't fully decide. Recommend: keep it as it is for 0.5.0 (every gap found
   was closed, and the known one left is rare), and turn the chase into a Needs you item when
   queue item 4 is done.
7. **The antivirus on the desktop** blocks nothing in Stealth itself that I could see, but
   the published 0.4.1 installer gives "access is denied" there and I could not find out
   why from here. Its history will say. The installed copy on the desktop looks half-updated.
8. Later, each as its own change: a recovery-code box in the app; remembering sends that
   failed; filing a reply only when every sentence is known to be harmless.

### Dropped; don't retry without the maintainer

- Ticking no answer when Stealth is unsure; whole-guard mutation runs.
- "A refused send doesn't use up the day's room" (#39): failed review twice.
- Narrow excuses for everyday footers in reply reading (a reason to get in touch first, "before
  we process ... we will check our records", offices shut for a holiday): failed review five
  times, the last with a hang. Those replies are shown.

## History: the improvement loop's reviews (23 December 2026)

Kept for the record. The section above is newer and wins wherever the two differ: every
finding below marked open has since been fixed in its pull request, except A4 (queue 3) and
the items listed under "Queue" and "For the maintainer" above.

### Review findings and where each stands

**Reviewer A, on #42 (profile delete) and #39 (daily limit). All still open.**
- A1 (#42). A delete leaves files in `.deleting-<id>` ("couldn't be deleted yet"); the person
  then restores that profile's backup under the same id without restarting. The id is listed
  again, so start-up skips the old folder for ever, and every later delete fails renaming onto
  it, saying "Nothing was deleted, because one of this profile's files is in use" (untrue).
  Wanted: in `delete`, when both folders exist remove the stale one first; ideally
  `backup.open_backup` too. Reproduced by the reviewer, not yet by me.
- A2 (#42). A delete that stopped after the rename and before the index was written leaves a
  listed profile whose folder is gone. The People page opens every listed profile without
  catching errors, so the page fails and there is no Delete button to finish the job. Wanted:
  finish such deletes at start-up, or have People cope with a profile that won't open.
- A3 (#39). "What doesn't fit goes tomorrow" is false at the deadline: an answer held back by
  the daily limit is overdue the next day, so it is never sent and the case goes to Needs you.
  `followups.due()` is in alphabetical order, so the cut ignores urgency. Wanted: sort by
  deadline before cutting, correct the comment.
- A4 (#39). A follow-up that fails every day uses a slot each time and can starve the others
  (`due(profile)[:room]`). Wanted: go through all of them and stop once `room` have been sent.
- A5 (#42). `_extra_mailbox_secrets` gives an empty list on any database error (wrong key,
  damaged or locked database): the extra mailboxes' passwords stay in the password store and
  nobody is told.
- A6 (#42). A malformed key in the password store raises `ValueError`, which
  `_extra_mailbox_secrets` doesn't catch: the delete then fails every time.
- A7 (#42). `_finish_deletes`: a missing index is treated as "no profiles" (a folder is removed
  on a guess); valid JSON of the wrong shape raises from `ProfileStore.__init__`.
- A8 (#42). "Nothing was deleted, because ... in use" is shown for every `OSError`.
- A9 (tests). Nothing stops a delete later in the password-store steps or at the index write;
  no test with `.deleting-<id>` beside `<id>`; `test_starting_stealth_leaves_every_listed_profile_alone`
  has no `.deleting-*` folder; #39's test doesn't prove the cut (wanted: two due, room for one).

**Reviewer B, on #41 and `loop/reread-filed`.**
- B1, the most serious: a help-desk address could be written to as the controller. **Fixed in
  db3d80c** (one other company in the whole reply, and its address given where the controller
  is named; "customer service" and the like don't name a controller). Narrower than both the
  rule before and the one it replaces.
- B2: reading again compared row numbers, which is wrong after a rebuild from Gmail. **Fixed in
  ad06415**, with B8 (it now also leaves alone a case the person has moved since) and B10 (the
  case is moved before the stored reading is updated).
- B3, open, needs the maintainer: `followups._phone` ignores how sure the reading is and acts
  on "Reply to read" but not on "Extended" or "Complaint sent". So a reply that used to read as
  a sure extension and also asks for the phone number's country code can now get the automatic
  phone answer. Low harm (they asked for the number), but it is an email that didn't go before,
  so "these changes never cause a new email" has this one exception.
- B4, open, needs the maintainer: the company page has no answer meaning "it's only an
  acknowledgement". A harmless acknowledgement that Stealth shows can't be put back to
  waiting, so no complaint goes by itself at the deadline. It was so before; #41 sends more
  replies that way.
- B5, B6, B7: contractions, more "only possible" wordings, replies that still hid something,
  everyday footers that were shown needlessly. **Addressed in 661b92b (unfinished, see step 2):**
  41 examples, each failing first. Not yet covered: "Ltd." ending a sentence early, so a real
  controller's address in the next sentence is missed (the safe direction: no letter).
- B9, open, minor: after a filed reply is brought back, a second `reread --live` applies a sure
  reading to it like any other reply waiting to be read.

**Reviewer C, on #43.**
- C1, critical, **and in the released 0.4.0 too**: SQLCipher answers "ok" to a change of key
  even when it re-encrypted nothing (reproduced: no room for its rollback journal).
  `stealth recovery rotate` then saved the new key and threw the old one away, leaving a
  database nothing opens. **Fixed in 9fcdfc3** (the new key must open the database before any
  key is thrown away, in the change and in the undo).
- C2: a password store that stopped answering after the recovery file was swapped made the
  command fail without showing the new code. **Fixed in 9fcdfc3.** Still possible and not
  fixable without showing the code earlier: the process being killed between the swap and the
  code being printed.
- C3, a regression #43 had introduced: the app opening the profile during a change "undid" a
  change that was still running. **Fixed in 9fcdfc3** (`recovery.lock`, an operating-system
  file lock held for the whole change; tested with a real second process, killed).
- C4, open, low: the half-way state an earlier version could leave (a "pending" key and no
  "previous" key) still opens, but when that version stopped before saving the key, the old
  code could have been kept working and isn't.
- C5: fixed in 9fcdfc3 (a leftover `key.wrapped.new` is removed; spare keys deleted in a safe
  order).

### Tried and dropped (don't retry without the maintainer)
- Not ticking an answer in advance when Stealth isn't sure of its reading: an existing test
  pins the opposite on purpose (`test_the_case_page_shows_stealths_reading_and_a_drafted_answer`).
- Whole-guard mutation runs over existing lines: too slow for what they prove. Mutation checks
  only on changed lines, in reply handling, deadlines, sending or privacy code.

### Waiting for the maintainer
- Whether to merge each of #37 to #43, and in which order (#39 and #43 are on `main`; the rest
  stack on `multiple-emails`). #39, #41 and #43 are marked NEEDS ANISH: they change sending,
  closing or key handling.
- Until #43 is merged, `stealth recovery rotate` in 0.4.0 can lose the key if the re-encryption
  fails quietly (C1). It is rare (a full disk, or something holding Stealth's files), but best
  not run on a nearly full disk, and a fresh backup first is wise.
- B3 and B4 above; and whether an unsure reading should come with an answer already ticked.
- Should a company ever get a second formal complaint in the same round, and should two
  programs sending at the same moment be guarded against (a bigger change)?
- From the polish rounds, reported and not changed: a web form done shows as "Letter sent";
  totals that differ between Dashboard, Reports and the monthly report; "Answered 0 of 1" for
  a company that never answered; no way to un-skip a company; a late web-form company is
  never listed under Needs you.
- Installer points from Codex's read-only review, setup pages that change state on a plain
  GET, and the "here are my details" answer using the profile as it is now: all described in
  the pull requests; none changed.
- #38: the five form-safety points, the second safety review before automatic forms are
  unlocked (`flow.AUTO_ALLOWED` stays `False`), and the README screenshots.
- #40: polish round 4 was cut short and round 5 was not run.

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
