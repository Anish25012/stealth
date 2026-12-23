Windows: download Stealth-0.4.1-windows-setup.exe. See [Installing Stealth](https://github.com/Anish25012/stealth/blob/main/docs/installing.md). The Linux build is untested.

**What's new in 0.4.1**

This is a safety fix for changing your recovery code. **If you need to change your recovery code, update to 0.4.1 first.**

- **A change of recovery code that stops half-way no longer loses anything.** In 0.3.3 to 0.4.0, if Stealth stopped part-way through `stealth recovery rotate` (a crash, a full disk, the computer turning off), the code you held could stop working without any warning, and later backups could be sealed with a key that no code gives back. Now the change either finishes or is put back as it was, and the code you hold keeps working until the new one is on your screen.
- **A half-finished change left by an earlier version is put right.** If that has already happened to you, open Stealth once after updating. Where the old key can still be found, your information goes back under it and the code you wrote down works again. Either way your information still opens on this computer, and changing the code again gives you one that works.
- **The new code is always shown.** Once the change is done you are always given the new code, even if the computer's password store reports a problem at that moment.
- **The app waits its turn.** While a recovery code is being changed in another window, the app leaves that profile alone and says it is in use, where before it could undo the change half-way.
- **Who this affects.** The recovery code is changed from the command line (`stealth recovery rotate`), which the Windows installer doesn't include. If you have only used the installed app and never changed your code, nothing was at risk, and nothing else changes in this version.
- **Updating.** If you have 0.3.5 or 0.4.0 on Windows, Stealth offers this version by itself: choose **Install now** when it asks.

**Windows may show a "Windows protected your PC" warning,** because the installer isn't code-signed yet. To continue, choose **More info**, then **Run anyway**.

**Norton and other antivirus may also block the installer,** sometimes with an "unable to execute file" error, because it's new and unsigned. Don't turn your antivirus off: see [Stealth and antivirus](https://github.com/Anish25012/stealth/blob/main/docs/antivirus.md).
