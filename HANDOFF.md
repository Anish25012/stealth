# Handoff

**Goal now (24 December 2026, the maintainer's instruction):** release **0.5.1** without
waiting for Codex: web forms and confirmation links switched on after a second safety
review, no more "Stealth is busy" error page, and the quick queued items. Then the speed
work, in 0.5.1 if it doesn't hold it up, otherwise **0.5.2** straight after. The maintainer
has said yes to merging and publishing both **if every check passes**; a part that can't be
made safe stays off and the rest is released. This file is the handoff of record.

**Standing rule (the maintainer, 24 December 2026): never wait for Codex.** If it's
available, use it. If not, use fresh Claude reviewers that didn't work on the change and
carry on. Codex can look at it afterwards. This replaces every "wait until 27 December"
below.

## 0.5.2 is live: 26 December 2026 (newest; read this first)

**Published 26 December 2026, 10:28 UTC**: pull request #48 merged as 3baab75 (its tree is
the tested tip 346deaf's), tag `v0.5.2` on that commit, release marked latest. Windows
installer `Stealth-0.5.2-windows-setup.exe`, 61,019,612 bytes, SHA-256
`c0212651b89732119fde345bacfbdd45a1ac6fa20c534beadb8ecd6c00d41363`.

Checked before publishing: GitHub's runs on the pull request, on `main` and on the tag all
green on Windows, macOS and Ubuntu, each with the 0.5.1 to 0.5.2 update by the real
installers (the same emails from both versions: 4 for one made-up person, 31 for the other;
every first-day reply read by both; no form touched, no link opened, no link on a button;
database unchanged at schema 16). The draft release's files were checked with released
0.5.1's own code and built-in update key (signature accepted; a changed list, a list for
another version and a changed installer each refused); the build attestation verifies; the
installer is byte for byte the tag run's. After publishing, released 0.5.1 code in a
throwaway home was offered 0.5.2 and fetched and accepted the public installer; the website
shows 0.5.2. The six held-back switches are still `False`.

**Next.** Codex is to look at 0.5.1 and 0.5.2 when it is back (cooldown until 27 December
00:38 UTC). The maintainer's open questions are under "0.5.1 is live" below. The lists
under "Left for later" here are the candidates for 0.5.3. Worktrees and branches from this
work (`stealth-051*`, `stealth-052*`, `forms-051`) are still there; `forms-051` holds the
unmerged web-forms work.

**What it is.** The speed work, and nothing else: no change to what Stealth sends or how
it reads replies. Branch `release-0.5.2`, worktree `C:\Users\anish\projects\stealth-052`,
made from `main` after 0.5.1 (a8a7aaf).

**Done.**

