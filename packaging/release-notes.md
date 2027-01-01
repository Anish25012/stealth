Windows: download Stealth-0.5.4-windows-setup.exe. See [Installing Stealth](https://github.com/Anish25012/stealth/blob/main/docs/installing.md). The Linux build is untested.

**What's new in 0.5.4**

- **A "we've got your request" email is put aside only when that is all it says.** Before, one that also asked for something in words Stealth didn't know ("Confirm your account number") could be put aside without a word to you, and a complaint could follow once the deadline passed. Now every sentence has to be one Stealth knows is harmless, hidden parts of the email included. Anything else goes to Needs you, so you will see more of these emails than before. Before any complaint goes, Stealth also reads again what an earlier version put aside.
- **"Suppressed" is no longer taken for "deleted".** A company that suppresses your data, or adds you to its suppression list, may still hold it. Stealth never records that as deleted or offers it to you as deleted. A request that an earlier version settled only on that word opens again for you to read.
- **"We can only find you by a device ID" has its own status.** It used to be recorded as "no data". Now it says "Can't find you without a device ID", under Optional, with nothing for you to do. Stealth never sends a complaint or writes again because of it. If the reply asks for anything else, or has a line Stealth doesn't know, it goes to Needs you for you to read first. Companies already recorded as "no data" for this reason stay as they are until you choose "Correct it" under Optional.
- **Not caught yet.** A company that plainly refuses and, in the same reply, tells you to ask another company ("we are a service provider: please contact the app developer") can still get a formal complaint on Autopilot, as in 0.5.3.
- **Still held back, for everyone:** filling in a company's web form for you, pressing a confirm button on a page, opening a confirmation link that goes through another site first, and opening a link only because you sent that company's web form lately. Each case still goes to Needs you with the steps.
- **Updating.** If you have 0.3.5 or later on Windows, Stealth offers this version by itself: choose **Install now** when it asks. Your cases, letters and replies are kept. Requests that are already settled stay settled, apart from any that Stealth itself settled on "suppressed" (above). Don't go back to an earlier version once 0.5.4 has run: it may not be able to open your profile.

**Double-click to install. Don't run it as administrator.** If it says access is denied, wait a minute and try again, as your antivirus may still be checking it.

**Windows may show a "Windows protected your PC" warning,** because the installer isn't code-signed yet. To continue, choose **More info**, then **Run anyway**.

**Norton and other antivirus may also block the installer,** sometimes with an "unable to execute file" error, because it's new and unsigned. Don't turn your antivirus off: see [Stealth and antivirus](https://github.com/Anish25012/stealth/blob/main/docs/antivirus.md).
