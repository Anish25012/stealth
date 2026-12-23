Windows: download Stealth-0.4.1-windows-setup.exe. See [Installing Stealth](https://github.com/Anish25012/stealth/blob/main/docs/installing.md). The Linux build is untested.

**What's new in 0.4.1**

This is a safety fix for changing your recovery code. **If you need to change your recovery code, update to 0.4.1 first.**

- **A change of recovery code that stops half-way is now put back.** In 0.3.3 to 0.4.0, if Stealth stopped part-way through `stealth recovery rotate` (a crash, a full disk, the computer turning off), the code you held could stop working without any warning, and later backups could be sealed with a key that no code gives back. Now a change that stops is undone the next time Stealth opens, and the code you hold goes on working. One brief moment is left, right at the end, when a power cut could stop the new code being shown: your information still opens on this computer, and running the command again gives you a new code.
- **A half-finished change left by an earlier version is put right where it can be.** Open Stealth once after updating. If the earlier version stopped before it saved its new key and hasn't been opened since, your information goes back under the old key and the code you wrote down works again. Otherwise your information still opens on this computer, but the code you wrote down may not recover it. Stealth can't tell you which happened, so if a change of code ever stopped before showing you a new code, change the code again after updating.
- **A password-store problem no longer hides the new code.** Once the change is done you are given the new code even if the computer's password store reports a problem at that moment.
- **The app waits its turn.** While a recovery code is being changed in another window, the app leaves that profile alone and asks you to wait.
- **Who this affects.** The recovery code is changed from the command line (`stealth recovery rotate`), which the Windows installer doesn't include. If you have only used the installed app and never changed your code, nothing was at risk, and nothing else changes in this version.
- **Updating.** If you have 0.3.5 or 0.4.0 on Windows, Stealth offers this version by itself: choose **Install now** when it asks.

**Windows may show a "Windows protected your PC" warning,** because the installer isn't code-signed yet. To continue, choose **More info**, then **Run anyway**.

**Norton and other antivirus may also block the installer,** sometimes with an "unable to execute file" error, because it's new and unsigned. Don't turn your antivirus off: see [Stealth and antivirus](https://github.com/Anish25012/stealth/blob/main/docs/antivirus.md).
