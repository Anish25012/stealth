# Handoff

**Goal now:** release 0.4.0 (the redesign), then three features, each on its own branch with a
**draft** pull request that the maintainer reviews: multiple emails and "Your details", fewer
and clearer "Needs you" items, and a polish pass.

## Start here: the work moved to another computer on 23 December 2026

Everything is on GitHub. Nothing is merged, released or sent, and nothing may be without the
maintainer saying so. This file (on the `polish` branch) is the handoff of record.

**Open draft pull requests**

| PR | Branch (tip) | Base | What |
|----|--------------|------|------|
| #37 | `multiple-emails` (66ad523) | `main` | Several email addresses, Your details, the sending mailbox |
| #38 | `needs-you` (7dba62f) | `multiple-emails` | Needs you as a to-do list, and less on it |
| #40 | `polish` (this branch) | `needs-you` | Polish pass (rounds 1 to 4; round 5 not run) |
| #39 | `loop/no-duplicate-complaint` (bedbc8a) | `main` | Never send a complaint, answer or chase twice; daily limit covers answers |
| #41 | `loop/reply-reading` (485cbcd) | `needs-you` | Read replies more carefully before acting on them |
| #42 | `loop/status-consistency` (1e60aeb) | `needs-you` | Small fixes that send nothing: reports, website reader, logs, profile delete |
| #43 | `loop/recovery-rotate` (2ffbc9e) | `main` | A change of recovery code that stops half-way loses nothing |

One more branch has no pull request of its own: `loop/reread-filed` (661b92b), four commits on
top of `loop/reply-reading`. It belongs in #41 once it is finished (see below).

#39 to #43 carry the label **Codex review pending**: Codex was out of usage until 27 December
2026, so a fresh Claude reviewer that took no part in the change reviewed them instead. Codex
reviews every labelled pull request when it is back; the label comes off only then.

Other branches that exist only on the old computer (`emails-*`, `needs-*`,
`redesign-direction-b`) were workers' branches and are wholly contained in pushed branches:
there is nothing to carry over. The improvement loop's rules and its long log are the
maintainer's own notes and are deliberately not in git; a new session is given them directly.

**On the new computer:** clone, make the virtual environment and install as CLAUDE.md says, then
one git worktree per branch you work on. The four checks (whole test suite, `ruff check .`,
`ruff format --check .`, `mypy`) must pass on a branch before it is pushed. pytest's summary line
is often hidden: go by the exit code.

## Where things stand: desktop session, 23 December 2026 (newest; read this first)

**The plan changed.** The maintainer can't review seven pull requests one by one. So: finish
the review fixes below, start no new improvements (new problems go in the queue), then combine
#37 to #43 into ONE release candidate branch with one draft pull request, let GitHub build the
Windows installer from it, test upgrading a copy of a 0.4.0 demo profile, and stop with: the
installer link, a plain-English list of changes, screenshots, and only the decisions that
really need the maintainer. Never merge or release. If #43 is ready well before the rest, say
so: it may be released alone as 0.4.1.

