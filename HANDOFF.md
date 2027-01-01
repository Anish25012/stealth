# Handoff

This is the short, public handoff. The working notes behind it (review reports, test
records and day-to-day detail) are kept privately by the maintainer.

## Goal

Release **0.5.4**: three kinds of reply that Stealth misread. 0.5.3 is published. The release
notes are in `packaging/release-notes.md`.

## Done

- **Receipts.** "We've got your request" is filed without a word to the person only if every
  sentence, the subject and the hidden parts are known to be harmless
  (`understood.only_a_receipt`). Before a missed deadline counts, and before any complaint,
  receipts that an older version filed are read again (`reread.check_filed`).
- **"Suppressed"** is never recorded or offered as deleted (`classifier.SUPPRESSED`). A case
  that Stealth settled on that word alone opens again (`reread.check_deleted`).
- **"We can only find you by a device ID"** has a status of its own (`Status.CANT_FIND`), never
  "no data", and never leads to a complaint. Stealth records it by itself only if every
  sentence is about that; otherwise the person reads the reply. Older cases change only when
  the person chooses "Correct it".
- `tests/test_back_ticks.py` waits for the answer it needs, not for a fixed half second.
- Version 0.5.4; the update check in `.github/workflows/ci.yml` starts from 0.5.3.

Once a case has the new status, an older Stealth can't open the profile.

## Held back

Still off for everyone, in code, as in 0.5.0 to 0.5.3 (see CLAUDE.md, "Held back"): filling
in web forms, links that go through another site, pressing a confirm button, and links in an
email tied to the person only by a web form. `tests/test_held_back.py` proves what ships.
Don't switch one on without a review that passes it.

## Planned for a later version

- Autopilot answering fewer replies by itself, and leaving more to the person.
- Setting a case aside quietly while nothing is needed from the person.
- Web-form filling, once a review passes it.

## Next steps, in order

1. Read GitHub's builds on the pull request, including the `upgrade` job's artifact (the
   update from 0.5.3 with the real installers).
2. Merge, then tag `v0.5.4`. The tag makes a draft release; the maintainer publishes it by
   hand after checking its notes against `packaging/release-notes.md`.
3. In the change that gives the next version its number, move `FROM_VERSION` and
   `FROM_SHA256` in `.github/workflows/ci.yml` on to 0.5.4.

## Known errors

None in the tests. macOS is untested (issue #1).
