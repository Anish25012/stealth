# Handoff

This is the short, public handoff. The working notes behind it (review reports, test
records and day-to-day detail) are kept privately by the maintainer.

## Goal

Release **0.5.3**: a more careful reading of companies' replies, nothing sent during setup,
and a set of smaller fixes. The release notes are in `packaging/release-notes.md`.

## Done

- **Replies.** A reply settles a request by itself only when Stealth understands every
  sentence the company wrote. Anything less waits under Needs you as one click.
- **Complaints.** A formal complaint goes by itself only when a sentence plainly refuses the
  request and nothing in the reply says the data is gone.
- **Setup.** Nothing is sent until setup is finished, and nothing goes by itself on the day
  of setup. With Autopilot on, letters to the main list go by themselves from the next day;
  any other letter goes only when the person approves it. The last setup page says so, and
  the welcome page, setup and Help no longer say that every letter waits for an OK.
  The README, the guides in `docs/`, the website's home page and the privacy policy say the
  same: without Autopilot every letter waits for an OK, with it on Stealth sends by itself.
- **Approving letters.** A tick stays with its own company when the person leaves the page
  and comes back. A tick taken off is kept in the profile (setting `held_back`) until the
  person puts it back, and nothing approves that letter meanwhile: not the button, the
  command line or Autopilot.
- **"It went".** Saying that an email in doubt did go re-reads whatever that company has
  sent since, by the daily check's rules.
- **"I've confirmed it myself"** gives the company 14 more days, once per request.
- **Autopilot on** says how many waiting letters now go by themselves, and from when.
  **Autopilot off** says how many are back to waiting for an OK, and how many approved
  emails are still to go.
- **Companies the person adds.** A sales or press address is no longer taken for a privacy
  contact.
- **Old pages.** A button on a page left open checks that what it shows is still how things
  stand.
- **Smaller things.** The company list survives one failed read, "In progress" is the same
  number on every page, wordings and counts were corrected, and a very large or broken email
  can't hold up the daily check.
- Version 0.5.3 in `pyproject.toml` and `packaging/`; the update check in
  `.github/workflows/ci.yml` starts from 0.5.2.

## Held back

Still off for everyone, in code, as in 0.5.0 to 0.5.2 (see CLAUDE.md, "Held back"): filling
in web forms, links that go through another site, pressing a confirm button, and links in an
email tied to the person only by a web form. Web forms were reviewed again for this version
and did not pass. `tests/test_held_back.py` proves what ships. Don't switch one on without a
review that passes it; the maintainer has each review's findings.

## Planned for a later version

- Autopilot answering fewer replies by itself, and leaving more to the person.
- Setting a case aside quietly while nothing is needed from the person.
- Web-form filling, once a review passes it.

## Checks run on this code

- The whole test suite: 7,455 passed, 7 skipped.
- `ruff check .`, `ruff format --check .` and `mypy`: clean.
- The slow query tests (`STEALTH_SLOW_TESTS=1 pytest tests/test_query_growth.py`): passed.
- The update from 0.5.2 on made-up profiles, without installers
  (`packaging/upgrade_check/`): both versions sent the same emails, and a second start the
  same day sent nothing.
- The first days of a new made-up profile: nothing goes by itself on the day of setup.

## Next steps, in order

1. Open the pull request and read GitHub's builds, including the `upgrade` job's artifact
   (the update from 0.5.2 with the real installers).
2. Merge, then tag `v0.5.3`. The tag makes a draft release; the maintainer publishes it by
   hand after checking its notes against `packaging/release-notes.md`.
3. Afterwards, move `FROM_VERSION` and `FROM_SHA256` in `.github/workflows/ci.yml` on to
   0.5.3.

## Known errors

None in the tests. macOS is untested (issue #1).
