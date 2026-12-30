# Stealth

Free, open-source personal data removal for people in the UK. Stealth writes to the companies that
sell your data, tells them to delete it, keeps track of who answered, and helps you escalate to the
Information Commissioner's Office (ICO) when they don't. It runs on your own computer. There is no
account, no server and no telemetry.

**Status: Phase 2 of 4, nearly done.** The engine, command line and Windows desktop app work
today, and installers are built, virus-scanned and smoke-tested on every change. The app sets
itself up in six steps. Gmail connects by signing in with Google in your browser, so there's
no password to make; Yahoo, iCloud and other providers use an app password. Outlook and Hotmail
aren't supported, because Microsoft no longer allows app passwords.

## Install it

Download `Stealth-<version>-windows-setup.exe` from the
[Releases page](https://github.com/Anish25012/stealth/releases) and run it. Windows will warn that
it's from an unknown publisher, because the app isn't code-signed: choose **More info**, then
**Run anyway**.

Double-click to install. Don't run it as administrator. If it says access is denied, wait a
minute and try again, as your antivirus may still be checking it.

- [Getting started](docs/getting-started.md): setting it up for yourself or a family member,
  step by step, no technical knowledge needed.
- [Installing Stealth](docs/installing.md): the SmartScreen warning, checking the download is
  genuine, updating and uninstalling.
- [Stealth and antivirus](docs/antivirus.md): if Norton, Avast or Defender blocks it.

**macOS is untested for now.** A Mac build is made and checked in CI when GitHub has a Mac free,
so a release may not have one. Its window doesn't
load yet ([#1](https://github.com/Anish25012/stealth/issues/1)) and nobody has tried it on a real
Mac. Windows is the supported platform.

## What works today

- Letters citing UK GDPR Articles 17, 19, 21, 12(3) and 12A, stating the exact reply-by date
- Preview by default: nothing is sent until you add `--live`
- A daily sending limit and pacing, so your mailbox isn't flagged for bulk sending
- Reply detection that only reads your mailbox and never changes it
- A reply reader: clear answers ("deleted", "we hold nothing", "we need more time", "send ID",
  refusals) are recorded automatically, acknowledgements are filed quietly, and unclear replies come
  to you with Stealth's best guess
- Drafted answers to requests for ID or more details, citing Article 12(6)
- Bounce detection, which flags dead contacts
- A formal complaint under section 164A of the Data Protection Act 2018 once the deadline passes
- A drafted ICO complaint when a company has had its chance
- Repeat requests after 60 days for people-search sites and 90 days for others, because brokers
  re-list people
- An encrypted database, with keys in your operating system's keychain
- A tamper-evident audit log: every email sent and received is kept with a hash
- A UK checklist of steps only you can do
- `stealth demo`, a full fake cycle that sends no real email
- A desktop dashboard: every company and where it stands, each one's full history, replies shown
  as plain text, a downloadable evidence pack per company, and a "Check now" button
- Approve before send: without Autopilot, every letter waits for your OK in the desktop app. With
  Autopilot on, Stealth sends letters by itself
- A demo inside the app ("Try the demo") that sends nothing anywhere
- Help on every screen, and error screens with details you can copy to whoever helps you
- Light and dark mode that follow Windows, with a choice in Settings
- Setup in the app: who it's for (with consent recorded when it's someone else), their details,
  email checked before anything is saved, a recovery code, and the companies to write to
- More than one person, each kept separately, from Settings > People
- Runs by itself once a day, with catch-up after the computer was off, tray notifications, and an
  optional start with Windows
- Add any company by its website: Stealth reads its privacy policy, puts the likeliest privacy
  address first with the words it was found next to, and you choose
- An assisted people-search scan: Stealth opens your own Edge or Chrome (in a separate, empty
  profile), you search for yourself, and Stealth captures the page as evidence. A listing you
  confirm goes in the letter, and a later capture without you proves it's gone
- An exposure score out of 100, with its formula on screen
- Broker-list updates that install only when signed with the project's ed25519 key, and can't be
  rolled back to an older list
- Updates from inside the app, on Windows: it checks GitHub for a new version when it starts and
  once a day, asks before downloading an installer, and only opens one that matches checksums
  signed with the project's update key. The automatic checks can be turned off in Settings
- A link on each company's page to report an address that bounced, as a prefilled GitHub issue
- A read-only phone view over your home Wi-Fi, for 30 minutes at a time
- Works alongside antivirus that inspects HTTPS, such as Norton, by trusting Windows' own
  certificate store
- Lighter, clearly labelled letters for the EU and EEA, Switzerland, California, Canada and
  Australia (see [Limitations](#limitations))

## Screenshots

These are from the demo, so the details are made up.

| Light | Dark |
|---|---|
| ![Dashboard in light mode](docs/screenshots/overview-light.png) | ![Dashboard in dark mode](docs/screenshots/overview-dark.png) |
| ![Requests](docs/screenshots/companies-light.png) | ![Data brokers](docs/screenshots/brokers-dark.png) |
| ![A company's history](docs/screenshots/company-light.png) | ![Things that need you](docs/screenshots/needs-dark.png) |

More, in both themes: [welcome](docs/screenshots/welcome-light.png),
[exposure](docs/screenshots/scan-light.png),
[approving letters](docs/screenshots/approve-light.png),
[reports](docs/screenshots/reports-light.png),
[a monthly report](docs/screenshots/report-month-light.png), [the activity log](docs/screenshots/activity-light.png),
[adding a company](docs/screenshots/add-company-light.png), [settings](docs/screenshots/settings-light.png),
[help](docs/screenshots/help-light.png) and the rest in [docs/screenshots](docs/screenshots).

## How many companies

Stealth counts distinct contacts rather than list entries, because many sites share one privacy
inbox.

| | Contacts |
|---|---|
| Written to by default for a UK user | **75** (66 by email, 9 by web form) |
| Optional, off by default | 517 |

These are the numbers from the current list. Run `stealth brokers` to see them for your copy.

The default list is smaller than the headline numbers you'll see elsewhere, on purpose. Most of the
optional companies are US firms from an auto-imported California register. UK law only reaches them
if they target or monitor people in the UK, and their entries are less reliable. Opting in sends
your name and email to them, and nothing more.

Even on the default list, each letter carries only what that kind of company needs to find you:

| Company | Details in the letter |
|---|---|
| UK companies, marketing lists, public records | Name, email, home address, phone (and date of birth, only if you opt in) |
| Contact scrapers and people-search sites outside the UK | Name, email and phone |
| Ad tech, location tracking and other data companies outside the UK | Name and email |

Every letter also asks the company not to add any detail it doesn't already hold.

## Stealth compared with Incogni

Based on Incogni's public plans. Stealth is an independent project and isn't connected to Incogni.

| | Incogni | Stealth |
|---|---|---|
| Price | Paid subscription | Free |
| Where your data lives | Their servers | Your computer |
| Automated requests | 420+ brokers | 75 by default for UK users, 517 optional |
| Repeat requests | Yes | Yes |
| Evidence you can export | Limited | Every email, with hashes |
| ICO escalation drafted for you | No | Yes |
| Can you check the broker list? | No | Yes, and you can fix it |
| Handles replies for you | Yes | Yes for clear replies to its own letters; unclear ones come to you with a best guess |
| Custom removals | Unlimited plans | Yes: give it a website and it finds the privacy address |
| Finding your listings | Automatic | Assisted: you search, Stealth captures the evidence |
| Progress reports | Dashboard | Dashboard, plus a monthly report you can keep as a PDF |
| Dark web monitoring | Protect plan | Phase 3, breach monitoring only |
| Identity theft insurance | Protect plan | **No, and it never will** |
| Credit monitoring | Protect plan | **No.** Stealth reminds you to check your free reports |
| Human agents and phone support | Yes | **No** |
| Mobile app | Yes | Phase 4 plan |

If you want someone else to handle all of this and don't mind paying, Incogni covers more companies
and does more of the work for you.

## Limitations

- **No tool gets 100%.** Some companies ignore requests, and some will ask for ID.
- **Leaked data can't be recalled.** Removal stops future sales, not copies already passed on.
- **Brokers re-list people**, which is why requests repeat. Very frequent repeats could be called
  excessive under Article 12(5), so the intervals can be changed.
- **Your data does leave your computer in the letters sent to companies.** Each letter goes to the company
  it's addressed to, through your email provider.
- **Some contacts will be out of date.** When a letter bounces, Autopilot looks once for a new
  address on the company's own website and writes again if it's surely theirs. If Stealth can't tell
  whether an email about a bounce is real, it asks you, and writes nothing to that company until you
  answer. If the company answers your letter after all, Stealth carries on from its answer.
- **The scan is assisted, not automatic.** People-search sites forbid programs from searching
  them, so you do the searching and Stealth keeps the evidence. Only you can say a listing is
  you, because many people share a name.
- **Only two UK people-search sites are suggested** (192.com and ukphonebook), because those are
  the ones on the broker list. "Search the web for your name" finds others, and any company
  can be added by its website.
- **The Windows app isn't code-signed,** so antivirus may warn about it.
  [docs/antivirus.md](docs/antivirus.md) explains how to check the download, report a false
  positive to Norton, Microsoft Defender or Avast, and what Stealth does about HTTPS-inspecting
  antivirus.
- **Outside the UK the letters are lighter and less tested.** Stealth also writes for the EU and
  EEA, Switzerland, California, Canada and Australia. Those letters are checked against the law
  they cite, but haven't been used for real yet. Several of those places give fewer rights:
  - **Australia and Canada:** no right to erasure, so Stealth opts out of marketing or withdraws
    consent instead.
  - **Switzerland:** no deadline for deletion.
  - **California:** the right to delete misses most broker data, so also use the state's free
    [DROP](https://consumer.drop.privacy.ca.gov) service.

  Each place's deadline and its source are in `src/stealth/core/jurisdictions.py`. Quebec and US
  states other than California aren't covered.
- **This isn't legal advice.** Check anything you send.

## Try it

You need Python 3.11 or later.

```
git clone https://github.com/Anish25012/stealth
cd stealth
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -e .
stealth demo
```

`stealth demo` runs a whole story with fake companies against a mail server on your own machine,
fast-forwarding through three months.

## Using it for real

**1. Choose how Stealth connects to your email.** For Gmail, sign in with Google during setup:
your browser opens Google's page, and Stealth gets permission only to send and to read (see
[Signing in with Google](docs/google-sign-in.md)). For other providers, or Gmail if you prefer,
create an app password; for Gmail that's at <https://myaccount.google.com/apppasswords>, with
2-Step Verification on. Your normal password won't work. Outlook and Hotmail no longer allow app
passwords, so those accounts can't be used.

**2. Set up your profile.** In the desktop app, choose **Get started** on the welcome screen.
From the command line instead:

```
stealth init
```

Write down the recovery code it shows you. It's the only way back in if your keychain is lost.

**3. Preview your letters.** These are written to your outbox folder and nothing is sent.

```
stealth send
```

**4. Send a test to yourself first.** See [Testing safely](#testing-safely).

**5. Send.**

```
stealth send --live
```

Stealth sends up to 40 a day, 20 seconds apart. Run it again on later days, or schedule it, to get
through the rest.

**6. Keep it going.**

| Command | What it does |
|---|---|
| `stealth cycle --live` | Does everything due. This is the one to schedule |
| `stealth status` | Shows every case. Add `--csv` to export |
| `stealth inbox` | Checks for replies (`--looked`: you have looked at the emails it couldn't read) |
| `stealth confirm <company> removed` | Records what a reply meant |
| `stealth bounce <company> --yes` | Says whether an email is right that your letter didn't arrive. `--no` ignores it |
| `stealth forms` | Lists companies that need a web form |
| `stealth forms --done <company>` | Starts the clock once you've sent a form |
| `stealth complain <company>` | Sends a formal complaint now, after a refusal or a missed deadline. `stealth cycle` lists the ones waiting |
| `stealth unsure [company]` | Lists emails that may or may not have gone because sending stopped partway. Say `--went`, or `--again` to have it sent again |
| `stealth ico <company>` | Drafts an ICO complaint |
| `stealth checklist` | Lists the UK steps only you can do |
| `stealth details` | Shows the details your letters use. `--name`, `--email`, `--address` and `--phone` replace that list (repeat for more); `--clear phones` empties one |
| `stealth password` | Replaces the app password, checking it works first. `--address` fixes the sending address |
| `stealth google` | Signs in with Google (again), or switches a Gmail profile from an app password |

Stealth reads each reply with fixed, testable rules (no AI service, nothing leaves the computer).
It records the outcome itself only when the reply is clear **and** provably answers its letter:
threaded to it, or quoting the case reference. A reply matched only by its sender's domain is never
acted on, because anyone can fake a From address. Everything else is marked `replied`, and
`stealth confirm` records whether that reply was `removed`, `no_data`, `refused`, `id_requested` or
`extended`, or `link_confirmed` once you've used a link they sent to confirm your request. When you
send the ID a company reasonably asked for, use `info_supplied`: UK law restarts the time limit
from that point, and Stealth moves the date to match.

### Testing safely

To check your real mailbox works before writing to anyone, add your own address as a broker and
send to it alone with `stealth send --live --only me-test`. See
[docs/testing-with-your-own-inbox.md](docs/testing-with-your-own-inbox.md).

### How the timing works

| Stage | When |
|---|---|
| Reply due | One calendar month after sending, clamped to the end of the month |
| Formal complaint | Ready the day after that, if there's been no reply. It waits for your OK unless **Send complaints automatically** is on |
| ICO-ready | 30 days after the complaint, because section 164A gives companies 30 days just to acknowledge it, or immediately if they refuse |
| Repeat request | 60 days for people-search sites, 90 for others |

You can change the repeat intervals and the ICO wait.

## Scheduling

**The desktop app does this for you.** Once a day (09:00 unless you change it in Settings) it reads
new replies, spam included. With **Autopilot** on (the default for new profiles), it also sends
first letters to the companies on your list in daily batches, repeat requests, and formal
complaints to companies that miss their deadline or refuse. It opens a company's "click to
confirm your request" link too, but only when Gmail confirms the email is really theirs, it answers
Stealth's letter, it's addressed to you, and the link leads straight to their own website. A
confirmation email for a web form you filled in yourself is always left for you. So is a robot
check, anything else Stealth won't do or isn't sure about, and every such link if your mailbox
isn't Gmail. Stealth shows you the link's address only when it's sure the company wrote the email.
If more email has arrived than it can read in one go, it reads the rest at the next check, and until
then sends no complaint, chaser or repeat request. In a Gmail mailbox, a reply whose sender Gmail doesn't confirm also waits for you,
unless it only says they got your letter: that is filed, except when the email fails its sender
checks. An email that Stealth can't read at three daily checks is yours to look at, under **Needs
you**, and holds nothing up from then on except letters to the company it seems to be from. Once per request, it
pushes back politely on an ID request that names no documents, sends your details when a company
asks for more, and chases a reply that only says you've been unsubscribed. It never sends ID
documents: a request for a passport, licence or bill comes to you. You can give it a start date,
before which it sends no first letters or repeats. A company you add yourself is written to
straight away, with your name and email only, if Stealth found a privacy address on its own
privacy page and the site isn't on a public scam list; otherwise it waits for you. All of it is
listed under **Sent automatically**. With Autopilot off, it sends only letters you've approved, and complaints wait for
your OK unless you turn on **Send complaints automatically**. Either way, ID documents, ICO
complaints and replies it can't read stay with you. So do web forms, unless **Settings › Web forms**
is set to **Fill them in and send**, which only runs while Autopilot is on (form filling is held
back in this version). Switching Autopilot off in the middle of
a check stops it before the next email, letters you approved included: those go from the next
check, within your daily limit. If the computer was off, it catches up
shortly after it's next on, and the tray tells you when something needs you. Turn on **Start with
Windows** in Settings and it runs even if you never open it.

**From the command line instead**, use Windows Task Scheduler. Run this once in a terminal, using the
full path to `stealth.exe`:

```
schtasks /Create /SC DAILY /ST 09:00 /TN "Stealth" /TR "C:\path\to\stealth\.venv\Scripts\stealth.exe cycle --live"
```

**macOS and Linux cron.** Run `crontab -e` and add:

```
0 9 * * * /path/to/stealth/.venv/bin/stealth cycle --live
```

Scheduled runs need your keychain to be unlocked, so on a headless Linux machine the keyring needs
extra setup.

## Where your data lives

| | |
|---|---|
| Windows | `%LOCALAPPDATA%\Stealth` |
| macOS | `~/Library/Application Support/Stealth` |
| Linux | `~/.local/share/Stealth` |

Set `STEALTH_HOME` to use another folder. Each profile has its own encrypted database, and logs are
stripped of personal data as they're written.

## Fixing the broker list

The list is open, and fixes are welcome.

- **A contact is wrong?** [Open an issue](https://github.com/Anish25012/stealth/issues) with the
  company name and where you found the right address. Don't include your own details.
- **Want to fix it yourself?** UK contacts live in `tools/seed_uk.json`. Run
  `python tools/build_brokers.py` afterwards to regenerate the list.
- **Just for you?** Add entries to `brokers_extra.json` in your data folder. It uses the same format
  as `src/stealth/registry/data/brokers.json` and overrides by `id`.

## Development

```
pip install -e ".[dev]"
pytest --cov
ruff check .
ruff format --check .
mypy
```

To build the desktop app and its installer for your OS (Windows also needs
[Inno Setup 6](https://jrsoftware.org/isdl.php)):

```
pip install -e ".[app,build]"
python packaging/build.py
dist\Stealth\Stealth.exe --smoke-test --with-window --report smoke.json
```

`--smoke-test` checks a build without touching your real data: the broker list, the encrypted
database, the keychain, a full demo cycle, the local server's guards, the tray and a real window.
CI runs it against the installed app on Windows and macOS, and headless on Linux. On macOS the
window check is allowed to fail until [#1](https://github.com/Anish25012/stealth/issues/1) is fixed.

The tests run real SMTP and IMAP code against servers on `127.0.0.1`, and move a controllable clock
through whole case lifecycles. `tests/test_visual.py` opens every screen in light and dark mode in
the Edge or Chrome already installed (through Playwright, with no browser download) and fails on
any console error, failed request or Content-Security-Policy violation. It's skipped if neither
browser is installed.

The design system lives in `src/stealth_app/static/app.css`. To see every component in light and
dark, start the app with `STEALTH_DEV=1` set and open `/styleguide`. To refresh the README's
screenshots from the demo, without touching your own data:

```
python tools/screenshots.py
```

| Package | Purpose |
|---|---|
| `src/stealth` | The engine: all logic, with no UI code |
| `src/stealth_cli` | The command line, which only prompts and prints |
| `src/stealth_app` | The desktop app: a local server shown in a native window, plus a tray icon |
| `packaging/` | PyInstaller spec, Windows installer script, icons and `build.py` |
| `tools/build_brokers.py` | Builds the broker list |
| `tools/build_icons.py` | Builds the icon set from Lucide |
| `tools/screenshots.py` | Screenshots every screen, light and dark |

## Roadmap

1. **Core engine and command line** (done)
2. **Desktop app:** installers, setup wizard, dashboard, reply classifier, custom removals,
   assisted people-search scan, reports, other jurisdictions, signed broker-list updates, update
   checks, read-only phone view, Google sign-in (done apart from the first published release)
3. **Protect equivalents:** breach monitoring, credit report reminders, Cifas tracking, recovery
   playbook
4. **Planned only:** form pre-fill and a mobile app

## Licence

MIT. See [LICENSE](LICENSE). The broker list builds on the MIT-licensed
[DataPurge](https://github.com/puurpl/datapurge) registry: see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
