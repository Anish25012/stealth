# Handoff

**Goal:** redesign the whole desktop app (not the website): deep navy by default, blue and white
in light, a dashboard with a progress chart, Requests, Data brokers, Exposure and Reports pages,
every figure from stored data. UI and read-only queries only: no change to sending, Autopilot
rules, letters, encryption, signing or the updater. Local commits only, on branch `redesign`;
**nothing is pushed, merged, tagged, published or installed until the maintainer says so.**

**Done (branch `redesign`, from `main` after #33)**
- Blue replaces teal: tokens in `static/app.css`, the app and tray icon (`packaging/make_icons.py`),
  PDFs (`monthly_pdf.py`). The accent options are gone. Phone pages share `app.css`.
- The theme is saved by the server (`stealth_app/appearance.py`, `appearance.json` in the data
  folder, `POST /settings/theme`), dark by default, with a switch in the top bar. `theme.js` and
  the `localStorage` code are gone; restart tests are in `tests/test_dashboard.py`.
- `stealth_app/insights.py` (read-only): progress over time, totals, recent activity, a company's
  record, risk by kind of company, month-by-month figures, and the chart geometry. Charts are
  SVG drawn by the server; there is no chart library.
- Pages: Dashboard (`overview.html`, `_dash.html`), full activity log (`/activity`), Requests
  (`cases.html`: filters, search, sorting), Data brokers (`/brokers`), the company page
  (`case.html`: summary band, journey, history newest first, risk and record), Exposure
  (`scan.html`), Reports (month-by-month bars), the monthly report, setup's review step, and a
  "Stealth is set up" banner on the first screen after setup.
- "Deleted" and "Held nothing" are counted apart everywhere. A bounced letter isn't counted as a
  missed deadline.
- The other design direction is kept on local branch `redesign-direction-b` (run it with
  `STEALTH_DESIGN=b`).

**Polish round (maintainer chose direction A)**
- One word for the outcome, "Deleted" (was "Removed"), in the app, PDF and phone pages. "Held
  nothing" badges are slate (`tone-held`), as in the charts.
- The dashboard chart's heading is a progress line (`insights.headline`); what needs doing is
  left to Needs you. Once Autopilot is answered the chart is the first thing on the page.
- Exposure score reads "Not complete" and "so far" until a listing has been checked
  (`views.score_words`).
- A company's record counts refusals (`insights.Record.refused`, `tone`): one that answered in
  time but refused is "Refused your request", not "Answers on time".
- The Requests filter "Needs you" uses the Needs you page's own rule (`views.needs_you`), so its
  count matches the sidebar's. It overlaps Failed and Escalated; the page's help says so.
- Filter pills line up; their counts are neutral. Radio buttons and tick boxes are drawn in CSS.
  The page is wider from 1600px. The company page's cards sit in two balanced columns
  (`.balanced`). Phone pages say "Requests".

**In progress:** nothing. Pull request #34 (`redesign` into `main`) is open and waits for the
maintainer. **Don't merge, tag, publish or install until the maintainer says so.**

**Next steps**
1. Waiting for the maintainer: try the CI-built Windows installer from #34's run (downloaded to
   `C:\Users\anish\projects\stealth-redesign-installer`), then say whether to merge. CI there:
   tests pass on Windows, macOS and Ubuntu; the Windows and Linux packages built and passed
   their smoke tests; the macOS package job was cancelled because GitHub had no macOS runner
   free, so re-run it before merging.
2. Not done, and worth doing before a release: the website's screenshot still shows the old
   look; `packaging/release-notes.md` and the version are unchanged (still 0.3.5).

**Known limits:** a company's "record" counts a request from the moment the case became "sent",
so a web form marked as sent on an earlier day is dated to the day it was marked. Inno Setup 6
isn't installed on the laptop, so installers come from CI only.

Screenshots: `C:\Users\anish\projects\stealth-redesign-shots` (`before`, `after`, `polish`).
The other direction is on local branch `redesign-direction-b`.

## Before the redesign: Stealth 0.3.5 (finished)

**Done**
- In-app updates (#30), separate signing keys (#31) and version 0.3.5 (#32) are on `main`.
- **0.3.5 is published** (22 December 2026). Its `SHA256SUMS.sig` verifies with
  `UPDATE_PUBLIC_KEY`, the Windows installer matches it and has a build attestation, and the
  maintainer installed it by hand first. A 0.3.4 copy's update check reports 0.3.5.
- `brokers-2.json` and its signature are on the `broker-list` release and verify with
  `BROKER_LIST_PUBLIC_KEY`. `brokers.json` and `brokers.json.sig` there are left as they were, for
  copies up to 0.3.4; nothing can sign them again.
- Secrets: `UPDATE_SIGNING_KEY` (environment `release-signing`) and `BROKER_LIST_SIGNING_KEY`
  (environment `broker-list`). The old `BROKER_LIST_KEY` repository secret is deleted.

**In progress:** nothing.

**Next steps**
1. The next release (0.3.6) is the first real in-app update. Before publishing it, install the
   draft over 0.3.5 by hand as usual; after publishing, check that a 0.3.5 copy offers
   "Install now?" and that the installer opens and updates it.
2. To release: follow "For maintainers: making a release" in `docs/installing.md` (version,
   `packaging/release-notes.md`, tag). Run **Publish broker list** by hand whenever
   `brokers.json` in the repo changes.
3. Phase 4 is plan-only: ask the maintainer before building.

**Known limits:** in-app updates are Windows only and have never run for real from an installed
copy. macOS jobs in CI are often cancelled for lack of a runner: rerun the failed jobs. No known
errors.