- `speed-052` and `nav-052` merged by hand onto 0.5.1 by a fresh Claude worker (16a0768,
  85e3d86; Codex was in cooldown). Behaviour is 0.5.1's everywhere; the way data is read
  is the speed branch's. New in the merge: `cases/waiting.Mail` (the replies and events of
  many cases in a few queries) and a `newest.py` that no longer assumes every minute with
  activity shows a step. The worker drew every page with released 0.5.1 and with the
  first merge on three made-up profiles in six variants: 3,802 pages, 0 differences.
  The fixed limit in `tests/test_query_growth.py` went from 40 to 70 queries a page
  (0.5.1 asks more fixed questions; a company's page needs 62); the growth check itself is
  as strict as before. No test from `main` was changed except four waits in
  `tests/test_polish.py` for pages that now change in place.
- My checks of the merge: ruff, ruff format, mypy and the whole suite, exit 0.
- Your details read every sent letter at each visit (222 ms with 150 companies); the
  answer for each letter is now kept (`emails._names`, dropped when a person is deleted):
  44 ms. Test: `tests/test_emails.py::test_a_letter_on_file_is_read_once...`.
- Version 0.5.2, its release notes, the site, and the `upgrade` job now starts from 0.5.1
  (`FROM_SHA256` `236f8464...c349`, from that release's signed `SHA256SUMS`).

**Measured in the real window on the laptop** (150 made-up companies with four months of
history, `tools/big_profile.py`; ms from the pointer going down to the first frame of the
new page; typical then worst of 10; 0.5.2 at 3d228b8, after both rounds of fixes;
`python tools/page_timer.py <profile> --only window --only window-check --runs 10`; it
opens the real window):

| Page | 0.5.1 idle | 0.5.2 idle | 0.5.1 in a check | 0.5.2 in a check |
|------|-----------|-----------|------------------|------------------|
| Dashboard | 512 / 567 | 87 / 96 | 535 / 548 | 88 / 110 |
| Requests | 535 / 561 | 110 / 119 | 550 / 703 | 127 / 187 |
| Data brokers | 1402 / 1419 | 107 / 109 | 1844 / 2467 | 123 / 160 |
| Exposure | 461 / 477 | 76 / 112 | 488 / 629 | 85 / 124 |
| Protect yourself | 411 / 418 | 67 / 75 | 418 / 499 | 76 / 94 |
| Needs you | 447 / 454 | 74 / 98 | 453 / 522 | 74 / 86 |
| Reports | 553 / 567 | 101 / 112 | 608 / 933 | 116 / 161 |
| Settings | 433 / 469 | 70 / 76 | 443 / 595 | 77 / 109 |
| Help | 398 / 421 | 51 / 54 | 404 / 484 | 55 / 90 |
| Requests to a company | 468 / 471 | 73 / 112 | 490 / 607 | 86 / 186 |
| Back to Requests | 524 / 541 | 48 / 58 | 540 / 752 | 39 / 43 |
| A company to a message | 404 / 417 | 59 / 67 | 395 / 459 | 46 / 78 |
| Needs you to one by one | 433 / 454 | 48 / 50 | 432 / 583 | 49 / 64 |
| Reports to a month | 456 / 473 | 99 / 125 | 468 / 489 | 105 / 110 |
| Settings to Your details | 594 / 599 | 57 / 63 | 678 / 744 | 81 / 121 |

Against the target (under 100 ms typical, under 200 ms at worst, also in a check): every
worst time is under 200 (the highest is 187, Requests in a check). Typical times are under
100 except the three pages with a 150-line table or list: Requests (110 idle, 127 in a
check), Data brokers (107, 123) and Reports (101, 116), and a month's report in a check
(105). What is left there is the browser drawing 150 rows (about 40 ms) and Python making
them. The timer presses and lets go at once; a real press is held 80 to 120 ms, and the
page is asked for when the button comes up, so a person feels that much more.

**The three testers, two rounds (fresh Claude agents each round; Codex in cooldown).**

- Round one (at 616ec8d): no blockers. Fixed in aa18168: the "Checking for replies" note
  pushed the light/dark switch towards the middle of the top bar (also in released 0.5.1);
  search boxes and sort menus not matching the list after Back; "Saved" following to the
  next page; open sections fading in again on Back; focus leaving the search box after
  Enter; a whole page restored by the browser not brought up to date; templates made ready
  a second after starting (`server._warm_up`: first visits cost 150 to 550 ms); the
  Autopilot-off note worked out on every Dashboard and Settings view; "in 14 March 2023".
- Round two (at aa18168): no blockers. Fixed in 3d228b8: a button at the end of a list
  line that waits for a check had its note put beside it, which squeezed the line and made
  Your details scroll sideways (in released 0.5.1 too; `placeNote`); Settings gone back to
  showed a switch changed and never saved, or the value from between two saves
  (`data-as-saved`, `asSaved`); "You left that page before it was done" removed with
  "Saved"; People could show a deleted person's two sidebar numbers (`nav_seen` now tied
  to the person); going back to an error page showed `{"detail":"Method Not Allowed"}`
  (a GET to a form's address now goes to the Dashboard); open sections fading in on every
  visit to Protect yourself; Activity showing "form" as a title; letters typed while a
  search loads; `emails._names` hardened. Each fix has a test that fails without it.
- Whole suite after round two: one failure, `test_bounces.py::
  test_giving_up_after_days_of_trying_is_a_bounce[gmail]`, a random flake in the test (it
  rewrote "550" inside the letter's random reference); the test is fixed, 3/3 alone before
  and the file passes after. ruff, ruff format, mypy pass. The six held-back switches are
  still `False`.

**Left for later (found by the testers, not fixed in 0.5.2).**

- Speed: ask for a sidebar page when the pointer goes down, not when it comes up (hides
  80 to 120 ms of a real press; keep it to the sidebar, since `GET /cases/<id>` clears a
  form's confirmation); clicks abandoned in a row still cost full server time each (one
  abandoned 130 ms, five 479 ms: let in-place requests through one at a time and skip the
  ones whose caller has gone); draw only the first 50 rows of a long table, with "Show
  all" (300+ companies would miss the target: Requests is estimated at 205 ms server time
  with 500); `waiting.later_replies` builds a second `Mail` on every page (3 to 4 ms);
  `cases` is read 5 times on the Dashboard and Settings; `tools/page_timer.py --only
  server-check` can stop with `ConnectionAbortedError`.
- Whether WebView2 keeps whole pages in memory for Back was not tried in the real window.
- Wording and behaviour that isn't about speed: the Dashboard's "In progress" (69) and the
  Requests filter (54) count differently, and "Waiting on you" (63) differs from the
  sidebar (55); "about 297 minutes in all"; "Quick clicks: about a minute each" over a
  3-minute item; "Connect it" under Needs you leads only to the top of Your details; "This
  email has a link that Stealth won't show you" sits under text that shows the address;
  Skip on a company's page asks nothing first; "Don't add them" lands on Add a company
  with no message; "Nothing is sent until you've seen the letter" on Add a company reads
  wrongly with Autopilot on; a recovery step ticked but not saved looks done under
  "Saved"; in "Delete <person>?", Enter closes the box and deletes nothing, silently; Back
  after deleting a recovery log is a red page with "Go back and try again"; Activity shows
  only the newest 200 entries and doesn't say so; deleting a recovery log says "Saved";
  deleting a person or adding an email says nothing; two Cancel buttons while "Delete for
  good" waits; a month's report at 1024 x 640 and 150% breaks "They asked for ID" rows one
  word a line (in 0.5.0 too); Sent automatically's date column wraps; Find my old accounts
  and Sent automatically have no back link; a row marked new could rise again on Back
  (now cleared); jargon in places ("tamper-evident log", "SHA-256", "09:00 UTC").

**The update check itself was at fault, and is put right** (pull request #48, second run).
With a history made by 0.5.1 neither version read the first day's replies: the day's mail
servers numbered their emails from 1 again, and from 0.5.1 Stealth knows what it has read by
the mailbox's own numbers, so six new replies passed for six old ones and both versions sent
complaints where a reply had come. A real mailbox never reuses a number. Now `seed.py` keeps
what each mailbox held and `serve.py` puts it back first; `compare.py` fails if either
version leaves a first-day reply unread, and no longer expects every version to change the
database (0.5.2 doesn't: schema 16). A dry run from source passes: the same emails from
both, every reply read, the link through another site held back. Left for later, in 0.5.1
too: a person whose mailbox is replaced by another at the same address could have new
replies taken for old ones if the new one's numbers and UIDVALIDITY repeat the old one's
(`inbox/processor._to_read` goes by name alone). Rare; not seen.

**How it was released.** As 0.5.1 was (below): pull request, GitHub's runs, the
`upgrade-check` report read, merge, tag, the draft's files checked with the last release's
code and key, publish, the after-publish check.

**For whoever starts 0.5.3:** in the change that sets the version to 0.5.3, move
`FROM_VERSION` to 0.5.2 and `FROM_SHA256` to the hash above in `.github/workflows/ci.yml`.
Not before: while `main` is still 0.5.2 the check stops with "still 0.5.2 after the update"
(tried on pull request #49, and taken out again).

## 0.5.1 is live: 26 December 2026

**What happened.** Pull request #46 (`release-0.5.1`, tip 27f88f2) was merged into `main`
(merge commit 2ca9dca, the same tree as 27f88f2), tagged `v0.5.1`, built by GitHub and
published on 26 December 2026 at 04:03 UTC, on the maintainer's yes of 24 December ("if
everything passes"). Codex was in cooldown throughout (until 27 December 00:38 UTC), so
every review was by fresh Claude reviewers; **Codex is to look at 0.5.1 afterwards**.

**What 0.5.1 is.** Part 2 of the brief in full (no "Stealth is busy" page, Autopilot off
at once, an email never sent twice), much stricter reading of email (who sent it,
bounces, notices from mail systems, a full mailbox, one bad email), and the quick queue
items. **Part 1 was not delivered:** all six held-back switches are still `False`
(`flow.AVAILABLE`, `flow.AUTO_ALLOWED`, `verify.RELAYS_ALLOWED`, `verify.PRESS_ALLOWED`,
`verify.FORM_TIE_ALLOWED`, `tasks.LINK_BUTTON`): the second review passed none of them,
192.com's HubSpot link is still left for the person, and the form reader handled none of
the listed companies' real pages. The reasons are in the sections below. The speed work is
0.5.2 (below).

**What was checked before publishing.**

- Reviews, each by a fresh reviewer who hadn't worked on the change: links, six rounds
  and three narrow checks; busy, four rounds and a narrow check. The last verdicts: busy
  round four YES (at a5215c0); the final commits YES (at 430575b). What each found and
  what was left for 0.5.2 is in the sections below.
- Whole suite, ruff, ruff format and mypy on the laptop at 430575b: exit 0. At 27f88f2
  (two more one-line fixes and tests): one test with a made-up reading failed and was
  fixed; the files concerned then passed, and GitHub ran the whole suite.
- GitHub at 27f88f2, on the pull request, on `main` and on the tag: Windows, Linux and
  macOS tests green, all three packages built.
- The update from 0.5.0 with the real installers (the `upgrade` job), on the pull request
  (twice: 430575b and 27f88f2) and on the tag, the same each time: database 11 to 16,
  every case, event, letter and reply still there, checksums valid. First day, mail
  servers on the test machine only: three months of history, 4 emails with 0.5.0 and the
  same 4 with 0.5.1 (one formal complaint that was due, one new request after a "deleted"
  reply, two "email first" requests to web-form companies); one month of history, the
  same 31 with both (29 first formal complaints due that day, the same two requests).
  Nothing only one version sent; no company left in a different state; no form touched;
  the HubSpot link not opened and its reply under Needs you; no button under Needs you
  opens a link from an email; a second start the same day sent nothing more. The report
  and every email: the `upgrade-check` artifact of run 51888363638 (kept 30 days).
- The release's files, checked with 0.5.0's own code and update key: the signature on
  `SHA256SUMS` is accepted, the Windows installer (60,993,923 bytes, sha256
  `236f84647fb57d5234295b5d67b648d6a4b09e1228873a002f2a425a5053c349`), the Linux archive
  and the macOS image match it, a changed list and a changed installer are refused, and
  `gh attestation verify` passes. The published installer is byte for byte the one the
  update check installed.
- After publishing: 0.5.0's `updates.check` says "Stealth 0.5.1 is available" and its
  `app_update.download` fetches and accepts the public installer; the website says
  0.5.1; `releases/latest` is v0.5.1.

**Waiting for the maintainer (none of it holds anything up).**

1. After the deadline, "I've confirmed it myself" keeps the old deadline, so the next
   check may send the complaint. Should it give the company more time?
2. Should a later version make 0.5.0 refuse a profile that 0.5.1 has opened? For now the
   release notes say "Don't go back to 0.5.0".
3. After Autopilot is turned off, a daily check that was stopped can start again within
   minutes; approved letters then go from that check, within the daily limit.
4. "push to sync/wip?" has not been asked yet for this session.

**Next, in order.**

1. Codex (from 27 December): review 0.5.1 (`git diff v0.5.0 v0.5.1`).
2. 0.5.2, the speed work: hand-merge `main` into `speed-052` (worktree
   `stealth-052-speed`, tip 333501e; conflicts in `autopilot.py`, `db/connection.py`,
   `inbox/responses.py`, `senders.py`, `stealth_app/dashboard.py`, `monthly.py`,
   `tasks.py`, `views.py`) and then `nav-052` (worktree `stealth-052-nav`, tip 82fdd24;
   also `static/app.js`); move `FROM_VERSION` to 0.5.1 and `FROM_SHA256` to
   `236f84647fb57d5234295b5d67b648d6a4b09e1228873a002f2a425a5053c349` in
   `.github/workflows/ci.yml`; run `tests/test_query_growth.py` and the page comparisons;
   time every page in the real window (`bash C:/Users/anish/projects/stealth-052-nav-timing.sh`;
   target under 100 ms typical, 200 ms worst, idle and during a check); then a normal
   user, a designer and a speed reviewer as fresh agents, dark and light, two rounds at
   most; release as 0.5.2 if every check passes (the maintainer's yes covers it).
3. The items "left for 0.5.2" in the sections below, most useful first: a spam folder
   that never opens holds every chase and complaint; a second mailbox that keeps dropping
   the line delays the main mailbox's emails; the retry of set-aside emails should
   shuffle by day; one new unsaveable email a day holds everybody's complaints; an
   unreadable reply from a domain learnt later isn't read again; a notice sent as
   "Mail Delivery Subsystem <noreply@company>" still settles; Off can miss an email
   accepted in the instant after the press.
4. Forms and links: the work is on `forms-051` (worktree `stealth-051-forms`, 38bbae9),
   not merged. Nothing is switched on without a review that passes.
5. Tidy up: the review worktrees `stealth-051-rev*`, `stealth-051-links`, `-busy`,
   `-survey` hold only reviewers' probe tests and can be removed once Codex has looked.
   Slips to know of: a few `stealth-tests-*` folders may be left in the Windows Temp
   folder from reviewers' stopped runs.

## 0.5.1 as it was built: 24 to 26 December 2026

The sections below were written as the work went, newest findings among them.


**Where the work is (the laptop).** Worktrees under `C:\Users\anish\projects\`; the one
virtual environment is `stealth-in-app-updates\.venv` (run with `PYTHONPATH=src`).

| Worktree | Branch | For |
|----------|--------|-----|
| `stealth-051` | `release-0.5.1` (from `main` 54e9523) | Where everything is merged; the pull request comes from here |
| `stealth-051-busy` | `busy-051` | Part 2: no "Stealth is busy" page |
| `stealth-051-rev-attacker`, `-rev-safety` | detached at 54e9523 | The two reviewers' probe tests (not for merging) |
| `stealth-051-survey` | detached at 54e9523 | Opening real form pages only (`tools/forms_survey.py`) |

**The maintainer's brief, in short.**

1. Forms and links: a second safety review by at least two separate fresh reviewers, one
   as an attacker; fix every serious finding and review again. Then "Fill them in and show
   me first" on; "Fill them in and send" after 3 approved forms that went through, with a
   per-company off. Links: proven sender, HTTPS at every step, ends on the company's own
   site, only a clear confirm button; relays such as HubSpot covered; anything doubtful
   goes to Needs you with no clickable link. Never automatic: robot checks, ID, photos,
   signatures, payments, accounts, marketing. Check the form reader against real form
   pages by opening them only; test filling and sending on local copies; report how many
   listed companies it can handle.
2. "Stealth is busy": a setting saves during a check (at once if safe, else as soon as it
   can, and says so); anything that must wait stays on the same page, says what Stealth is
   doing and roughly how long, keeps what was typed; a small "Checking for replies" /
   "Sending letters" note on every page; a stuck check lets go by itself; Autopilot off
   always works at once and stops before the next letter. Tests for all of it.
3. Release: the backup test fix (queue 27) and other quick queue items; whole suite; the
   0.5.0 to 0.5.1 update check with real installers (move `FROM_VERSION` to 0.5.0, sha256
   `4dba7c7a388dc97ec44b95622265f6f43d6bae05855e72590e0acaf48f2e4eff`); read what it
   would send on its first day; then merge, tag, publish, and tell the maintainer what to
   click.
4. Speed (0.5.1 or 0.5.2): a made-up profile of 150 companies with months of history for
   every speed test; click-to-page times in the real window on Windows, idle and during a
   check; fewer queries (Dashboard about 710 a page, Requests 680, Data brokers 960 and
   316 ms); app-like page changes with the strict headers kept and nothing personal in the
   disk cache; nothing that delays a page; target under 100 ms typical, 200 ms worst; a
   test that fails if queries grow with the number of companies; then a normal user, a
   designer and a speed reviewer as fresh agents, dark and light, two rounds at most.

Limits: made-up data only, no real sending, no paid credits, never the real profile.

**Done so far.** Local `main` brought up to 0.5.0. Baseline suite green on the laptop.
Backup test made exact (queue 27, c4e919a). `ci.yml` upgrade job now starts from 0.5.0
(f941394; checksum read from the published `SHA256SUMS`).

**The second safety review (two fresh reviewers, 24 December): none of the four features
was ready, and some link faults are live in 0.5.0.** Their proofs are tests that fail on
54e9523; I reran the link ones and they hold. The probe files are in
`stealth-051-rev-attacker\tests\test_attack_*.py` and
`stealth-051-rev-safety\tests\test_safety_probe*.py` (copies in `probes\` of the two fix
worktrees, not committed).

- Links, serious: thread or reference alone counted as a proven sender (anyone who saw a
  letter could forge it); "will be processed" and pages still showing a button read as
  confirmed; account and newsletter confirmation emails were followed; the button press
  ignored what the page and form said (cancel, subscribe, pay were all pressed); a forged
  email (SPF and DMARC failing) put a clickable link on the company page
  (`views.py` `suggestion.link`, `case.html`), live in 0.5.0.
- Links, moderate or minor: a forged Authentication-Results believed where the provider
  adds none; a quadratic regex (`verify.TAGS`) freezes the program on a big page;
  customers' pages on shared hosts; a relay's own second hop refused; a crash mid-visit
  hides the reply; a reminder's link visited twice.
- Forms, serious: typing can send the form before the person says yes, and again each
  day; sent twice if the person also presses the page's button; changes after the picture
  not noticed; pre-chosen marketing or "access" options posted; any page with "gdpr" in it
  taken for the removal form; details can reach other hosts (redirected background post,
  worker socket, all of google.com behind a robot check, a form in a frame); "sent"
  reported as not sent (5 s wait, `document.body` null: this is queue 28's flaky test);
  wrong receipts counted towards the three approvals.
- Forms, moderate: private addresses reachable; a box named `action` stops every daily
  check; a looping page hangs the worker; auto forms ignore Autopilot's limits and the
  daily limit; address parts in the wrong boxes; the scan's listing page opened instead of
  the form.

**Decisions taken from the review.**

- Any link is opened only when the mail provider's own Authentication-Results vouches for
  the company's domain (Gmail: `mx.google.com`; other providers only where the id is
  known) AND the email is tied to the request (thread or reference, or a web form done or
  tried in the last 14 days, which is what lets 192.com work).
- A link from an email is clickable on the company page only for a vouched, tied email.
- The form window goes out only through a local proxy Stealth owns ("the gate"): company
  hosts on checked public addresses; closed from the first typed character until Send;
  then one POST whose body must match what was approved.
- **"Fill them in and send" (automatic forms) stays off in 0.5.1** whatever the re-review
  says: it needs hand-checked form addresses first, as nobody is there to notice a wrong
  form.
- Relays and pressing are switched on only if a fresh review of the fixes passes.
  Otherwise that part stays off and the rest is released.
- **Web forms stay off in 0.5.1 altogether** (decided 25 December, after the survey below).
  The safety fixes carry on in `forms-051` for a later release.

**The survey of real form pages (25 December; opened only, nothing typed or sent).** 451 of
the 585 listed companies with a form address were opened (all 184 core, 267 of 401
extended; 134 extended not reached). **The form reader could complete none of them.**
Of the core 184: 75 opened and were read, 50 were blocked by the site (403 or a robot
wall; the survey browser was headless, so this may be overstated), 29 have a form address
that isn't on the company's approved domains (15 are `suppression.peopleconnect.us`), 13
are gone (404), 4 redirect off the site, 13 failed. Of the 75 read, 30 have no form on the
page and 21 only a search box: **most listed addresses are privacy policies or home pages,
not forms.** So the list needs hand-checked form addresses before the feature is of any
use, and the reader has faults of its own (ordinary analytics trip "left the approved
site"; a robot check's frame can never load; false robot checks from the Roboto font;
`novalidate` forms, pages with a search box as well, and "Delete my information" not
recognised). Tool: `stealth-051-survey\tools\forms_survey.py` (not committed; it cannot
type or send by construction). Results: `stealth-051-survey\survey-results\results.jsonl`.

**Link fixes merged (cd3166b, 25 December).** `links-051` is in `release-0.5.1`: all twelve
link faults, with tests; ruff, format and mypy pass. Checked by reading `follow`, `_visit`,
`_check_page` and by running the link, lifecycle, tasks and held-back tests: one failure,
`tests/test_reply_types.py::test_a_very_long_reply_is_read_quickly`, a 2-second wall-clock
limit on code the change didn't touch, on a machine at full load (it passed in the quiet
baseline run: run it again when quiet before believing either way). Things to know:
only a Gmail mailbox (`mx.google.com`) has confirmation links opened now, any other
mailbox's go to the person, and README, getting-started and the Autopilot text say so; a
page saying "will be deleted when you press the button" is now unfinished, and is pressed
only if every press rule holds. The three switches are still `False`. A second review of
the merged code by two fresh reviewers is running in `stealth-051-rev2-attacker` and
`stealth-051-rev2-safety` (probe files `tests/test_attack2_*.py`, `tests/test_safety2_*.py`).
Not yet done from the queue: item 25 (`&amp;` in the form link).

**Second review of the link fixes (25 December): NOT YET for both switches.** The fresh
attacker forged the new sender check: Python decodes `=?u8?b?…?=` inside
Authentication-Results, and Gmail repeats the envelope address in a comment, so a crafted
address closes the comment and adds `dkim=pass header.i=@company`. With that, a link is
opened even with both switches off, and a forged email gets a clickable link. Also: a
genuine company email to someone else can be replayed; redirects skip the "address does
something else" check; "received… click here to finish" reads as confirmed; one odd HTML
email (`<![1`) or one very long word stops or freezes the daily check every day
(`classifier.plain_text`, `EMAIL_RE`, `processor.FINAL_RECIPIENT`: older code, live); a
forged reply quoting our letter settles a case; no warning is shown beside a reply whose
checks failed. Proofs: `stealth-051-rev2-attacker\tests\test_attack2_*.py` (copies in
`stealth-051-links\probes2\`). I reran them.

- **Pressing a confirm button stays off in 0.5.1** (`verify.PRESS_ALLOWED`): 40 of 40
  hostile pages were pressed; it needs an allow-list design and its own review.
- Round two of fixes is being made on `links-051` (from ccfec36): raw header reading, From
  on the company's domain, addressed to the person, the check at every hop, the crash and
  the slow patterns, stricter "done", warnings beside unconfirmed replies, nothing
  automatic from a reply whose checks failed (on Gmail: only from a vouched one).
- **Relays (`verify.RELAYS_ALLOWED`) go on only if a third review passes them.** Otherwise
  0.5.1 ships with all three link switches off and these fixes in.

**"Stealth is busy" merged (ccfec36).** `busy-051` is in `release-0.5.1`; ruff, format and
mypy pass on the merge. The whole suite ran to the end on ccfec36 with one failure:
`tests/test_reply_types.py::test_a_very_long_reply_is_read_quickly` (2.36 s against a 2 s
wall-clock limit on a loaded machine; the slow pattern behind it is being fixed in round
two of the link fixes). A fresh reviewer is
working in `stealth-051-rev-busy`. `speed-052` has `release-0.5.1` merged in (a9a5668);
the growth test then failed (the link fixes added a per-company query to the sidebar
count); fixed in eafe2f8 (`events.for_cases`, one read of the histories per page; every
page 19 to 30 queries at 50 and at 150 companies; 2,675 pages byte for byte the same as
a9a5668). I reran the growth test: exit 0. Two more jobs then started from eafe2f8:
app-like page changes on `nav-052` (worktree `stealth-052-nav`), and a fresh review of
the query reduction in `stealth-052-rev-speed` (probes `tests/test_speed_probe_*.py`).
Neither is merged. Timings in the real window are still to be taken on a quiet machine.

**Fresh review of the "busy" work (25 December, at ccfec36): NOT YET.** I reran the
proofs (`stealth-051-rev-busy\tests\test_busy_probe_*.py`; copies in
`stealth-051-busy\probes3\`): 20 fail. Serious: closing a sheet doesn't call off a
waiting action (a person is deleted after Cancel; `static/app.js` `ourTurn`/`waitForTurn`);
"Skip them" pressed after "Approve and send" is dropped and the letters go;
`emails.send_queued`/`senders.send_queued` hold a transaction across delivery, so a stuck
check still locks the person out (500s); a letter stuck in delivery can be sent twice
(`engine.send_requests` sends, then marks); "Autopilot is off" is lost if Stealth is
closed before the setting is saved. Moderate: switching Autopilot back on can freeze the
window; skipping several letters stops at the first already gone; two waiting forms, one
lost; queued letters still read "Approved" after Off. A fresh worker is fixing all of
them on `busy-051` (from 7ac6167); it needs a second review before it counts.

**Busy fixes merged (2c190e4, 25 December).** `busy-051` (9 commits, 4c24131..4f08e83):
a called-off form is never sent (`static/app.js`); every email is noted before it goes
(new table `delivery`, migration `0012_deliveries.sql`, `cases/deliveries.py`,
`engine.send_once`, `stealth/unsure.py`, `stealth unsure` on the command line: "may have
gone" is asked, never re-sent); no transaction is open during a delivery and a locked
database gives the calm page (`db/connection.py`: `patient`, `one_step`); Autopilot off is
a marker file `autopilot-off` in the profile folder before the page says so; a fresh
thread takes over from a stuck check; one pacer spaces all emails of a check. I reran the
first reviewer's probes on it: all pass but the one deliberately changed (one waiting
form per page). The author's whole-suite run: only the known reply-timing failure. A
SECOND fresh review is running in `stealth-051-rev2-busy` (probes
`tests/test_busy2_probe_*.py`); it must pass before release. Known and accepted for now:
if the line drops after the mail server took a letter, it is retried later, as in 0.5.0.

**Links and busy fixes merged together (ddafd9b), version 0.5.1 and notes (d8719cf).**
`links-051` (10535ae..4beb60b, bounce fix included) is merged; the one conflict was two
copies of the same all-or-nothing helper (`state.together` dropped for
`db.connection.one_step`). Whole suite on ddafd9b: one failure,
`tests/test_motion.py::test_a_page_following_work_changes_in_place` (scrollY 868 against
900), which passed 3 of 3 alone: taken as a load flake, to watch on GitHub's machines.
The reply-timing test passes now. Version is 0.5.1 in `pyproject.toml`,
`src/stealth/__init__.py`, `site/index.html`; `packaging/release-notes.md` is written for
ALL THREE link switches off (change its "Still held back" and "Stricter checks" items if
relays go on). Running now: third link review, attacker (`stealth-051-rev3-attacker`,
`tests/test_attack3_*.py`) and ordinary use (`stealth-051-rev3-safety`,
`tests/test_safety3_*.py`), each asked for two verdicts (ship with all off; relays on);
second review of the busy fixes (`stealth-051-rev2-busy`). Not built in the bounce fix:
a Needs you item for a bounce that carries nothing of ours (shown on the company's page
only). Still to do before release: act on the three reviews; CLAUDE.md's held-back
paragraph; push the branch, draft PR, GitHub's builds and the 0.5.0 -> 0.5.1 update
check (`packaging/upgrade_check/compare.py` should still pass: on its non-Gmail mailbox
the relay link is still "held" with "another website" in the reason), read its artifact.

**Third attacker review of the links (25 December, at ddafd9b): NOT YET, both states.**
"Vouched" could not be forged (120,000 generated values, header smuggling, From tricks).
What broke, proofs in `stealth-051-rev3-attacker\tests\test_attack3_*.py` (copies in
`stealth-051-links\probes4\`; I reran the dos and forms files: they fail as reported):
S1 one tiny email from anyone (`Content-Type: text/plain; a*`, deep brackets or nesting)
raises inside Python's parser BEFORE the per-message catch in `processor.handle`, so the
daily check stops every day (0.5.0 has it); S1b a reply dated the year 9999 does the
same; S2 a header full of `;` or many HTML parts freezes the check past the stuck limit;
S3 in the 14 days after a web form, a vouched email from that company about anything
(the attacker's own confirmation with `Cc:` added; a newsletter opt-in; a subject access
confirmation) gets its link opened. Moderate: a late bounce of the old letter kills the
new address; a forged From with no reference stops the automatic complaint (M2) and
hides a real question (M3); a forged "deleted" becomes a one-click "Yes, that's right";
an odd To header makes the company's page a 500; pages and addresses that pass the word
lists.

**DECISION: all three link switches stay off in 0.5.1** (`RELAYS_ALLOWED` too: three
reviews, not passed), and no link is followed on the web-form tie alone
(`verify.FORM_TIE_ALLOWED = False`, to be added): a link is opened by itself only for an
email that is proven (threaded to our letter or quoting its reference), vouched by Gmail
and addressed to the person. Round four on `links-051` (from 5f41bc5) fixes S1, S1b, S2,
S3 and the small moderates; M2 and M3 are left for 0.5.2 (they need a design change and
are in 0.5.0 too). After it: merge, whole suite, one more focused review of the all-off
state, then release. The release notes must be changed to match (form confirmations are
always left to the person; relays stay off).

**Third ordinary-use review of the links (25 December, at ddafd9b): NOT YET until five
small things are fixed** (probes `stealth-051-rev3-safety\tests\test_safety3_*.py`,
copies in `stealth-051-links\probes4\`; all added to round four): a REAL bounce that
quotes nothing of our letter now loses the case (complaint to a dead address on day 32,
"complain to the ICO" on day 62): it gets a Needs you item with "Yes, it bounced" / "No,
ignore it" and holds the complaint meanwhile; a waiting confirmation email leaves Needs
you if the form is recorded 15+ days later; "I've confirmed it myself" can discard an ID
request or unread reply, and isn't offered after the deadline; honest signed mail with
an SPF softfail (forwarded) or a mailing service's failing second signature is called
"failed its sender checks"; pages such as "submitted: an email is on its way with a link
to confirm" are read as confirmed (0.5.0 too). **Honest cost of the new sender rule, by
its matrix (17 sender shapes x 10 reply texts, run against v0.5.0 too):** in a Gmail
mailbox, replies now WAIT for the person when they come from the company's domain with
SPF only and no DMARC, Microsoft 365 / Google Workspace default signing, a helpdesk
(Zendesk, OneTrust), a parent company or another country's domain, or with the person in
Bcc; on other mailboxes replies behave as in 0.5.0 but no confirmation link is opened.
Its GUESS for 60 companies: about 5 to 10 more items under Needs you than 0.5.0 on Gmail,
3 to 6 more on other mailboxes. Safest way to win some back later: fill in
`reply_domains` (exact helpdesk hosts and parent domains) for the 197 core companies;
only 4 of 612 have it. Left for later: a backup restored from before a visit reopens the
link; OneTrust confirmation emails matched to no company are never shown (6+ form
addresses are on onetrust.com).

**Round four of the link fixes (25 December): merged as 2602a0d** (`links-051`
9cbecc4..91c36be, 12 commits; clean merge). Every item on the third attacker's and
third ordinary-use reviewer's lists is fixed except those put aside: M2, M3 (0.5.2),
items 10, 14, 17, 18. New: `inbox/parsing.py` (limits; an unreadable email is
remembered by fingerprint, migration `0013_unreadable_mail.sql`, newest 5,000),
`cases/waiting.py` (an unmatched bounce is ONE question under Needs you, "Yes, it
bounced" / "No, ignore it", and holds chase, complaint and ICO-ready until answered),
`verify.FORM_TIE_ALLOWED = False` (a web form's confirmation email is always left to
the person), stricter page and address reading, "failed" only on DMARC or the
company's own signature. I checked it: the worker's 12 test files exit 0, ruff,
format and mypy clean; the third reviewers' probes (`stealth-051-links\probes4`):
every attack3 dos/bounce/pages/sender probe passes; 70 still fail, all of them
either the form-tie decision, M2/M3, item 10, or honest emails that now wait for the
person (20 long emails, 9 pages, 12 addresses). Honest cost, 17 senders x 10 texts on
Gmail: 24 of 170 waited in 0.5.0, 103 now (other mailboxes: 24, then 42). Honest
confirmation emails that answer our letter: 62 of 75 opened and confirmed; HubSpot and
other tracking links 0 of 6. `PRESS_ALLOWED` on still fails 33 of 40 button probes: it
stays off. Open question for the maintainer: after the deadline, "I've confirmed it
myself" keeps the old deadline, so the next check may send the complaint.
**Fourth review started** at 2602a0d: attacker (`stealth-051-rev4-attacker`) and
ordinary use (`stealth-051-rev4-safety`), both fresh. The whole suite is running on
2602a0d. Busy round two must use migration 0014 or higher.

**Whole suite on 2602a0d:** three failures. One real, fixed in f5e8bcd
(`settings.html` printed `hasn&#39;t`; `tests/test_setup.py::
test_daily_checks_can_be_turned_off_and_moved`). Two flaky under load, to watch on
GitHub: `tests/test_polish.py::test_chart_numbers_sit_on_their_lines` (passed 3 of 3
alone) and `tests/test_busy.py::test_closing_the_delete_sheet_calls_the_delete_off
[outside]` (busy round two is fixing it).

**Query reduction goes in 0.5.2, not 0.5.1.** A trial merge of release (2602a0d) into
`speed-052` conflicts in 8 files, 17 hunks (`autopilot.py`, `db/connection.py`,
`inbox/responses.py`, `senders.py`, `dashboard.py`, `monthly.py`, `tasks.py`,
`views.py`); the merge was undone, `speed-052` is still 333501e.

**Fourth review of the links, attacker (25 December, at 2602a0d): NOT YET.** Probes
`stealth-051-rev4-attacker\tests\test_attack4_*.py` (copies in
`stealth-051-links\probes6\`; I reran reply/site/shown/bounce: they fail as reported).
Held: 32 of 32 odd link shapes, 10 of 10 redirects, about 650 odd header values, 28
Message-ID injections, floods of 1,000 forged emails, all six switches. Findings:
F1 SERIOUS (also 0.5.0): an odd Message-ID (form feed, U+2028, lone surrogate) breaks
the company page (500) and can stop every daily check (`responses.response_message`,
`follow_up_message`, `emails.message_for` raise ValueError; callers catch only
StealthError). F8 SERIOUS (also 0.5.0): one unparseable link or redirect on a
company's site stops every daily check (`custom/policy_fetch.py`; `reach.run` catches
only StealthError; repeats each check). F9: `policy_fetch` patterns are worse than
linear (20 KB page: 50 s) and there is no overall deadline. F5 SERIOUS, NEW in 0.5.1:
`views.link_to_use` shows an address to copy from any email whose sender is confirmed,
even if not tied to the request or not addressed to the person. F2 SERIOUS (also
0.5.0): Gmail search stops silently at the newest 2,000, so a flood hides a real reply
and a wrong complaint follows. F10: BOUNCED has no route to a reply state, so a real
answer after "Yes, it bounced" is only filed. F6: Rebuild trusts From alone for "sent
letters". F4: bounce-shaped and from-self slow emails are re-read every check. F11:
pages that say "denied"/"unsuccessful"/"retain" read as confirmed. F7: quadratic
`_form_sent_lately`. F3: whole mailbox in memory. Unproven: dedupe by Message-ID alone.
Round five of fixes is under way on `links-051` (from f5e8bcd). The ordinary-use
reviewer (`stealth-051-rev4-safety`) has not reported yet.

**Fourth review of the links, ordinary use (25 December, at 2602a0d): NOT YET.**
Probes `stealth-051-rev4-safety\tests\test_safety4_*.py` (copies in
`stealth-051-links\probes7\`; I reran update/bounce/bounce2/last/more/odd: 38 fail as
reported). Held: 26 of 26 life stories, 38 of 38 odd email shapes, two mailboxes,
reread, the interface checks, both migrations on a profile really built by 0.5.0.
S1 SERIOUS, NEW: after updating, emails with unusual Message-IDs are read again as new
(0.5.0 stored `str(message.get("Message-ID"))`, 0.5.1 looks up the raw header), and
last round's "deleted" can close this round's request; fix: recognise an email on
file by the digest of its raw bytes. S2 SERIOUS, new for 4.x.x "gave up" bounces: a
bounce for one person behind a shared address restarts a request the company has
acknowledged (new letter, deadline restarts, a running complaint dropped); on the
first check after updating a 24-company 0.5.0 profile this sent 3 new letters. S3 is
the attacker's F10. Moderate: the bounce question isn't announced (Check now, tray,
CLI); it is asked about a letter already acknowledged; "its website gives no other"
said before Stealth looked; a reply after a case is settled isn't under Needs you;
outside Gmail dkim+dmarc pass with spf=softfail is called failed. Minors m1 to m8
(a missing stored email file gives a 500; "does nothing more until you answer" untrue
for extra-address notes; monthly report; double click; `parsing._CONTENT`; a gap; CLI
help). 11 of 49 rule removals unnoticed. All sent to the link worker as an addition
to round five, except the reviewer's relaxation 1 (aligned SPF pass without DMARC
counts for settling): a new trust rule, left for 0.5.2. The first check after
updating must be measured again on round five (`scratchpad\rev4-safety\up.py`).

**Round five of the link fixes (25 December): merged, release tip 64c4524; fifth review
started.** `links-051` 9765c55..e5eb540 (22 commits; it already held `busy-051` round
two). Every item of both fourth reviews is done: F1 to F11 and the dedupe doubt; S1 to
S3, M2 to M6, m1 to m8, the untrue sentences, and tests for the seven unnoticed rules.
What changed most: a mailbox is listed whole and read oldest first, one email at a time,
at most 2,000 emails or ten minutes a check, and while any are left nothing that rests
on silence happens (`processor._to_read`, `cycle._unheard`); each company and each step
of the check is fenced (`cases/fence.py`, `cycle._step`); every email is remembered by a
fingerprint once read; an email dated before the present letter settles nothing; a
bounce changes nothing if they answered since, if it names only other addresses, or if
it is about an earlier letter; a reply after a bounce is put to the person; an address
from an email is shown only when the email is surely the company's and the address is on
its own site (`views.can_show`); website reads have deadlines (`core/within.py`); new
command `stealth bounce`. My checks on e5eb540: ruff, format, mypy clean; the fourth
reviewers' probes (`probes6`, `probes7`, run from inside `tests/`) all pass except
`test_safety4_more::test_many_unreadable` (wants 5 or fewer remembered emails, gets 13:
deliberate, emails still in the mailbox stay remembered); **whole suite exit 0**
(`scratchpad\suite-e5eb540.txt`); the merge into release was clean. The worker's
measurement of updating a made-up 0.5.0 profile: day 1, first check, ONE letter 0.5.0
would not have sent (to a new address from the company's site after a real 4.x.x "gave
up" bounce for exactly the address written to, about the newest letter, never answered;
0.5.0 acted only on 5.x.x), which I accept and the release notes now say; day 60, no
emails and 10 companies ready for the ICO against 11 (the eleventh waits for its bounce
question); day 95, nothing. Left for 0.5.2: a reply to a company already ready for the
ICO is announced but the Needs-you item doesn't mention it (same in 0.5.0). The fifth
fresh review is running at 64c4524: attacker in `stealth-051-rev5-attacker`
(`tests/test_attack5_*.py`), ordinary use in `stealth-051-rev5-safety`
(`tests/test_safety5_*.py`), scratch folders `scratchpad\rev5-attacker` and
`scratchpad\rev5-safety`. The busy worker was told to merge `links-051` (e5eb540) into
`busy-051` before going further with round three.

**Busy fixes, round three (25 December): merged, release tip dbe0b8f; fourth review
started.** `busy-051` 9765c55..05ce2b8 (it merged `links-051` e5eb540 first, 4cb319b;
clashes only in `cycle.py` and `followups.py`). Every finding of the third review is
fixed (most in ddd545a; tests in `tests/test_busy_told.py`). Pressing Off while
Autopilot is on now stops everything not yet handed to the mail server, emails the
person approved included; those stay approved, the page says how many wait, and they go
at the next check. "It went" files the copy as of when it was sent (migration
`0014_sending_copies.sql` keeps an extra-address or other-address email while it is
being sent). The first email that may have gone ends that run of emails. Left: a thread
stays behind for each check that never returns (it sends nothing if it wakes);
extra-address and other-address emails already in doubt before migration 0014 have no
stored text, so "It went" files no copy and frees the day's place for those. My checks
on 05ce2b8: ruff, format, mypy clean; the third reviewer's probes (`probes8`, run from
inside `tests/`) all pass except `test_threads_after_fifty_stuck_checks` (the thread
leftover); **whole suite exit 0** (`scratchpad\suite-05ce2b8.txt`); the merge into
release was clean. The fourth fresh review runs at dbe0b8f in `stealth-051-rev4-busy`
(`tests/test_busy4_probe_*.py`, scratch `scratchpad\rev4-busy`).

**Fifth review of the links, attacker (25 December, at 64c4524): NOT YET, two blockers;
round six started.** Probes in `stealth-051\stealth-051-rev5-attacker\tests\
test_attack5_*.py` (copied to `stealth-051-links\probes9\`); I reran them and they fail
as reported. A (serious, also 0.5.0): an email whose body says `charset=utf-7` or
`unicode_escape` with half a character makes the company's page and the email's page a
500 every time, and `charset=punycode` makes the page take time that grows with the
square of the length (`views._words` uses the email's own charset). B (serious, NEW): a
reply that couldn't be matched is remembered by fingerprint and never read again, so if
its domain is learnt later (a broker-list update) the reply stays hidden and a "no
reply" complaint goes (`processor.handle`, `_remember`, `_to_read`). Sent to the link
worker as round six, with C (a real reply from the company's `postmaster@` taken for a
bounce and dropped; also 0.5.0), D (IMAP `NO` to a FETCH taken for silence; also 0.5.0),
F (a plain-words non-delivery notice that threads to our letter undoes a real bounce;
new) and I (`policy_fetch._ask` decodes with the website's charset). Left for 0.5.2: E
(a flood bigger than one check, every day, holds every complaint; fails safe), G (a
letter already queued to a new address still goes while mail is unread), H (9 of 36
"no" pages such as "Decision: not upheld" read as confirmed; the case only goes back to
waiting). Round six starts from `busy-051` 05ce2b8 on `links-051`. The fifth
ordinary-use review is still running.

**Link fixes round six and busy fixes round four (26 December): merged, release tip
a5215c0; two narrow fresh checks started; draft pull request next.** The session was
restarted while both workers were finishing, so neither reported; their work was
committed and the trees clean, and I checked it myself. `links-051` 05ce2b8..b8e9c9b (15
commits): bytes are read only as a charset in real use (`core/charsets.py`; fixes the
500 and the slow page), an unmatched email is read again when what it could match
changes (migration `0015_unmatched_mail.sql`), a reply from a company's postmaster
address is a reply, an IMAP `NO` is not silence, a non-delivery notice is never "an
answer after a bounce", an email that can't be fetched or kept is set aside after three
checks on three days and put to the person (`inbox/stuck.py`, migration
`0016_stuck_mail.sql`), and the ordinary-use reviewer's wording items. `busy-051`
05ce2b8..6803b6b (7 commits): Off names an email accepted while Off is being saved; a
lapsed question keeps its place in the day's limit; an email that may have gone ends
all sending in that check; a reply quoting the reference shows a FIRST letter in doubt
went; ticks and choices are put back as well as text. My checks: ruff, format, mypy
clean on both and on the merge; the fifth attacker's probes pass except those left for
0.5.2 (H: 9 confirmation wordings; E: the flood; G: a queued letter while mail is
unread) and one that expected a timeout the fix removes; the ordinary-use proofs all
pass; the fourth busy reviewer's probes pass except "an outage that lasts a day asks
once each half hour" (left as it is) and one that expects a reply quoting the reference
to prove a complaint went (the rule covers first letters only; the release notes say
so). **Whole suite on the merge (19a1858): one failure**,
`test_busy_more::test_what_came_meanwhile_is_read_again_once_the_person_says_it_went`,
a test the busy worker's last rule made out of date (its reply quoted the reference,
against its own description); corrected in a5215c0, and `test_busy*.py` exit 0. The
update check's dry run from source at a5215c0: same 31 emails with both versions, "All
checks passed". Narrow fresh checks of just these two change sets run at a5215c0 in
`stealth-051-rev6-links` (`tests/test_links6_probe_*.py`) and `stealth-051-rev5-busy`
(`tests/test_busy5_probe_*.py`). Left for 0.5.2 from these rounds: E, G, H above;
complaints and answers sent with a button have no daily-limit check (same in 0.5.0);
at "Ready for the ICO" a reply that asks something shows only as an Optional item.

**Narrow fresh checks of the last two rounds (26 December, at a5215c0), and what I
changed after them.** Links round six (`stealth-051-rev6-links\tests\
test_links6_probe_*.py`): NOT YET, one blocker, new in round six: since a reply from
`postmaster@`/`mailer-daemon@` is no longer dropped, a mail system's notice in words
nobody listed ("This email account has been deleted", "deleted by our spam filter")
was read as the company's answer and could settle a request as "They've deleted your
data", even after a real bounce. Fixed by me with the reviewer's one line
(`processor._read`: a reading from such an address is never confident, so the person
reads it) and `tests/test_notices.py` (16 cases fail without it). Also fixed by me,
because it was new: an email set aside after three failing days was never tried
again; now up to 20 set-aside emails are tried once more at each check and count for
nothing (`processor._to_read`, `AGAIN_AT_MOST`; test
`test_stuck_mail::test_an_email_set_aside_is_read_once_the_mailbox_hands_it_over`,
which fails without the rule; `test_one_that_is_never_handed_over...` now expects the
retry). Left for 0.5.2 from that check: a wrong complaint can go on the day an email is
set aside (0.5.0 complains sooner); a spam folder that never opens holds every chase
and complaint (new; the summary says so each time); one new unsaveable email a day
holds everybody's complaints; an unreadable reply from a domain learnt later is not
read again; one email the provider answers with an error still stops the check (old);
a real answer from `postmaster@` that uses a notice phrase is dropped (old); gaps in
the non-delivery word list; old newsletters move a newly added company to "replied";
the match fingerprint leaves out our letters' Message-IDs. Busy round four
(`stealth-051-rev5-busy\tests\test_busy5_probe_*.py`): YES, no blockers. I took its
two smallest findings: `app.js` `keepTyped` never puts back a box named `autopilot` or
`outcome` (an unsaved Autopilot switch could be shown wrongly after a waiting form
went), and `CalledOffError`'s hint no longer says "It won't go by itself later" (with
"Send complaints automatically" on, it may). Its probe
`test_a_late_answer_says_nothing_of_a_repeat_letter` is now in `tests/test_busy_told.py`.
Left for 0.5.2: a second mailbox that keeps dropping the line delays the main
mailbox's emails by a check each time; Off can miss an email accepted in the 14 to 26
ms between the press and `_hold_off` reading the last message; ten small rules no test
notices (listed in the reviewer's report: only name sent emails if Autopilot was on,
"Stopping" only for this person's work, `written_to_since` counts only outgoing
emails, and others).

**A last fresh review of those small fixes (26 December, at 2cad9bd;
`stealth-051-rev7-last\tests\test_rev7_probe_diff.py`): NOT YET, one blocker**, fixed
by me: `stealth reread --live` read a stored notice with `processor.classify`, which
didn't have the new rule, and settled it. The rule now lives in `processor.classify`
(the sender from the email's own From header), so both routes have it, and the reading
is marked `notice` (kept with the reading). Also from that review, done: the sender
pattern takes `postmaster+tag@`, `mailerdaemon@` and a bare `MAILER-DAEMON`
(`BOUNCE_SENDERS`; bounce tests pass); Needs you offers no one-click "Yes, that's
right" for a `notice` reading (`tasks.py`); the retry of set-aside emails stops at
once when the mailbox itself refuses (`StealthError`), stops after three failures at
one check (`AGAIN_MISSES`), and starts with different ones each day so each has its
turn; the Needs you wording no longer says "It won't try again"; `keepTyped` matches
`^autopilot$` and `^outcome$` only, so the Autopilot start date is still kept. Tests:
`tests/test_notices.py` (reread, one click, sender spellings), `tests/test_stuck_mail.py`
(`test_only_a_few_set_aside_are_tried...`, `test_a_mailbox_that_refuses...`). Left for
0.5.2 from it: a notice sent as "Mail Delivery Subsystem <noreply@company>" still
settles (as in 0.5.0); on an IMAP server with no UIDVALIDITY the "look at it yourself"
item stays after the email is read; an email the person marked "I've looked" is still
retried, so a late read could answer what they answered by hand; on Python 3.12.16
and later a broken `<![` hides the words after it instead of sending the email to the
person (as `<!x` always did; a stricter `plain_text(strict=True)` would raise when the
parser has text left unread). The reviewer found nothing in these changes that makes
Autopilot send an email it didn't send before; an acknowledgement from `postmaster@`
now goes to the person, so that company's automatic complaint waits for them.

**Final fresh check of that last commit (26 December, at 430575b;
`stealth-051-rev8-last\tests\test_rev8_probe_last.py`): YES, safe to release, no
blockers.** Two of its points taken at once, each one line that makes Stealth do
less: Autopilot's follow-ups answer nothing to a `notice` reading
(`followups._due_for`; before, "use our web form" or "you have been unsubscribed" from
`postmaster@` could make a form answer or a chase due), and a From nobody can make out
(`postmaster@x <postmaster@x>`, two addresses, `<>`, none) counts as a mail system's
too (`processor.classify`). Tests in `tests/test_notices.py`. Left for 0.5.2: the
retry of set-aside emails starts at `day * 3 % n`, so with checks only every other day
or weekly some never get a turn while three keep failing, and one that always raises
a `StealthError` ends the retry before those just after it (fix: a shuffle seeded by
the day); the Needs you words "tries again at each check" aren't true of each one when
more than three keep failing; "acme Ltd has refused" is stated without "it isn't sure"
for a notice.

**GitHub's first run on pull request #46 (c4cc48f): Windows and macOS passed, Linux
failed four tests**, so the `upgrade` job was skipped. The four
(`test_inbox_safety::test_an_email_nobody_can_read_goes_to_the_person_once[True-...]`,
`test_odd_email::test_an_odd_email_with_only_our_id_in_its_headers_is_matched`) relied
on Python's HTML parser raising on a broken `<![`, which 3.12.10 does (Windows, macOS,
the laptop) and 3.12.16 (Linux's) no longer does. The app handles both; the tests now
use a fixture, `parser_gives_up`, that makes the parser give up whichever Python runs
them. Whole suite on the laptop with the link changes: exit 0.

**Fourth review of the busy fixes (25 December, at dbe0b8f): NOT YET, one small
blocker; round four started.** Probes in `stealth-051-rev4-busy\tests\
test_busy4_probe_*.py` (copied to `stealth-051-busy\probes11\`); I reran them: 8 fail,
as reported. A (the blocker; new, mild): `dashboard.set_autopilot` looks for emails on
their way only after writing the marker and saving, so an email the server accepts in
that gap (about 0.2 s) goes unnamed and the page says "Stealth stopped before sending
anything else"; fix: read `engine.last_message` first thing in `_hold_off` and name
everything in `engine.written_to_since`. B (moderate; 0.5.0 worse): a question that
lapses gives its place in the day's limit back. C to E are wording: "one outage means
one question" holds only per kind of email; a reply proves an email in doubt went only
if it carries that email's Message-ID; "go at the next check" ignores the daily limit.
F: small things by reading. G: 11 rules no test noticed. What held: 129 process kills
across all 12 kinds of email (0 duplicates, 0 lost without a question, 0 limit
breaches), 24 three-process races, Off in 85 combinations, a 0.5.0 profile sending the
same emails over 9 days, every settings form saved during a real check in a real
browser with no error page. All sent to the busy worker (branch `busy-051`, from
05ce2b8) as a short round four. After it: a narrow fresh check of that diff only.

**The update check would have failed on GitHub; fixed, and a dry run from source
passes.** 0.5.1 reads an IMAP mailbox by UID (`UID SEARCH`, `UID FETCH`), and the update
check's local mail servers were the released version's (`serve.py` runs with 0.5.0's
source), which answer only the older commands: the new version's first day ended
"Stealth couldn't reach your email provider (127.0.0.1)". Real IMAP servers all answer
UID commands, so this was a fault in the check, not the app. Now `serve.py` loads this
build's `src/stealth/devmail/servers.py` by its path, and that server answers both
forms. The dry run on the laptop (made-up profiles, local servers only, no installers:
`scratchpad\upg_dry.sh <worktree>`; 0.5.0's source from `git archive v0.5.0`) at the
release tip: both versions sent the same 31 emails (2 for the three-month person, 29 for
the one-month person), no company was left in a different state, the link through
another site was left for the person as held back, "All checks passed". The real check
with both installers still has to run on GitHub.

**Fifth review of the links, ordinary use (25 December, at 64c4524): YES.** No wrong,
doubled or mis-addressed email in the update runs (24, 77 and 231 made-up companies, a
rebuilt profile, a second mailbox, automatic complaints without Autopilot; days 1 to
95) or in 33 life stories on Gmail and IMAP, Autopilot on and off. Every email that
differs from 0.5.0 was judged right: a new letter after a real 4.4.7 "gave up" or a
qmail bounce quoting our letter (0.5.0 complained to the dead address); a new request
when the complaint itself gave up; replies with odd Message-IDs that 0.5.0 lost are now
read, so details are sent and wrong complaints are withheld; with Autopilot off no email
differs. The fix worker's "day 60: no emails" held only for its own profile: on the
wider set a day-61 update sends one new request (the complaint gave up) and one answer
with details, both right. Backlog: 3,000 emails take 2 checks and 10,000 take 6, no
reply lost, due items up to 5 days late. Honest replies waiting for the person, of 170:
Gmail 103 (0.5.0: 24), other mailboxes 33 (24). Probes in
`stealth-051-rev5-safety\tests\test_safety5_*.py` (copied to
`stealth-051-links\probes10\`); I reran the six failing proofs. Sent to the link worker
as an addition to round six: an opt-out-only reply shown as the quick click "says it has
deleted your data" (`tasks._about`; also 0.5.0); one email that can never be saved or
fetched stops everything that rests on silence for good (set aside after three checks
and tell the person); a refusal shown as "Deadline passed" with Autopilot off; "Check
now" saying replies are under Needs you when Autopilot answered them; `stealth inbox`
advice that always fails; three untrue sentences in CLAUDE.md and README; tests for nine
rules no test noticed. I corrected three release-note sentences myself. Left for 0.5.2:
at "Ready for the ICO" a reply that asks something shows only as an Optional item.

**My slip with the fifth review's worktrees, put right.** I made them with a relative
path, so they were inside the release worktree; both reviewers worked there. Once they
had finished I moved them out with `git worktree move`: they are now
`C:\Users\anish\projects\stealth-051-rev5-attacker` and `...-rev5-safety`. Nothing
from them was ever committed.

**Third review of the busy fixes (25 December, at 9765c55): NOT YET; round three
started.** Probes in `stealth-051-rev3-busy\tests\test_busy3_probe_*.py` (copied to
`stealth-051-busy\probes8\`); I reran them: 27 fail, as reported. Serious: (1) the
phone-number answer goes twice when its "Did this email go?" note is dropped by the
person recording "no data" or "removed" (`deliveries.drop_outlived`, `followups._phone`;
0.5.0 resent too); (2) "Autopilot is off. Stealth stopped before sending anything else."
is untrue when Off is pressed while connecting for an approved letter or an
extra-address email, after On then Off in a check that began off, or while a send has
hung for over two minutes (`dashboard.set_autopilot`, `engine.send_requests.may_go`,
`emails.send_queued`, `unsure.on_its_way`); (3) "It went" frees the day's place, so the
daily limit is passed (`engine.sent_today`, `unsure.it_went`; 0.5.0 was worse).
Moderate: text typed in a second box lost when a waiting form goes (`app.js`
`waitForTurn`); a refused extra-address email called "may have gone" (`details._send`);
"Nothing needed doing today" after an extra-address email went; a "Check now" that
breaks off names nobody already written to; an old page's "It went" answers a different
email; a stuck check let go of while connecting still sends; two programs at the day's
last place; one outage makes a question per company. Minor ones and 26 rule removals no
test noticed are in the brief. What held: 210 real process kills mid-send (0 duplicates,
0 lost without a question), three processes on one profile, and a 16-company 0.5.0
profile sending exactly the same emails with old and new code. All of it went to the
busy worker (branch `busy-051`, from 9765c55) as round three; after it, a fourth fresh
review.

**Busy fixes, round two (25 December): merged, release tip 9765c55.** `busy-051`
7d4811b..5e05f2c, then my merge of release into it (five files clashed: `cycle.py`,
`inbox/processor.py`, `dashboard.py`, `views.py`, `scheduler.py`; the script I used is
`scratchpad\resolve_busy_merge.py`, from the worker's own trial merge) and a
fast-forward of `release-0.5.1`. **The whole suite on 9765c55: exit 0.** All nine
must-fix items and the smaller ones are done: one sending rule in `mail/base.py`
(`DIDNT_GO`, `hand_over`, `MayHaveGoneError`: only a clear refusal or a failure to
connect or sign in means "didn't go"); a waiting form holds while another sheet is
open; connect, note, last look at Off, send; a reply or bounce with the email's
Message-ID proves it went; complaints get a `delivery` note; `migrate` refuses a
newer database; extra-address emails get the two-minute rule, a Needs-you item and
count to the limit; slow routes moved off the event loop; `state.transition` is
conditional and raises `MovedOnError`. No migration added. I reran the second
reviewer's probes on 5e05f2c: five fail, each explained by a deliberate change.
Decision taken (6b): NO setting was added to make 0.5.0 refuse an updated profile,
because 0.5.0 answers an unknown setting with a 500 on every page, not a clean
refusal; the release note "don't go back to 0.5.0" is the only protection (told to
the maintainer). **Third review of the busy work started** at 9765c55
(`stealth-051-rev3-busy`). The link worker has been told to merge `busy-051` into
`links-051` during round five.

**Second review of the busy fixes (25 December, at 2c190e4): NOT YET.** Probes
`stealth-051-rev2-busy\tests\test_busy2_probe_*.py` (copies in
`stealth-051-busy\probes5\`; I reran the twice/told files: 30 fail as reported). Held
up: three real processes on one profile (25 letters, none twice), a power cut at each
step, 25 call-off combinations, no 500 with the database locked, Off during a send, the
migration from a real 0.5.0 profile. Serious: (1) an email the server ACCEPTED goes
again if the connection then drops (any error counted as "didn't go": SMTP after DATA, a
bad QUIT after 250, a lost Gmail answer or 5xx): 16 of 16 went twice; (2) approved
letters go while "Skip ticked companies" is open over the waiting form; (3) "Autopilot
is off. Stealth stopped before sending anything else." can be untrue while a letter is
connecting; (4) a reply to a letter in doubt is lost and a false complaint can follow;
(5) a crash mid-complaint is recorded as "a formal complaint went" and never asked about;
(6) going back to 0.5.0 re-sends a letter in doubt (0.5.0 opens schema 12 silently and
doesn't know the `autopilot-off` file). Moderate: extra-address follow-ups in doubt
(no two-minute rule, not under Needs you, not counted in the daily limit);
`/settings/mailbox`, `/details/sender`, "Back up now" block the event loop; a let-go
check can overwrite what the person did meanwhile (`state.transition` writes from an old
copy); 35 of 51 removed rules went unnoticed by the busy tests. Round two of fixes is
under way on `busy-051` (from 25302cb). The release notes need "don't go back to 0.5.0".

**Web-form safety fixes built (`forms-051`, 5a72a41..38bbae9, 25 December; NOT merged,
NOT in 0.5.1, not reviewed).** `forms/gate.py` (a CONNECT-only proxy: the form window's
only way out; shut from the first typed character until Send, then one connection for
the one POST, compared field by field with what was approved), `window.py` stages,
stricter `plan.py`/`page.py` (removal wording in the form itself, nothing pre-chosen,
no hidden boxes filled), `receipt.py` verdicts, "may have gone" with "It went"/"It
didn't go", automatic forms obey Autopilot, the start date and the daily limit.
`flow.AVAILABLE` and `AUTO_ALLOWED` stay False. On made-up copies of the nearest real
pages it fills a plain first name/last name/email/Delete form and refuses tick-box
Delete/Access choices, a page with a second (search) form, and `novalidate` forms: so
"show me first" would handle few real sites; the survey hasn't been re-run. Before it can
ship: merge `release-0.5.1` into it by hand (conflicts in `forms/flow.py` and
`stealth_app/forms.py`: keep the release's `watch` and `saving()`; let the `Stopped`
exception through the per-company `except Exception` in `flow.run`; the gate uses
`verify._bounded`, `_resolve`, `_public`), a fresh attacker review, hand-checked form
addresses in the broker list, the survey again. Its untracked `probes/` holds the first
reviewers' probes; some still fail as written for reasons its report lists (they use
auto without Autopilot, or map names inside the browser).

**Link fixes, rounds two and three (merged: see above).** Commits
10535ae..53740dd: new `inbox/sender.py` (raw headers, a tokenizer for Gmail's
Authentication-Results that accepts quotes only as the whole value of five named
properties, From on the company's domain, addressed to the person), the address check at
every hop, safer page reading (whitespace, "wants more", sentences a page's own style
hides), a bad email can't stop or freeze the check, nothing automatic from a reply whose
sender failed or (on Gmail) isn't vouched, warnings beside such replies, HTML-only
emails' links, "I've confirmed it myself". Honest cases 46 of 104 before, 91 now. Last
piece under way: a forged bounce (any `mailer-daemon@` naming the company's address) made
Autopilot write again to another address and restart the deadline; a bounce will count
only when it carries our Message-ID or reference. Then: merge, whole suite, third review
(attacker and ordinary use) with `RELAYS_ALLOWED` on; pressing stays off.

**App-like page changes built (`nav-052`, 82fdd24, 25 December; for 0.5.2, not merged,
not reviewed, not timed).** `static/app.js` fetches the whole page and swaps `<main>`,
the toolbar's left, the title and the sidebar's state; Back and forward come from a
`Map` in memory (20 pages; `history.state` holds only an id; nothing new on disk); the
page-change view transition and the fade-in are gone; `tests/test_navigation.py` (37
tests). The author's whole-suite run: only the reply-timing failure. It was built on
eafe2f8, BEFORE the busy fixes changed `app.js` (the waiting-form code): merging
`release-0.5.1` into it will conflict there and must be done by hand, then the busy
browser tests and the navigation tests run together. Timings: none yet. When the PC is
quiet and the window uncovered: `bash C:/Users/anish/projects/stealth-052-nav-timing.sh`
(10 rounds, before and after, idle and during a check; it writes `before.json` and
`after.json` in the session scratchpad named inside it: change `SP` if that folder has
gone). If "during a check" misses 200 ms, start the fetch on pointer-down. Then the three
fresh agents (normal user, designer, speed reviewer), two rounds at most.

**Fresh review of the query reduction (25 December, at eafe2f8): one fault, fixed.** The
Dashboard could show "Nothing has happened yet" or too few lines when a check opened
cases between two of the page's reads (`newest.steps`); fixed in 333501e on `speed-052`,
with the reviewer's tests kept (`tests/test_snapshot_checks.py`,
`tests/test_snapshot_random.py`) and the memo no longer remembering anything read inside
an open write. The reviewer compared 3,198 pages on 12 odd profiles (same, except that
221 pages that were a 500 with a missing reply file now open) and found no stale data.
Still to do there: add the routes the growth test doesn't visit to
`tools/page_timer.py:pages` (`/details/follow-up`, `/scan/{id}`, `/companies/add/{id}`,
`/recovery/{id}`, `/forms/{id}`, the setup steps, `/settings/mailbox`, company pages in
every status); a company page with a missing reply file is still a 500
(`views.latest_reply`), as in 0.5.0. Plan: once the link and busy fix rounds are merged
into `release-0.5.1`, merge that into `speed-052`, rerun the growth and page comparisons,
and put the query reduction into 0.5.1 if it is clean; page changes (`nav-052`) are 0.5.2.

**Small queue items.** 31 done (c1d9005: the daily summary calls only letters the person
approved "approved"). 25 is in round two of the link fixes. 30 (a reply that arrives for
a case already at "Ready for the ICO" isn't shown under Needs you) is NOT quick: it needs
a per-case history read in `tasks.py`, which two other branches are changing. Left for
0.5.2, with the bulk reads.

**Query reduction built (42c9560 on `speed-052`, 25 December; not merged).** Every page
now asks a fixed 18 to 29 questions of the database whatever the number of companies
(Data brokers 1090 to 19 at 150 companies, Dashboard 816 to 29); I re-measured the counts
at 50 companies and ran `tests/test_query_growth.py` (in the normal suite now, about 30
seconds). How: bulk loaders in the engine beside the one-case functions, and one
per-request `stealth_app/snapshot.py` shared by the page and the sidebar count; `changing`
and `start_job` use the new `dashboard.opened_afresh`. 1,625 pages compared byte for byte
with the old code at 150 companies: no differences (`tools/page_saver.py`). **When merging
with `busy-051`: its new `saving` and `the_profile` must call `opened_afresh`, not
`opened`**, or a save could act on remembered data; git will not flag one of them. Still
grows only with `flow.AVAILABLE` or `tasks.LINK_BUTTON` patched on (`events.for_case` in
`tasks.py`): load those in bulk before either is switched on. No timings yet: the machine
has been busy; run `tools/page_timer.py <profile> --out <file>` when it is quiet. Needs a
fresh review before it is merged. Then: the page-change work (item 7 of the plan in the
worker's report: fetch and swap `main`, snapshots for Back in memory only; and the
250 ms of lost clicks from `::view-transition-group(root)`).

**Speed groundwork done (e43c956 on `speed-052`).** `tools/big_profile.py`,
`tools/page_timer.py`, `tests/test_query_growth.py`; counts checked at 50 companies. The
query reduction is being built on the same branch (read paths only, pages byte for byte
the same). Page-change work in `app.js` waits for `busy-051` to be merged.

**In progress (background workers on the laptop; Claude, as Codex is out until 27 Dec).**

| Worktree | Branch | For |
|----------|--------|-----|
| `stealth-051-links` | `links-051` | The link fixes above |
| `stealth-051-forms` | `forms-051` | The form fixes above (the gate first) |
| `stealth-051-busy` | `busy-051` | Part 2: no "Stealth is busy" page |
| `stealth-052-speed` | `speed-052` | Speed groundwork: `tools/big_profile.py`, `tools/page_timer.py`, findings, plan (no `src/` changes yet) |
| `stealth-051-survey` | detached | `tools/forms_survey.py`: opens real form pages only |

**Next steps, in order.** (1) Read each worker's diff, run its tests and the linters;
(2) merge links, busy and forms into `release-0.5.1`, resolving `processor.py`,
`tasks.py`, `flow.py` overlaps by hand; (3) two fresh reviewers again on the merged
result (one as attacker); fix and repeat once; (4) flip only the switches that passed:
`verify.RELAYS_ALLOWED`, `verify.PRESS_ALLOWED`, `flow.AVAILABLE`; rewrite
`tests/test_held_back.py`, the Settings text and CLAUDE.md's held-back section to match;
(5) version 0.5.1 (`pyproject.toml`, `src/stealth/__init__.py`, `site/index.html`),
`packaging/release-notes.md`; (6) whole suite, ruff, format, mypy; push the branch, draft
pull request, wait for Windows, Linux and `upgrade`; read the `upgrade-check` artifact;
(7) merge, tag `v0.5.1`, check the draft release's installer, checksums and signature,
publish; (8) speed work for 0.5.2 from `speed-052`.

## 0.5.0 is live: 24 December 2026

**What happened.** #44 was merged into `main` (merge commit e246cdb, the tree of fe18e0d),
tagged `v0.5.0`, built by GitHub and published on 24 December 2026 at 02:14 UTC, on the
maintainer's instruction of that night. #37 to #42 are closed as included; #43 was 0.4.1.

**What was checked before publishing.**

- Windows and Linux green on the pull request, on `main` and on the tag.
- The update from 0.4.1 with the real installers (the `upgrade` job) passed on all four
  runs with the same result each time. First day, mail servers on the test machine only:
  - Three months of history: 0.4.1 sent 5 emails, 0.5.0 sent 4. Both sent one formal
    complaint that was due and one new request after a "deleted" reply. Only 0.4.1 sent a
    second formal complaint to a company late again after its first (0.5.0 made it "Ready
    for the ICO") and new requests to two companies whose replies only stopped marketing
    (0.5.0 leaves those replies for the person). Only 0.5.0 sent a first request to two
    web-form companies whose own websites show a privacy address ("email first"; the
    release notes say to expect it). The other three web-form companies stayed by hand.
  - One month of history: both sent the same 28 first formal complaints, due that day;
    0.5.0 also sent the same two "email first" requests.
  - The reply with a HubSpot link was not opened or looked up and is under Needs you as
    "Read the reply". No form was touched. No button under Needs you leaves the app.
  - The report and every email: the `upgrade-check` artifact of run 51483044553 (kept 30
    days).
- The release's files, with 0.4.1's own code and update key: the signature on `SHA256SUMS`
  is accepted, the Windows installer (60,753,402 bytes, sha256
  `4dba7c7a388dc97ec44b95622265f6f43d6bae05855e72590e0acaf48f2e4eff`) and the Linux archive
  match it, a changed list and a changed installer are refused, and `gh attestation verify`
  passes. The published installer is byte for byte the one the update check installed.
- After publishing: 0.4.1's `updates.check` says "Stealth 0.5.0 is available" and its
  `app_update.download` fetches and accepts the public installer; the website says 0.5.0;
  `releases/latest` is v0.5.0.

**Decisions made without the maintainer (asked to, 24 December):**

1. `tests/test_backup.py::test_a_backup_is_encrypted_and_restores_everything` failed once
   and then passed 25 times (20 alone, 5 with its file): left for 0.5.1 (queue 27).
2. One Windows browser test of web forms failed in one of GitHub's two runs of the same
   commit and passed in the other; the job was run again and passed. Treated as a flake in
   the held-back feature's test (queue 28), not as a reason to hold the release.
3. A Mac test failed on `main` (queue 29). Mac stays optional, as agreed.
4. The "Open the link" button was switched off for everyone after failing two reviews,
   rather than patched a third time (queue 24).
5. A disguised link on a company's page, an older fault found by the last review, was fixed
   in 0.5.0 rather than left for 0.5.1.
6. The loop's merged branches and worktrees were removed (list below). Branches not fully
   in `main` were left alone.
7. This update is a draft pull request (`handoff-0.5.0`), not a push to `main`.

**Tidied.** Remote and local branches removed, all fully inside `main`:
`release-candidate`, `multiple-emails`, `needs-you`, `polish`, `loop/reply-reading`,
`loop/no-duplicate-complaint`, `loop/status-consistency`, `loop/installer-test`,
`loop/recover-guard`. Their worktrees under `%USERPROFILE%\Desktop\Stealth-wt` are gone
too. Left alone: `loop/recovery-rotate` (0.4.1, merged as #43) and the older branches.

**Next steps as they were on 24 December, before the maintainer's new instruction (see the top).**

1. **Nothing until 27 December 2026 or the maintainer's feedback.**
2. On 27 December, once `py -3 "%USERPROFILE%\.ai-team\ai_team.py" status` shows Codex as
   eligible (its limit resets at 00:38 UTC), without waiting for the maintainer:
   a. From a fresh worktree of `main`, with `AI_TEAM_WORKER=1` set, have Codex review
      everything that went out in 0.5.0: `git diff v0.4.1 v0.5.0` (a complete brief:
      read-only, made-up data only, no real profile, no sending, findings with file and
      line).
   b. Have Codex do the second safety review of `src/stealth/inbox/verify.py`,
      `src/stealth/forms/` and the link button (`stealth_app/tasks.py`, queue 24).
   c. Check every finding against the code. Fix what is real, with a failing test first and
      a review of each fix, on a branch for 0.5.1. Switch a held-back feature on only if
      both reviews pass it. In `.github/workflows/ci.yml`, move the `upgrade` job on to
      `FROM_VERSION: "0.5.0"` with `FROM_SHA256` as above, so 0.5.1 is tested against 0.5.0.
   d. Open a draft pull request for 0.5.1 and tell the maintainer. **Do not merge or
      release until the maintainer says yes.**

## Releasing 0.5.0: 23 December 2026, night (how it was done)

**The maintainer's instruction, in order.** (1) Keep two things off for everyone until Codex
and the second safety review have passed them: submitting web forms, and following
confirmation links that go through another site; say so honestly in the release notes. (2) A
last fresh review of the reply-rule fix and of the update from 0.4.1. (3) Close #37 to #43 as
included in #44. (4) Merge when Windows and Linux are green (Mac optional), tag, let GitHub
build the draft, check the installer, checksums and signature. (5) Test the real installer
updating a made-up 0.4.1 profile, Autopilot on, fake mail server, and read what it would send
on its first day. (6) If all that passes, publish; check the public download and that 0.4.1
sees 0.5.0. If anything fails, stop and tell the maintainer. On 27 December Codex still
reviews everything that went out, with the second safety review; fixes and the two held-back
features go in 0.5.1. Still no push to `sync/wip`.

**Held back in code, for everyone** (`tests/test_held_back.py` proves what ships):

| What | Switch | Before this | Now |
|------|--------|-------------|-----|
| Filling in and sending web forms | `forms.flow.AVAILABLE = False` | Off by default, but Settings could switch "show me first" on | Reads as off whatever is stored; Settings refuses anything but Off and says why; no form window is ever opened; each form company is a by-hand task under Needs you |
| Links through another site (HubSpot and the like) | `inbox.verify.RELAYS_ALLOWED = False` | On for everyone with Autopilot | Stopped before anything is looked up or fetched |
| Pressing a confirm button on a page | `inbox.verify.PRESS_ALLOWED = False` | On for everyone with Autopilot | The page is read, nothing is sent to it |

The features' own tests still run, with the `held_back_features_on` fixture. A plain link on
the company's own site is still opened by Autopilot, as in 0.4.1.

**No link from an email is on a button (`stealth_app.tasks.LINK_BUTTON = False`).** Needs
you had an "Open the link" quick click for a confirmation link Autopilot left. A fresh
reviewer showed it could carry a forged email's link: in the release candidate as it stood,
when the forged email arrived while a company's real reply was waiting to be read. Two
attempts to limit the button to links that had passed every check each failed review (the
second on two unusual routes: a forged email dated in the future followed by a rebuild, and
Stealth stopping at one exact moment), so the button is switched off for everyone, as a
fourth held-back thing. A held-back link now shows as the company's reply to read
("... they want you to click a link to confirm ... Read it and say what happened"), and
the person decides. `verify.Result.held` still records, on the case's history, that a link
passed every check and was left only because of the hold-back; nothing shown depends on it.
The button's own tests switch it on with the `link_button_on` fixture in
`tests/test_tasks.py`.

**A disguised link on a company's page, found by the last review and fixed.** The "Their
form:" link on a company's page (`views.suggestion`) took any HTTPS address whose host
Python read as the company's. `https://elsewhere.test\@company.example/` reads that way and
a browser opens elsewhere.test, so a forged email could put a live link to another site on
the page. The same in 0.4.1. It now uses the inbox's own test, `verify.safe_url`: plain
HTTPS, the company's own name, no sign-in part, odd port or backslash.

**Found by the fresh review of the update, and fixed:** `reach.due` did not check the tier,
so an optional (extended) web-form company left waiting by 0.4.1 would have been emailed by
0.5.0's first check. Now core only.

**The update check with real installers** is `packaging/upgrade_check/` and the `upgrade` job
in `.github/workflows/ci.yml`; the `release` job waits for it. It installs the published
0.4.1 on GitHub's Windows machine, makes two made-up people with 0.4.1's own code (three
months and one month of history, Autopilot on), spends the same first day once with 0.4.1 and
once with the new installer over a copy, with mail servers on the machine itself, and
`compare.py` fails the build on harm. The report and every email are in the run's
`upgrade-check` artifact. **When a version is released, move `FROM_VERSION` and `FROM_SHA256`
in that job on to it.** To try the scripts without installers: `tick.py`, with
`STEALTH_HOME` and `UPGRADE_CHECK_SECRETS` pointing at throwaway places.

**Reviews (fresh Claude reviewers; Codex is out until 27 December):** reply rule (a4e401d):
ready. Update from 0.4.1: not ready for the tier fault above, now fixed. Hold-back: the lock
is sound (broken twelve ways in a copy, nothing leaked); the link button failed two reviews
and was switched off, as above. Last review of the hold-back: the four locks hold, not ready
for the disguised link on a company's page, now fixed; the review of that fix: ready.

**For 0.5.1 (after Codex's review and the second safety review):** switch the four flags on
only if the reviews pass them; queue items 20 to 31 below.

## Where things stood: 23 December 2026, late (before the release decision)

**Stopped, waiting for 27 December or for the maintainer.** Nothing is merged, tagged or
released. Do not merge, tag, release or send anything without the maintainer saying so. Do not
push to `sync/wip` (the maintainer said no on 23 December). Start no other new work: anything
new goes in the queue below.

**The 0.5.0 installer to try** is from GitHub's run 51449130712 on 26e3a9d (artifact
`stealth-Windows`, a zip holding `Stealth-0.5.0-windows-setup.exe`):
https://github.com/Anish25012/stealth/actions/runs/51449130712/artifacts/17711379537
That run: Windows 2,651 passed, 1 skipped; Linux 2,645 passed, 7 skipped; none failed. The
installer was scanned with Defender, refused the pretend run as administrator, installed,
smoke-tested, uninstalled and installed again while locked. GitHub's Windows machine has
elevation type 1. The run shows as failed only because the Mac job is cancelled (no Mac
runner). On the desktop the whole suite at 354d52e had 3 failures, the antivirus-only
`test_loopback_tls` cases. Artifacts expire after 90 days. This paragraph is in a commit
that is not pushed, so that the installer above stays the one built from the branch's tip;
it goes up with the next push.

A wake-up was set in the Claude session of 23 December for 27 December 00:53, to start step
1 below. It only fires if that session is still open; otherwise start step 1 by hand.

**The in-app updater has had its first real test.** On the desktop the maintainer went from
0.4.0 to 0.4.1 with "Install now", with the antivirus running, and Settings then said 0.4.1.
If the message is missed, the update is still offered in Settings.

**The maintainer's decisions on the release candidate (#44), 23 December**

1. No 0.5.0 until Codex's review and the second safety review of links and forms are done
   (from 27 December). The maintainer tests it on the desktop with the demo. The laptop stays
   on released versions.
2. Keep showing more replies when Stealth is unsure.
3. Keep chasing "you only stopped marketing" answers, but not "we do not have anything else
   about you": if it isn't clear, ask instead of chasing. **Done** (below).
4. Never a second formal complaint in a round, as its own reviewed change. **Done.**
5. Fix the lost spare key. **Done.**
6. Clear antivirus messages on the update and website paths, naming BT as well as Norton.
   **Done.**
7. The installer run as administrator: stop it, and say how to install on the download page.
   **Done.**

**What was added to `release-candidate` for those decisions.** Each has a test that failed
first and a review by a fresh Claude reviewer that took no part in it (Codex was out):

| Change | What it does | Review |
|--------|--------------|--------|
| One copy of Stealth | A lock file (`agent.lock` in the data folder) held for as long as the tray program runs. Opening Stealth several times while the first is slow to appear no longer starts several copies, which an update or uninstall could not close. `--quit` waits for a copy that is still starting and asks again until it has gone. | Two rounds, ready |
| Antivirus messages | Update check, update download and the website reader say "Your antivirus (Norton, or BT Cyber Threat Protect) is blocking Stealth's connection to ..." when the certificate is signed by an unknown signer and the antivirus's name is on it. A site's own bad certificate is not put down to the antivirus. Certificate checks are exactly as before. | Two rounds, ready |
| Installer as administrator | `packaging/installer.iss` refuses to install when started with "Run as administrator" (elevation type 2), and says why. The build checks the refusal installs nothing. The download page, README, install guide and release notes say how to install. | One round, ready; wording fixed |
| "Nothing else about you" | `classifier.WHAT_THEY_HAVE`: beside a marketing-only answer, a statement of what the company has ("we have nothing else", "that is all we had", "we still have your orders") stops the chase and the reply waits for the person. 50 such statements and 92 everyday replies are tested, one each way. | Five rounds. The first four said not ready; the last asked for nine statements to be read again and tried the fix itself. That fix is in as written (a4e401d) and was not reviewed again. A wrong stop only asks the person. |
| One complaint a round | `engine.send_complaint` refuses when this round's complaint has gone (`Case.complained`); the round's complaint is taken before the email is sent, in one step only one sender can win; a case that is late again, or was left "refused", becomes "Ready for the ICO" once the complaint has had its time (`cycle._complaint_has_had_its_time`). The regulator draft can be written for a case with no deadline (ID asked for, then refused): two templates leave out "The response was due by" when there is no date, and are word for word as before when there is one. | Four rounds. The last asked for one wording ("ID or more details") and said that alone needs no further review; done in 1c32c00. |
| Database away | `store._must_be_there`: opening a profile, changing its recovery code, `stealth recover` and putting a backup back all stop while `stealth.db` is missing or empty. Nothing is made or tidied. The People page says where to put the file back. | Two rounds, ready |

**Not tried, and worth a look when there is a chance**
- The installer's refusal with a really elevated run (only the pretend switch
  `/PRETENDRUNASADMIN=1` was run, with a dummy installer under another id). Whether Windows
  Sandbox counts as "Run as administrator". Which elevation type GitHub's Windows machine has:
  the build's install step prints it ("Elevation type of this process").
- A copy installed as administrator by an earlier version stays marked: installing over it or
  updating does not clear the mark. It has to be uninstalled once (Windows asks for
  permission) and installed again. The install guide says so.

**The antivirus and real connections (this replaces what the older section said).** With the
maintainer's yes, a connection check with no sign-in and nothing sent was made from the
desktop, with Stealth's own certificate settings:
- **Accepted** (certificate re-signed by "Norton Web/Mail Shield Root", which Windows trusts):
  smtp.gmail.com:587, Google's sign-in hosts, smtp.mail.me.com:587, api.github.com, github.com
  and the release download host. So sending on port 587, Sign in with Google, and the update
  check and download work with this antivirus.
- **Refused** (certificate from "Norton Web/Mail Shield Untrusted Root"): imap.gmail.com:993,
  imap.mail.me.com:993, imap.mail.yahoo.com:993 and smtp.mail.yahoo.com:465. So **reading
  replies with an app password is blocked** for Gmail, iCloud and Yahoo while the antivirus's
  email scanning is on, and so is Yahoo sending on 465. Stealth stops safely and names the
  antivirus. `docs/antivirus.md` gives the ways out: Sign in with Google for Gmail, or turn off
  the antivirus's email scanning. An earlier report to the maintainer said people with this
  antivirus should not be affected. That was wrong for reading mail, and has been corrected.

**"Access is denied" from the installer on the desktop.** The antivirus's own log shows it
held the installer's temporary copy the first time it ran (a new, unsigned program), and let
it go a minute or two later. Nothing was changed in the antivirus. Waiting a minute and
opening the installer again from Downloads works. Other people with this antivirus will see
the same on the first run of each new version until the installer is code-signed. The
half-removed install found on the desktop came from several copies of Stealth running at once
(fixed above) and an install made as administrator (stopped above). 30 of the 35 leftover
`%TEMP%\stealth-tests-*` folders could not be deleted (the antivirus holds them) and were left.

### Next steps, in this order

1. **On 27 December 2026, once `py -3 "%USERPROFILE%\.ai-team\ai_team.py" status` shows
   Codex as eligible** (its limit resets at 00:38 UTC), without waiting for the maintainer:
   a. From the `rc` worktree, with `AI_TEAM_WORKER=1` set, run `codex review` on the release
      candidate against `main` (a complete brief: read-only, made-up data only, no real
      profile, no sending, findings with file and line).
   b. Have Codex do the second safety review of `src/stealth/inbox/verify.py` and
      `src/stealth/forms/` that #38 asks for.
   c. Check every finding against the code. Fix what is real, with a failing test first, and
      have each fix reviewed. Rerun the whole suite, `ruff check .`, `ruff format --check .`
      and `mypy`. Push `release-candidate` and let GitHub build the installer.
   d. Tell the maintainer it is ready to release, with the installer link. **Do not merge or
      release until the maintainer says yes.**
2. If the maintainer sends feedback before then, act on it; everything goes into #44, each fix
   with a test and a fresh review.
3. If the maintainer says to release: merge the release candidate (or #37, #38, #40, then #42,
   #39, #41), tag from `main`; the release job makes a DRAFT release.

### Queue (not started; none may be started without the maintainer)

1. A recovery-code box in the app for a profile whose key is lost (only the command line can
   do it, and the installed app has no command line).
2. Remember a send that failed or may have gone (#39's A4). This covers the one way a second
   formal complaint could still go: the mail server accepts it just as the line drops, the
   send is reported as failed, and it is sent again at the next check.
3. File a reply only when every sentence is known to be harmless (a list of bad wordings can't
   be complete). The same holds for "what they have" beside a marketing-only answer: rarer
   wordings ("we have invoices from 2022", "everything else stays as it is") are still chased.
4. Reading again never re-finds an ask after an earlier reread or an extension moved the case.
5. The general error page says "Nothing was sent", which can be untrue after a form was sent.
6. A read-only `recovery.lock` makes `stealth recover` fail with a raw error.
7. Requests from another address (`cycle._extra_mail`) go before the automatic answers, so one
   can take an answer's last place on its last day.
8. A phone number added later still goes in the relationship, ID and "details" answers
   (`senders.message_for`); only the "number with its country code" answer is limited.
9. A case that `reread` settles gets no `auto_settled` event.
10. `delete` neither takes nor checks `recovery.lock`: safe on Windows, not shown safe on
    Linux or macOS.
11. A repeated question is still filed when only the subject, an attachment or text below the
    quoted letter is new.
12. "We have removed your details from our mailing list" is recorded as deleted (`ERASED`
    matches "removed your details"; older than #41).
13. No test starts a file from inside the private `updates` folder. A real update covers it,
    and the maintainer's own update on 23 December did.
14. Antivirus messages still to do: the breach check and the safety lists say "check your
    internet connection"; mail with STARTTLS gives the general message; the website reader
    looks only at the first address of a host; after a redirect the update paths name the
    first GitHub host.
15. The daily check stops at the first person whose profile won't open, so people listed
    after them get no check that day (`scheduler._check`; older than this work).
16. People page, key lost as well as the database: an empty database file is still called
    "information still on this computer", and with the file missing and no letters the Delete
    sheet gives no warning that the recovery file goes too. Needs two faults at once.
17. A complaint whose copy could not be kept is missing from the regulator draft's timeline;
    Stealth killed between taking the round's complaint and sending it leaves a complaint
    recorded that did not go. Both need Stealth to stop within the same second.
18. `tests/test_forms_flow.py::test_robot_markers[cf-turnstile]` failed once in a whole-suite
    run on the desktop while reviewers were running, and passes alone. Watch it.
19. Regulator draft, refused, then complained to, then given more time, then late again:
    "the organisation refused" wins over the more-time wording, so the "due by" date reads
    later than the complaint with no word of why (`engine._was_refused`; older than this work).
    `_was_refused` and the draft's "asked for ID" also look at every round, so a refusal in
    an earlier round can colour a later round's draft.
20. A confirmation link for a company still at "web form to fill in" is kept on the company's
    page but not mentioned under Needs you: the form task stays as it is (`tasks._for_row`).
    The release notes say so.
21. Reply rule, from its last review: some marketing-only replies now stop and ask ("There are
    no more emails coming your way", "We have nothing more to send you"; "Hi all" followed by
    "We have removed you" reads as "all we have"), and some statements of what a company
    holds are still chased ("We have your name and address").
22. Stealth killed between sending a complaint or repeat and recording it sends it again at
    the next check (same in 0.4.1; a tiny window). Two programs checking at once can double
    first letters and repeats (not complaints).
23. Two programs opening a profile for the first time after an update, at the same moment:
    one fails with "table email_check already exists" and opens fine afterwards. No data lost.
24. The "Open the link" button (`tasks.LINK_BUTTON`): before it is switched on, tie the link
    shown to the exact email whose link passed every check (record that email's message id
    on the `verify_skipped` event and require it to be the latest reading), cover a forged
    email dated in the future followed by a rebuild, and Stealth stopping between storing a
    reply and recording it. `_link_left` also works the link out with the company's main
    domain only, where the inbox used every domain of the company.
25. "Their form:" on a company's page (`views.suggestion`): a link written with `&amp;` in
    the reply's text is offered with the `&amp;` kept, so its query is damaged (right site,
    same in 0.4.1). Unescape, then check and show the unescaped address.
26. The same link, for a company you added yourself whose contact address is on a shared
    mail provider: a page on that provider's own subdomain would count as the company's
    site (`verify._SHARED` lists web hosts, not mail providers). No company on the built-in
    list is affected. Same in 0.4.1.
27. `tests/test_backup.py::test_a_backup_is_encrypted_and_restores_everything` failed once in
    a whole-suite run on the desktop (24 December) and passed 28 times after. It asserts
    that `PK` is nowhere in bytes 60 to 200 of the backup, which are part of the header and
    its random values, so it can fail by chance. Not touched by this work. Make the check
    exact (look at the encrypted part only) without weakening what it proves.
28. `tests/test_forms_flow.py::test_robot_check_after_sending_is_not_a_receipt` failed once on
    GitHub's Windows machine (run 51469557132, first attempt) with "The form has changed or
    the window has closed", and passed in the other run of the same commit, on the re-run and
    15 times on the desktop. With queue 18, the form tests that drive a real browser are not
    steady under load. Find out why before web forms are switched on.
29. `tests/test_polish.py::test_a_red_button_stays_red_under_the_pointer` fails on macOS
    (run 51482953652): the Mac browser gives the colour as `0.497068 0.161255 0.0739857`,
    which the test can't read. A test fault; Mac is optional.
30. Seen in the update check, not looked into: a reply that arrives for a company already at
    "Ready for the ICO" is counted as a new reply to read, but Needs you still shows only
    "... didn't put it right. You can now complain to the ICO." Check that the person is
    shown the reply before they complain.
31. The daily check's summary calls "email first" requests "approved letters sent", though
    nobody approved them one by one. Wording only.

### For the maintainer

- **0.5.0 is out.** Try it on the desktop with the demo: the installed 0.4.1 offers it, or
  download it from the releases page. Double-click it; don't run it as administrator; if
  it says access is denied, wait a minute and try again. The laptop will be offered it too.
- **This file's update** is the draft pull request from `handoff-0.5.0`: merge it when read.
- **A letter template changed, for you to look at.** The draft for the regulator
  (`templates/uk/regulator.j2` and `templates/_shared/regulator_body.j2`) leaves out "The
  response was due by ..." when the case has no deadline, and then says "The organisation
  asked me for ID or more details, and then refused my request." With a deadline it is word
  for word as before (checked for all six countries' drafts). Stealth never sends this
  draft: the person does.
- Later, each as its own change if wanted: queue items 1, 2 and 3.

### Dropped; don't retry without the maintainer

- The "Open the link" button limited to links marked as held: failed review twice. Not
  to be switched on without the tie in queue 24 and a safety review.
- Ticking no answer when Stealth is unsure; whole-guard mutation runs.
- "A refused send doesn't use up the day's room" (#39): failed review twice.
- Narrow excuses for everyday footers in reply reading (a reason to get in touch first, "before
  we process ... we will check our records", offices shut for a holiday): failed review five
  times, the last with a hang. Those replies are shown.
- Single words as signs of "what they have" beside a marketing-only answer ("nothing",
  "anything", "yours", "the rest", "gone", "only", "just"): failed review twice. They fill
  everyday sign-offs, and those replies must still be chased.

## Earlier on 23 December 2026: the release candidate as first handed over

The section above is newer and wins wherever the two differ.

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
  website reader, safety lists).
  A real connection check was made later the same day: see the newer section above. Never
  loosen or switch off certificate checks to get round this.

The whole suite takes
7 to 17 minutes: run one at a time. pytest's summary line is often hidden: go by the exit code.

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
- (Fixed for 0.5.1.) The daily limit is now checked as each email is noted, so two copies of
  Stealth running at once can't share the day's last place.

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