Worktrees on this computer are under `C:\Users\anish\Desktop\Stealth-wt\<name>`; one
virtual environment, in the main clone (`C:\Users\anish\Desktop\Stealth\.venv`), run with
`PYTHONPATH` set to the worktree's `src`. On this computer `tests/test_verify_relay.py::
test_loopback_tls` (3 cases) fails on every `needs-you`-based branch and passes on GitHub: it
is this computer (Norton is installed), not the code. Don't count it; don't touch Norton.

**Nothing below is pushed yet.** Local commits and uncommitted work, per worktree:

| Worktree (branch) | State | Left to do |
|---|---|---|
| `recovery-rotate` (#43) | 083c703 + uncommitted fixes in `profiles/store.py`, `tests/test_backup.py` | Fifth review running. Then whole suite, commit, push, rewrite the PR text |
| `no-duplicate-complaint` (#39) | e71765d + uncommitted simplification (`followups.py`, `tests/test_reply_types.py`) | Whole suite running. Commit, third review, push, update the PR text |
| `status-consistency` (#42) | 5adadb9 committed, all four checks pass | Third review (of the last edits only) running. Then push, update the PR text |
| `reread-filed` (for #41) | 661b92b + uncommitted worker fixes (classifier, reread, addresses, tests) | Worker on its second round. Then my checks, whole suite, a third review, commit, fast-forward `loop/reply-reading`, push, update #41, delete this branch |
| `needs-you` (#38) | 974a2c2 committed: the screenshot tool's demo form uses an unseen window | Push. Fixes the red Linux check on #38, #41, #42 (to be proved by GitHub) |
| `polish` (#40) | ca43cb5 committed: fast clicks on the theme | Whole suite, push. Fixes the red check on #40 (to be proved by GitHub) |

**What the reviews of this session's fixes found, in short**

- **#43.** Review 2 (of 54d4116..2ffbc9e) found the lock and waiting-file gaps, fixed in
  083c703. Review 3 found 083c703 itself could send a database back two keys (a spare key
  left by one change was believed by the next): fixed by noting the way back BEFORE the new
  recovery file is written. Review 4 found that fix locked out a profile that 0.4.0 had left
  half-way: fixed, and such a profile is now put back so the old code works again (checked
  against real 0.4.0 code). One state can't be mended alone and is said so in the PR text:
  0.4.0 stopped after saving its new key but before swapping the recovery file. It opens; the
  code on paper still restores; changing the code again makes it whole.
- **#39.** "A refused send doesn't use up the day's room" failed review twice (three bad
  addresses could stop every answer; refusals still send the person's own copy). Dropped.
  What is left is one change: what is due is sorted by the last day it can still go and cut
  at the day's room. Finding A4 (an address refused every day takes a place every day) is NOT
  fixed: it needs failures to be remembered. Queued.
- **#42.** The storage side passed two reviews (42 stops of a delete, each retried). The pages
  took three goes: People is now reachable whenever the profile on show can't be opened and
  read, and nothing on it promises that the recovery code will work or points at a command the
  installed app doesn't have.
- **#41.** Second review of the reread work: one regression ("In this case we need..." was
  filed) and older faults (reread hid an unread ask behind a later acknowledgement; a refusal
  re-read as an acknowledgement still got a complaint; a controller letter could go to a
  shared help-desk host or to a company the reply said not to contact; common closures still
  filed). With the worker.

**Building the release candidate (not started)**

- Order to merge into a new branch cut from `polish` (which already holds #37, #38, #40):
  `loop/reply-reading`, `loop/status-consistency`, `loop/no-duplicate-complaint`,
  `loop/recovery-rotate`. Trial merges showed conflicts only in `src/stealth/followups.py`
  (#39) and `src/stealth/profiles/store.py` (#43 against #42); expect `profiles/keys.py` and
  `backup.py` to need a look too. #39 and #43 were cut from 0.3.4.
- Then: all four checks, a fresh review of the combined result (the overlaps above all), push,
  one draft pull request. The `package` job in `.github/workflows/ci.yml` builds the installer
  for any pushed branch whose tests pass and uploads it as the artifact `stealth-Windows`.
- Upgrade test: a 0.4.0 demo profile made with real 0.4.0 code is kept outside the repository
  (in this session's scratch folder; remake it with 0.4.0's demo if it has gone). Open a COPY
  with the release candidate's code: it must migrate, open again, and show its cases.

**For the maintainer, so far** (each with a recommendation; none acted on)

1. A second formal complaint can go in one round (`cycle._complaint_due` doesn't look at
   `complaint_on`). A one-line fix worked in a reviewer's scratch copy. It is a sending rule,
   so it waits. Recommend: yes.
2. A recovery-code box in the app for a profile whose key is lost. Today only the command line
   can do it, and the installed app has no command line. Recommend: yes, as its own change.
3. Filing replies: a list of bad phrases can't be complete. Recommend, as its own change: file
   a reply only when every sentence is known to be harmless, and show the rest.
4. #39's A4 and "an email that may have gone is sent again at the next check": both need
   Stealth to remember a try. Recommend: yes, as its own change, after the release.

## In progress: the improvement loop (branches `loop/*`)

Rounds 1 to 19 are done; what each found and proved is in the pull request descriptions. On
23 December three independent reviewers read everything Codex had not seen. Their findings are
below, with what has been done about each. A reviewer's word was never taken alone: every
finding marked fixed or confirmed was reproduced first, with a failing test.

### Next steps, in this order

1. **#43 `loop/recovery-rotate`.** The two newest commits (9fcdfc3, 2ffbc9e) answer the
   reviewer's three serious findings (C1 to C3 below). On 2ffbc9e the whole suite, ruff, format
   and mypy pass, and each new safeguard fails a test when removed. **Not yet reviewed:** the
   second review was stopped for the move. Do: a fresh review of `git diff 54d4116..2ffbc9e`;
   fix what is real; then rewrite the pull request description, which still describes 54d4116.
2. **`loop/reread-filed`** (worktree on top of `loop/reply-reading`). Commits: 16806d5
   (`stealth reread` brings back a filed acknowledgement that hid something), db3d80c (a support
   address is never written to as the controller), ad06415 (reading again goes by what has
   happened since, not by row numbers), 661b92b (contractions, "only possible" wordings,
   everyday footers). **661b92b is unfinished:** the classifier, reply-type and lifecycle tests,
   ruff, format and mypy pass, but the whole suite has not been run on it and nothing after
   485cbcd has been reviewed. Do: run the whole suite; fresh review of
   `git diff 485cbcd..661b92b`; fix; then fast-forward `loop/reply-reading` to it, push, add
   sections to #41's description (reading again; the review's fixes), and delete
   `loop/reread-filed`.
3. **#42 `loop/status-consistency`**: findings A1, A2, A5 to A9 below. None is fixed yet.
4. **#39 `loop/no-duplicate-complaint`**: findings A3, A4 and the test gap in A9. Not fixed yet.
5. **The queue** (one improvement at a time, each with a failing test first):
   - A company's page shows a "Next check" date in the past for late cases (the strip under
     "Where this stands" in `case.html`). The newest templates are on `polish`, so base an
     interface fix there, not on `needs-you`.
   - Confirmation links (`inbox/verify.py`): read each rule against the list in CLAUDE.md and
     look for one with no test.
   - "We will respond to you by 5 January 2027" reads as unknown; making it an acknowledgement
     would raise a reading, so check what a late date means for the deadline first.
   - The daily check when the mailbox sign-in dies half-way: is anything left half-done?
   - Spare: live rebuild; what `paths.remove_folder` is pointed at.
6. **When Codex is back:** review every pull request labelled "Codex review pending", and the
   second safety review of `inbox/verify.py` and `stealth/forms/*` that #38 still wants.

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
