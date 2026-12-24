# Installing Stealth

Stealth is installed from the project's
[Releases page](https://github.com/Anish25012/stealth/releases). Use the newest release that
starts with "Stealth" and ignore the one called "broker-list", which holds the company list the
app downloads by itself.

| File | For |
|---|---|
| `Stealth-<version>-windows-setup.exe` | Windows 10 and 11. This is the one to use |
| `Stealth-<version>-macos-<arch>.dmg` | Mac. Not in every release: it's built only when GitHub has a Mac free. Checked in CI, but untested on a real Mac ([#1](https://github.com/Anish25012/stealth/issues/1)) |
| `Stealth-<version>-linux-<arch>.tar.gz` | Linux. Best effort |
| `SHA256SUMS` | The SHA-256 checksum of every installer on the release |
| `SHA256SUMS.sig` | The project's signature on that list, which Stealth checks before updating itself |

Double-click to install. Don't run it as administrator. If it says access is denied, wait a
minute and try again, as your antivirus may still be checking it.

The installer doesn't need administrator rights. It installs to
`%LOCALAPPDATA%\Programs\Stealth` and adds Stealth to the Start menu.

**Why not as administrator.** Stealth installs for you alone, into your own folders. Installed
with "Run as administrator" it lands in the same place, but Windows then wants an administrator
whenever it is removed, and the app's own files are made as an administrator. From 0.5.0 the
installer says so and stops.

If you installed an earlier version that way, Windows asks for permission when you uninstall
it: choose **Yes**. (If you choose No, or the account isn't an administrator's, nothing is
removed, and you may see "This installation can only be uninstalled by a user with
administrative privileges".) Then install again by double-clicking. Installing a newer version
over the top doesn't fix it, and nor does an update from inside Stealth: uninstall first. Your
records are kept either way.

**Why "access is denied".** Some antivirus holds a program it hasn't seen before for a minute
or two the first time it is opened, to check it. The installer starts a second copy of itself
from a temporary folder, and if that copy is held, the installer stops with something like
"Unable to execute file in the temporary directory ... Access is denied". Nothing is wrong with
the file.
Wait a minute and open the installer again, from your Downloads folder and not from the
browser's download list. For the same reason Stealth can take a minute to appear the first time
you open it: open it once and wait.

For a step-by-step guide to setting it up once it's installed, see
[Getting started](getting-started.md).

## Why Windows warns about it

Stealth isn't code-signed. Signing proves who published a program, and Windows trusts signed
programs more. A certificate costs hundreds of pounds a year and needs a registered business or a
verified identity, which isn't worth it for a free tool shared with family and friends.

So the first time you run the installer, Windows SmartScreen may show **"Windows protected your
PC"**. To carry on:

1. Choose **More info**.
2. Check the app name is `Stealth-<version>-windows-setup.exe` and the publisher is
   "Unknown publisher".
3. Choose **Run anyway**.

If there's no **Run anyway** button, the PC may be set to install apps from the Microsoft Store
only. Change it in Windows **Settings** › **Apps** › **Advanced app settings** › **Choose where to
get apps**, or ask whoever looks after the PC.

Antivirus such as Norton or Avast may also warn about, block or quarantine an unsigned app. See
[Stealth and antivirus](antivirus.md) for what to do, and how to report it as a false positive.

## Checking the download is genuine

Do this before choosing **Run anyway** if you want to be sure the file is the one the project
built. It takes a minute.

**Check the checksum.** In PowerShell:

```powershell
Get-FileHash "$env:USERPROFILE\Downloads\Stealth-*-windows-setup.exe"
```

The hash shown must match the line for that file in `SHA256SUMS` on the release page. GitHub also
shows each file's SHA-256 next to it under **Assets**.

**Check where it was built (optional).** Every release file is built by GitHub Actions from the
public source code, never on someone's own PC, and GitHub records proof of that. With the
[GitHub CLI](https://cli.github.com/) installed:

```powershell
gh attestation verify "$env:USERPROFILE\Downloads\Stealth-0.3.0-windows-setup.exe" -R Anish25012/stealth
```

It should say the file was built by the `CI` workflow in `Anish25012/stealth`. If either check
fails, don't run the file, and please [open an issue](https://github.com/Anish25012/stealth/issues).

## Updating

Stealth checks GitHub for a new version when it starts and once a day, without asking each time.
When there is one, it asks **"Install now?"**, with a notice by the clock if its window is closed.
The installer is only downloaded if you say yes. **Not now** asks again next time Stealth starts.

If you choose **Install now**, Stealth:

1. downloads the installer from this project's GitHub releases, and nowhere else;
2. checks that `SHA256SUMS` is signed with the project's update key, and that the installer matches it.
   If either check fails, it deletes the download and installs nothing. Don't install that version
   by hand either;
3. opens the installer's normal window for you to follow. The installer closes Stealth, updates it
   and offers to open it again. Your records and settings are kept.

Windows doesn't usually show the SmartScreen warning for a file Stealth downloads itself, but
antivirus or Smart App Control may still block it. If that happens, or on Mac and Linux, download
the new version from the Releases page and install it over the old one.

This works from version 0.3.5. Update older versions by hand, once.

The list of companies is different: it updates by itself in the same check, and only if it's
signed with the project's broker-list key. A list that has been tampered with, or an older one, is ignored. See
[Fixing the broker list](../README.md#fixing-the-broker-list).

To turn the automatic checks off, switch off **Settings** › **Updates** › **Check for new versions
and company lists**. Stealth then contacts GitHub only when you ask it to, with **Check now** or **Install** there.

## Uninstalling

Windows **Settings** › **Apps** › **Stealth** › **Uninstall**. This removes the app but keeps your
encrypted records in `%LOCALAPPDATA%\Stealth`, so reinstalling picks up where you left off. To
remove those too, delete that folder after uninstalling. The email app password stays in Windows
Credential Manager under "stealth-privacy" until you delete it there, or revoke it in your email account.

## For maintainers: making a release

1. Set `__version__` in `src/stealth/__init__.py`, `version` in `pyproject.toml` and "The current
   version is" in `site/index.html` to the new version, write the release's notes in `packaging/release-notes.md`, and commit.
2. Tag it with that version and push the tag, for example `git tag v0.3.5 && git push origin v0.3.5`.
3. CI builds and tests as usual. Windows and Linux must pass. macOS is optional: if GitHub has
   no Mac runner free, or the Mac build fails, the release is drafted without a Mac build. The
   release job checks the tag matches the version, writes `SHA256SUMS`, signs it with the update key, records build provenance, and
   creates a **draft** release with every file attached.
4. Read the draft on GitHub, install the Windows build on a real PC, then publish it. Apps only
   see published releases, never drafts or prereleases.
   Check the draft has `SHA256SUMS.sig`: without it, no copy of Stealth will install that version.

### Signing keys

There are two, and each signs one thing. The app carries their public halves
(`src/stealth/registry/signing.py`).

| Key | Signs | Secret | GitHub environment | Used by |
|---|---|---|---|---|
| Update key | each release's `SHA256SUMS` | `UPDATE_SIGNING_KEY` | `release-signing` (`v*` tags and `main`) | the release job in `ci.yml` |
| Broker-list key | the company list | `BROKER_LIST_SIGNING_KEY` | `broker-list` (`main` only) | `broker-list.yml` |

- The private halves exist only as those secrets. There's no other copy, and GitHub never shows
  them again.
- The jobs that use them install only pinned packages with known hashes
  (`tools/sign-requirements.txt` and `tools/sign-list-requirements.txt`).
- **Test signing** (Actions › Test signing › Run workflow) signs with both and checks the results
  against the app's public keys, publishing nothing. Run it after changing a key, a signing tool
  or those package lists.
- To replace a key: make a new ed25519 key, set the secret, put the new public key in
  `signing.py` and release. Copies already installed only trust the key they shipped with, so
  they need that release installed by hand (update key), or get no newer company list until they
  update (broker-list key).

Copies up to 0.3.4 trust an older broker-list key, now retired. `brokers.json` on the
`broker-list` release is the last list signed with it and stays as it is for them. From 0.3.5 the
app reads `brokers-2.json`.
