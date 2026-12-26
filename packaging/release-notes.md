Windows: download Stealth-0.5.2-windows-setup.exe. See [Installing Stealth](https://github.com/Anish25012/stealth/blob/main/docs/installing.md). The Linux build is untested.

**What's new in 0.5.2**

- **Pages open at once.** With many companies, every page used to ask the database the same questions again for each one, so the app slowed down as your list grew: Data brokers took over a second with 150 companies. Each page now asks a fixed, small number of questions however many companies you have. On the test laptop, with 150 made-up companies and a few months of history, changing page took about half a second before and takes about a tenth of a second now.
- **Changing pages feels like an app, not a website.** The sidebar stays where it is and only the content changes. A click shows at once which page you chose. Going back is instant and returns you to where you had scrolled to. Nothing about this is kept in a cache on disk, and the app's security rules for pages are as strict as before.
- **A daily check no longer slows the screen.** Pages open at about the same speed while Stealth is checking for replies or sending letters.
- **Your details opens quickly.** It used to read every letter you had sent each time you opened it.
- **Still held back, for everyone:** filling in a company's web form for you, pressing a confirm button on a page, opening a confirmation link that goes through another site first (an email service's tracking address, as HubSpot's are), and opening a link only because you sent that company's web form lately. Independent reviewers attacked each of these again and none passed, so each still goes to Needs you with the steps. For web forms there is a second reason: Stealth opened the form page of every company on the main list (reading only, typing nothing) and its form reader could complete none of them; most of the listed addresses turned out to be privacy policies or home pages, and need checking by hand first. Stealth still puts no link from an email on a button.
- **Updating.** If you have 0.3.5 or later on Windows, Stealth offers this version by itself: choose **Install now** when it asks. Your cases, letters and replies are kept, and nothing about what Stealth sends or how it reads replies changes in this version. If you are updating from 0.5.0 or earlier, see the notes for 0.5.1 as well: the first check may take longer than usual, and you shouldn't go back to 0.5.0 afterwards.

**Double-click to install. Don't run it as administrator.** If it says access is denied, wait a minute and try again, as your antivirus may still be checking it.

**Windows may show a "Windows protected your PC" warning,** because the installer isn't code-signed yet. To continue, choose **More info**, then **Run anyway**.

**Norton and other antivirus may also block the installer,** sometimes with an "unable to execute file" error, because it's new and unsigned. Don't turn your antivirus off: see [Stealth and antivirus](https://github.com/Anish25012/stealth/blob/main/docs/antivirus.md).
