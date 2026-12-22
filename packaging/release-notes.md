Windows: download Stealth-0.3.5-windows-setup.exe. See [Installing Stealth](https://github.com/Anish25012/stealth/blob/main/docs/installing.md). macOS and Linux builds are untested.

**What's new in 0.3.5**

- **Updates from inside the app.** On Windows, Stealth looks for a new version when it starts and once a day, and asks "Install now?" before downloading the installer. It only opens an installer that came from this project's GitHub releases and matches checksums signed with the project's update key. The installer opens as a normal window, never silently. The company list still updates by itself. To turn the automatic checks off, use **Settings** › **Updates**.
- **Install this version by hand.** In-app updates start with the version after this one.
- **Separate signing keys.** Stealth now uses separate signing keys for app updates and the list of companies, and the company list's old key is retired. Copies older than 0.3.5 get no newer company list until they're updated.

**Windows may show a "Windows protected your PC" warning,** because the installer isn't code-signed yet. To continue, choose **More info**, then **Run anyway**.

**Norton and other antivirus may also block the installer,** sometimes with an "unable to execute file" error, because it's new and unsigned. Don't turn your antivirus off: see [Stealth and antivirus](https://github.com/Anish25012/stealth/blob/main/docs/antivirus.md).
