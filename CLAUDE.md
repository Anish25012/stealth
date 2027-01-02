# Stealth: notes for Claude Code

Stealth is a UK-first, local-only desktop app that sends data-removal requests (UK GDPR and others)
from the user's own email, tracks replies and follows up. Public MIT repo: Anish25012/stealth.
It's for the maintainer and their UK family and friends. No server, account or telemetry.

## Layout and stack

- `src/stealth`: the engine (all logic, no UI). SQLCipher database per profile, keys and mail
  sign-ins in the OS keychain via `keyring` (service `stealth-privacy`).
- `src/stealth_cli`: Typer command line (`stealth init`, `send`, `inbox`, `google`, ...).
- `src/stealth_app`: FastAPI + Jinja app on 127.0.0.1, shown in a pywebview window, with a tray.
- `packaging/`: PyInstaller spec, Inno Setup script, `build.py`. `site/`: the GitHub Pages site
  (home page and privacy policy, deployed by `.github/workflows/pages.yml`).
- Mail: Gmail via Google sign-in and the Gmail API (`mail/google_oauth.py`, `mail/gmail_api.py`),
  or SMTP/IMAP with an app password (`mail/smtp_imap.py`). Both implement `Transport`/`Mailbox`.

## Setting up a new computer

```
git clone https://github.com/Anish25012/stealth
cd stealth
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -e ".[app,dev]"
```

Then create `src/stealth/mail/google_secret.py` (git-ignored, never commit it):

```python
CLIENT_SECRET = "GOCSPX-..."  # noqa: S105
```

The secret is in Google Cloud › Google Auth Platform › Clients › "Stealth desktop", and in the
`GOOGLE_CLIENT_SECRET` Actions secret (write-only). Without it, Google sign-in is simply hidden.

## Checks (run before every commit)

```
pytest -W ignore            # ~7,400 tests, about an hour with -n 4; test_visual needs Edge or Chrome
ruff check .
ruff format --check .
mypy
```

CI (`.github/workflows/ci.yml`) runs these on Windows, macOS and Ubuntu, then builds installers.
A `v*` tag also makes a **draft** GitHub release; the maintainer publishes it by hand.

## Rules

- Work on a branch and open a pull request; don't push straight to `main` unless asked.
- Never commit personal data, `google_secret.py` or any key. `tests/test_repo.py` guards this
  and also fails on non-UTF-8 text files. On Windows, write files with `encoding="utf-8"`.
- Never ask for, print or handle the user's passwords. Read secrets from the keychain only inside
  scripts, never echo them.
- For commands on the real profile, use the clean worktree at
  `C:\Users\anish\projects\stealth-main-dryrun`; never the OneDrive copy.
- Real sends (`stealth send --live`) need the user's say-so and the right test address; use a
  separate `STEALTH_HOME` (for example `~/stealth-test`) for testing, never the real data folder.
- Tests must never reach real services: Google sign-in is off in tests unless a test fakes it
  (`tests/conftest.py`).
- Don't publish releases, change repo settings or contact anyone without asking.
- Write plain UK English in docs and UI text.

## Interface checklist (every change to the interface must pass)

- Works in light and dark, at 1024 x 640 and at 150% scaling, with no sideways scrolling.
- Everything works by keyboard, focus is always visible, and every control has a name a
  screen reader can read. Status is never shown by colour alone. Contrast meets WCAG AA.
- Motion: one quick style, most movement under 250 ms, nothing replays on every page visit,
  and reduced motion is respected. Moving between pages feels instant.
- A page never reloads itself: live pages change in place (`meta name="stealth-live"`),
  keeping scroll position, focus and open sections.
- No inline styles or scripts, no CDN, no web fonts; styles only in `static/app.css` with the
  existing tokens.
- Plain UK English: one short sentence says what to do; no jargon ("cycle", "classifier").
- No console errors, failed requests or CSP reports (`tests/test_visual.py`,
  `tests/test_motion.py`).
- For a thorough pass, run `/polish` (`.claude/skills/polish/SKILL.md`).

## Decisions already made (don't reopen)

- Broker tiers: a core list on by default; an extended list (mainly US) is opt-in and shares only
  name and email.
- Minimum details by company (`registry/details.py`): UK companies, marketing lists and public
  records get everything; non-UK contact scrapers and people search get name, email and phone;
  non-UK ad tech, location tracking and "other" get name and email. Letters keep the "don't add
  details you don't already hold" line.
- ICO complaint is ready 30 days after a formal complaint, or straight away after a refusal.
- People-search scan is assisted: the person runs the search, Stealth captures it.
- Autopilot (`stealth/autopilot.py`, setting `autopilot`): on for new profiles, off for profiles
  made before it (the app explains it once). On Autopilot the app's daily check sends first
  letters to core companies in daily batches within the limit, repeat requests, and complaints
  after a missed deadline or a refusal, logging each as an `autopilot` event ("Sent
  automatically"). It also opens "click to confirm your request" links, only under the rules in
  `inbox/verify.py` (see "Confirmation links" below); anything else goes to Needs you. Follow-ups (`followups.py`),
  once per round and only for proven replies: Article 12(6) pushback on ID requests that name no
  documents, the first letter's details on "more details", a chase on opt-out-only answers
  (deadline unchanged); and, in UK letters only, "an email request is valid" to a pointer at a
  web form (not people-search sites), "I know of no relationship; search everything" to "how
  do you know us?" (both deadline unchanged), and the phone number in +44 form when they ask
  for the country code and the first letter already had it. Complaints go only for real
  refusals: "we can only find people by a device ID" (`classifier.CANT_IDENTIFY`) has a status
  of its own from 0.5.4, `Status.CANT_FIND` ("Can't find you without a device ID"): listed under
  Optional, never "no data", never a repeat letter, a complaint or the ICO. It is recorded by
  itself only if every sentence is about that (`understood.only_by_device`). Cases recorded as
  "no data" before that change only at the person's word ("Correct it"). Phone numbers in letters are always international
  (`render.international`). A bounce counts by itself only if it carries our letter's Message-ID,
  or our reference while only one letter has ever gone to that address
  (`processor.Matcher.match_bounce`). Any other about the company's present address
  is one question under Needs you ("Yes, it bounced" / "No, ignore it", or `stealth bounce`),
  however many come; until it's answered, or a reply answers our letter, nothing goes to them and
  there is no "ready for the ICO" (`cases/waiting.unsure_bounce`). "No" stands until another
  letter goes. Even one that carries our letter's ID changes nothing, and is filed with the reason
  (`processor._changes_nothing`), if they have answered since that letter went, if it names only
  other addresses than ours as failed (privacy@ can stand for several people), or if it's about an
  earlier letter. An answer to our letter after a bounce means it arrived:
  the case goes on from there with its old deadline, and a letter lined up for a new address is
  called off (`processor._arrived_after_all`; not for an out-of-office one, or one that failed its
  sender checks). Bounces (`addresses.py`): Autopilot reads the company's own site
  once per bounced address and writes again only to an address passing the four checks below;
  a "we're a processor" reply that names exactly one other company's address gets that company
  written to as a company the person added (same checks, name and email only), and the first
  case is held nothing. `stealth reread [--live]` re-reads stored replies with newer rules.
  `autopilot_from` holds first letters and repeats until a date.
  Companies the person adds (`custom/autosend.py`, issue #11) are written to straight away only if
  all four checks pass (own privacy/contact page; the company's or a known parent's domain; a
  privacy contact; not on PhishTank/OpenPhish, checked locally), with name and email only
  (`engine._details`); otherwise they wait under Needs you with the reason. A sales or press
  address is never the privacy contact, and "Data Protection Officer" counts only in the
  address's own sentence. Still the person's: ID documents, web forms/CAPTCHAs, deleting old accounts
  not marked Delete, replies Stealth can't read confidently, ICO complaints, extended-tier letters.
- Nothing is sent while setup is unfinished (setting `setting_up`): the daily check and "Check
  now" say "Setup is not finished". With Autopilot on, automatic first letters start the day
  after setup (`autopilot_from`), and the last setup page says so.
- A page acts only on what it showed. A form carries what it is about (`responses.question`,
  `about`) and a token bound to the person it was made for (`State.token_for`); the server
  refuses one that is out of date or another person's (`dashboard.out_of_date`), and says so.
  Ticks are named for their own company, so Back can't move one to the next row.
- With Autopilot off, approve-before-send applies in the desktop app; the CLI's
  `send --live --yes` counts as approval. Complaints wait too (Needs you, or
  `stealth complain <id>`), unless "Send complaints automatically" (`auto_complaints`) is on.
- A tick taken off a letter on the approve page is kept (setting `held_back`, saved by
  `POST /approve/hold`) until the person puts it back. Nothing approves a held letter
  (`engine.approve`): not the button, the command line or Autopilot. Only the tick itself
  lets it go. A new letter to a company always starts ticked (`state._not_held`).
- Switching Autopilot off stops whatever is being sent at that moment, emails the person
  approved included: those stay approved, go from the next check within the daily limit, and the
  page says how many wait
  (`dashboard.set_autopilot`, `OffSwitch.stop_work`). Every email gets one last look
  (`Watch.carry_on`) after it is noted and before it is handed over, and "stopped" is said only
  when nothing is on its way.
- An email that may have gone keeps its question, its place in the day's limit and its text
  until the person answers ("It went" files the copy as of when it was sent). Nothing more of any
  kind is handed over in that check (`Watch.in_doubt`), and the daily check looks again in half an
  hour, so a line that keeps dropping asks about one more company each time. An answer names the
  email it is about. An email that carries that email's own Message-ID shows that it went, unless
  its sender checks failed; one that only quotes the reference shows it only if it counts by
  itself (`sender.Origin.shows_it_arrived`). "It went" then reads what has come from that company
  since as a daily check would (`unsure.it_went`), and stored mail read again goes by the daily
  check's own bounce rule (`processor.bounce_decision`).
- macOS is untested and its window smoke check may fail (issue #1). Don't fix unless asked.
- Other countries (EU/EEA, Switzerland, California, Canada, Australia) get lighter, clearly
  labelled letters. Quebec isn't covered.
- Outlook/Hotmail aren't supported (Microsoft dropped app passwords). Gmail uses Google sign-in,
  with only the `gmail.send` and `gmail.readonly` scopes, plus the optional `drive.appdata` scope
  for backups (unticking it only turns backups off), as an unverified app under Google's
  personal-use (<100 users) exemption.
- Backups (`stealth/backup.py`, setting `backup_drive`): weekly from the app's scheduler, on
  Google sign-in only, to Drive's hidden app folder; the whole profile folder zipped and sealed
  with AES-GCM under a key derived from the database key, with `key.wrapped` in the header, so
  only the recovery code opens it. Newest five kept. Refresh tokens are never in a backup.
  `stealth recovery rotate` re-keys the database (SQLCipher rekey), wraps the new key under a new
  code, and replaces the Drive backups, so a leaked code opens nothing.
- Rebuild from Gmail (`stealth/rebuild.py`, `stealth rebuild [--live]`): recreates cases from
  sent letters' `[Ref STL-...]`, replaying letters and replies in date order with the clock set
  to each one's time. The dry run replays into a throwaway profile. A live rebuild pauses
  Autopilot. Letters to companies not in the broker list are listed, never guessed. Only an email
  Gmail itself labels SENT is a letter of ours (`IncomingMail.sent`): a "From" line can be forged.
- In-app updates (`stealth_app/app_update.py`): checked at launch and daily, installed only after
  "Install now", Windows installed copies only. The installer comes from GitHub only, must match
  `SHA256SUMS`, and `SHA256SUMS` must be signed with the update key (`SHA256SUMS.sig`, made by
  `tools/sign_checksums.py` in the release job). The installer opens as a normal window, never
  silently. Releases before 0.3.5 have no signature, so they can't be installed this way.
- Signing keys (`registry/signing.py`, `docs/installing.md`): one for updates, one for the broker
  list, each a secret in its own GitHub environment with no other copy. Signing jobs install only
  hash-pinned packages. From 0.3.5 the app reads `brokers-2.json`; `brokers.json` stays frozen for
  older copies, which trust the retired first key. Never print, copy or back up a private key.
- Several email addresses (`stealth/emails.py`, "Your details" at `/details`): every address in
  the person's details goes in letters, verified or not; verifying sends a short code from the
  sending mailbox. A newly added address is offered as one short follow-up (`extra_email.j2`) to
  companies with an open request that weren't told, only for the pairs the person ticks, within
  the daily limit, never twice: a send that fails partway is left "may have gone" and repeated
  only if the person says so. The sending mailbox is a separate thing (`/settings/mailbox`).
  Microsoft sign-in isn't built (`docs/mail-sign-in-research.md`).
- Needs you is a to-do list (`stealth_app/tasks.py`): one sentence, a time and one button per
  item, in "Quick clicks", "Needs a decision" and "Optional" (not counted in the sidebar), with
  a one-by-one mode and the detail behind "Why am I seeing this?".
- Replies settle a case by themselves only on clear, specific wording about that request, from
  a proven reply, and from 0.5.3 only when every sentence the company wrote is understood
  (`inbox/understood.py`, `inbox/names.py`, `inbox/words.txt`): a promise, a question, half an
  answer, hidden text or a line Stealth can't make out leaves it as one click under Needs you.
  The exact sentence, message and scores are kept (`auto_settled` event), and
  the company stays in the usual 60/90-day re-check. A "refused" reading is sure only if one
  sentence plainly refuses this request, as fact, and nothing in the reply says the data is gone
  or was never held (`classifier._plain_refusal`): talk of refusing ("no fee unless a request is
  manifestly unfounded") never sends a complaint. One rule says whether a complaint may go, for
  the page's button, its route and its job, the daily check and the CLI
  (`engine.why_no_complaint`). "We only searched the address you wrote
  from" (`classifier.SENDER_ONLY`) is never "held nothing": Stealth writes again from each
  other address whose mailbox the person connected for that (`stealth/senders.py`).
- Confirmation links (`inbox/verify.py`): any link, direct or through an email service, is opened
  only if all of this holds; anything else goes to Needs you, without a clickable link.
  - The sender is vouched for (`inbox/sender.py`): the mailbox's own provider says DKIM or DMARC
    passed for the company's own domain, neither DMARC nor the company's own signature failed
    (forwarding breaks SPF, and a mailing service's signature is its own affair), and there is
    one From header, with one address, on that domain. Headers are read raw, once, by a strict tokenizer (`_clauses`): an
    encoded word, a backslash, a quote in a comment or anywhere but round a listed value of the
    right shape means "not confirmed". It's addressed, in its one To header, to one of the
    person's own addresses. Only the top Authentication-Results header counts, and only under that provider's
    name (`providers.authserv_ids`). Only Gmail's is known for certain, so with an iCloud, Yahoo
    or other mailbox no link is opened.
  - The email answers our letter (thread or reference), which alone proves nothing about who sent
    it. A confirmation email for a web form is always left for the person, whatever its age, until
    they say what they did (`verify.FORM_TIE_ALLOWED` is `False`: anyone can fill in the same form
    for them). There is no second try once the form is recorded.
  - Its own words are about a removal or data request, with nothing about an account, a
    newsletter, a payment, sharing, or cancelling, not even below a drawn quote line. No page
    on the company's site is opened whose host, path or query says it does something else, at
    any redirect.
  - One candidate link, every hop HTTPS and public with the checked address pinned, at most five
    redirects (an email service may pass it along inside itself, never to another service), the
    final page on the company's own domain, one visit. On shared hosts and mail providers
    (`sender.SHARED`, `PUBLIC_MAIL`) only the exact name listed is the company's own.
  - The page is confirmed only if a sentence in sight says so, plainly, about the request, with no
    "will", "if" or "once", and nothing on it, hidden parts included, refuses, asks for more
    (ID, a code, another email) or leaves a form or button (a site search and a cookie notice
    don't count). A sentence in another language counts against it, since Stealth can't tell what it
    says. "Received" or "submitted" counts only if nothing on the page mentions another
    email, link, call or step. A sentence that its own style or the page's `<style>` block hides confirms nothing; external style
    sheets and scripts aren't seen. When in doubt it isn't confirmed.
  - A button is pressed only on a page with one form, nothing in it but tokens, and a sentence that
    says it confirms the removal. Once pressed, every later message says so.
  - Each page of theirs is opened once for the whole profile: its address's SHA-256 is recorded
    just before the visit (`link_opening`), and the case waits under Needs you until it works.
    Links and tokens are never logged. "I've confirmed it myself" is offered only while such an
    email waits, and deals with that email only: the case goes back to what it was waiting for,
    or stays with the person if another reply waits (`cases/waiting.replies`). The deadline is
    unchanged, but no complaint goes or is offered until 14 days after the press, once in a round
    (`deadlines.MORE_TIME`, `cases.more_time_until`, `Case.reply_by`).
- Reading an email never stops or freezes the check (`inbox/parsing.py` has the limits). Every
  email is remembered once read (`unreadable_mail`: a fingerprint of the whole email, never the
  Message-ID its sender chose, and the mailbox's own name for it) and not downloaded again. The
  exception is one about no company: it is read again, after the new mail, whenever what it could
  be matched against changes (`Matcher.known_by`: the companies' references, domains and contact
  addresses). One that can't be read and says it's from a company is shown to the person, whatever its case is
  doing: one that comes after the company was settled is under Optional, until they open it
  (`cases/waiting.later_replies`). An acknowledgement then is only filed.
- An email dated before the present round's letter never settles or answers anything
  (`sender.Origin.earlier`): it may answer the round before.
- A mailbox is listed whole and read one email at a time, oldest first (over IMAP, the inbox and
  then the spam folder), at most 2,000 emails or ten minutes a check (`processor._to_read`). While
  any are left, or the sending mailbox, a spam folder or one email couldn't be read, no company can
  be said not to have answered: no chase, repeat, complaint, new address or "ready for the ICO"
  (`cycle._unheard`), and the summary says the rest is for next time. The mailbox of another
  address of theirs that won't open holds only the companies written to from that address.
- An email that can't be fetched or saved at three checks, on three different days, is set aside
  (`inbox/stuck.py`): it no longer counts as unread, and Needs you asks the person to look at it
  in their mailbox. If it may be from one company, that company is held until they have. When
  five or more fail and nothing else is read, the fault isn't in the emails, and none is counted.
- A receipt ("we've got your request") is filed without a word to the person only if every sentence
  in it, its subject and its hidden parts is known to be harmless (`understood.only_a_receipt`,
  from 0.5.4); anything else goes to Needs you. Before a missed deadline counts, and before any
  complaint, receipts filed by an older version are read again (`reread.check_filed`).
- "Suppressed" is still open, never deleted (`classifier.SUPPRESSED`): not recorded, not offered
  in one click. A case that Stealth settled on that word alone opens again
  (`reread.check_deleted`); what the person said stands.
- A reply that only stops marketing emails is never called a deletion, nor offered as one click
  (`responses.Reading.only_marketing`).
- What an email or a website says is turned into words only by `core/charsets.decoded`: the
  sender's word for which letters it uses can break a page or freeze it.
- One company's trouble never costs the others (`cases/fence.py`), nor one step's the next
  (`cycle._step`, and `_run` says what does rest on what). An email's own ID goes in our headers
  only through `mail.base.thread_under`. A website has 10 seconds a request, 30 a page and a
  minute in all, and whatever goes wrong with it counts as its one try.
- Replies from an unconfirmed sender wait for the person (`sender.Origin.counts`): when a check
  failed, or in a Gmail mailbox unless Gmail vouches for the sender, Stealth settles, answers and
  chases nothing by itself, and says so beside the reply. An acknowledgement is still filed,
  unless a check failed.
- An address in an email is shown for the person to use, as a link to a web form or as text to copy,
  only if that email is vouched for, addressed to the person and answers our letter, and the
  address is on the company's own website (`views.can_show`). Otherwise none is shown, and the page
  says to go to the company's website themselves. A contact form that emails out what a stranger
  typed is signed by the company too. An email that may not be theirs is quoted as "The email
  says", and Needs you says "Someone who says they're ...".
- Form-only companies: email first (`stealth/reach.py`: an address from the company's own
  privacy or contact page, read in that run, passing the four checks, source link kept; never
  guessed, and never for people-search sites); then the form. Bounced addresses follow the same
  rule (`addresses.py`).
- Web forms (`stealth/forms/`, setting `forms`: off, show, auto; `forms_off` per company): the
  company's official form, in a separate browser window with a throwaway profile, with only the
  minimum details allowed. "show" waits for the person's OK on a picture of the filled form;
  "auto" (offered only after three approvals, never switched on by Stealth) is locked off in
  code (`flow.AUTO_ALLOWED`) until a second safety review: see HANDOFF.md. A robot check
  is never touched: the person ticks it and sends. Never automatic: ID, photos, a signature,
  paying, creating an account, agreeing to marketing, ICO complaints.
- The form window's only way out is a gate Stealth owns (`forms/gate.py`): HTTPS only, to the
  company's own domains, at public addresses it looked up and pinned; the robot check's own
  hosts only while the page has one. It is open while the page loads, shut (every connection
  cut) from just before the first character is typed until "Send it", then open for one
  submission, whose fields must match what was in the form when the picture was taken
  (`window._submission`). With a robot check, the person is let through to it by a button
  (`flow.hand_over`), and the same one-submission rule holds. A loopback site is reachable only
  with `demo_origin`, which only the demo workspace passes (`tests/test_forms_gate.py`).
- A form that may have gone: `form_attempt` is recorded before the gate opens for sending. Until
  there is a clear receipt (`forms/receipt.py`), or Stealth knows that nothing left, the form
  "may have gone": it is never filled in or sent again by itself, and Needs you asks "It went" or
  "It didn't go". Only "It didn't go" (`form_unsent`) allows another try.
- **Held back since 0.5.0, for everyone:** filling in web forms at all (`flow.AVAILABLE`), links
  that go through another site (`verify.RELAYS_ALLOWED`), pressing a confirm button
  (`verify.PRESS_ALLOWED`) and, from 0.5.1, links in an email tied to the person only by a web
  form (`verify.FORM_TIE_ALLOWED`). The second safety review was done for 0.5.1 (fresh reviewers,
  one as an attacker, December 2026) and passed none of them, and the form reader could complete
  none of the main list's forms, so all four are still `False` in code and nothing in the app
  sets them; each case goes to Needs you instead. Their own tests switch them on with the
  `held_back_features_on` fixture; `tests/test_held_back.py` proves what ships. Don't switch one
  on without a review that passes it: the maintainer has what each failed on. For 0.5.3 the web
  forms were made safer (the gate, receipts, "may have gone") and reviewed a fourth time, and
  failed again, so `flow.AVAILABLE` is still `False`; a form kept on another company's site has
  a switch of its own, also `False` (`flow.OTHER_SITES_ALLOWED`).
  With them: the "Open the link" button under Needs you (`tasks.LINK_BUTTON`), which could
  offer a forged email's link. No link from an email goes on a button until that is redone.
- US-only people-search forms with no scan hit are "Unlikely to have you" (`relevance.py`):
  Optional, with "Do it anyway".
- Reports on a real profile (`tools/needs_report.py`, `tools/needs_dry_run.py`) blank the
  person's details with `stealth.core.redact.safe`, which refuses to write a leak. To read a
  real reply as it is, use the coordinator's `--sensitive` route.
- The mobile app is plan-only: ask before building.

## Where things stand

- Phases 1, 2 and 3 are done (Phase 3: breach monitoring, credit report reminders, Cifas
  tracking, recovery playbook, find my old accounts), and Autopilot (PRs #17 to #20).
  Backups to Google Drive and Rebuild from Gmail came in v0.3.2; v0.3.3 adds `stealth recovery
  rotate`, waiting out Gmail's rate limit, one case per company in a rebuild, and
  `forms --done --on`; v0.3.4 teaches Autopilot more reply types (above), new addresses after
  bounces, and the advertising-ID checklist step; v0.3.5 adds in-app updates with consent and a
  signing key each for updates and the broker list (both above); v0.4.0 is the redesign of
  the desktop app (navy and blue, a progress dashboard, Requests, Data brokers, Exposure and
  Reports; UI and read-only queries only, PR #34); v0.4.1 puts back a change of recovery code
  that stops half-way (PR #43). v0.3.4, v0.3.5, v0.4.0, v0.4.1 and v0.5.0 to v0.5.3 are published; v0.3.1 to
  v0.3.3 are still drafts; older drafts were deleted, their git tags kept. v0.5.0 (published
  24 December 2026, PR #44) has several emails and Your details, Needs you as a to-do list,
  stricter reply reading, no email sent twice, an all-or-nothing delete of a person and the
  polish pass, with web forms and relay links held back (above). v0.5.1 (published
  26 December 2026, PR #46) ends the "Stealth is busy" page (a change is saved in the gap between two
  emails, or waits on the same page), makes Autopilot off work at once, asks "Did this email
  go?" for any email in doubt, and tightens who an email is taken to be from, what a bounce
  may change and how a mailbox is read (above). Don't go back to 0.5.0 once 0.5.1 has run.
  v0.5.2 (published 26 December 2026, PR #48) is the speed work and nothing else: a fixed
  number of queries a page however many companies (`tests/test_query_growth.py`), and page
  changes in place (`static/app.js`: the sidebar stays, Back is instant). Speed is measured
  on the 150-company made-up profile (`tools/big_profile.py`, `tools/page_timer.py`), not
  the small demo. v0.5.3 (published 1 January 2027, PR #50) settles a request only when every
  sentence of a reply is understood, and sends nothing during setup. v0.5.4 mends three
  misread replies: receipts that ask for something, "suppressed", and "only by a device ID".
  Don't go back to 0.5.3 once 0.5.4 has run. Each release's notes are written in
  `packaging/release-notes.md` before tagging.
- Google sign-in works (tested end to end: send, reply detected, case settled).
  `https://anish25012.github.io/` is verified in Google Search Console. To finish: save the
  Branding page, publish the app (no verification), sign in again, then publish a release.
  For v0.3.2's backups: enable the Google Drive API and add the `drive.appdata` scope under Data
  Access (`docs/google-sign-in.md`).
- Not yet tried against the real services: HIBP breach checks. The Gmail sign-up scan has run
  on the maintainer's real inbox (183 companies found).
- The maintainer's real profile was lost in a factory reset (December 2026) and rebuilt from
  Gmail on 6 December 2026 (66 cases; recovery code rotated; open register and 192.com
  re-marked as of 24 Nov). Autopilot is off until the maintainer turns it back on. Older
  Stealth versions can't open a profile with settings they don't know, so don't go back below
  v0.3.2 once it has run.
- Next: Phase 4 is plan-only (ask before building).

## Quirks seen on the maintainer's Windows PC

- Python sometimes crashes at random (access violations) outside Stealth code: rerun first.
- Norton intercepts HTTPS and re-signs IMAP/SMTP-over-TLS; Stealth uses `truststore` (Windows'
  store). Norton's email scanning blocks IMAP port 993; Google sign-in avoids it.
- Installers built locally there can fail with a hash mismatch; install CI-built ones instead.
- pytest warnings can hide the summary line; check the exit code.
- Tests run with a private temp folder; a test that leaves a `stealth-*` folder in it fails
  (`tests/conftest.py`). Delete temp folders with `paths.remove_folder`, never
  `ignore_errors=True`, so a folder that can't be removed is logged.
