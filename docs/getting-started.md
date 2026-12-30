# Getting started with Stealth

This guide is for setting Stealth up on a Windows PC, for yourself or for someone in your family.
It takes about 15 minutes. You don't need to know anything technical.

**What Stealth does.** It writes to companies that collect and sell people's details (data
brokers, people-search sites, marketing lists) and tells them, under UK data protection law, to
delete yours. It keeps track of who replied, chases the ones who didn't, and helps you complain to
the Information Commissioner's Office (ICO) when a company ignores the law. It runs on your own
computer: there's no account, and nothing about you goes anywhere except in the letters to those
companies. Without Autopilot, every letter waits for your OK. With Autopilot on, Stealth sends
letters by itself.

## Before you start

You need:

- **A Windows 10 or 11 PC.** Macs aren't supported yet.
- **A Gmail, Yahoo or iCloud email address** for the letters to come from. Outlook and Hotmail
  addresses don't work, because Microsoft no longer lets apps sign in with a password. If that's
  the only email you have, make a free Gmail just for Stealth. That has an upside: companies'
  replies go there and stay out of your main inbox. Put your main address in the **Details** step
  anyway, so companies can find the records they hold under it.
- **For Gmail, nothing else.** You sign in with Google in your web browser, so Stealth never
  sees your Google password. **For Yahoo or iCloud, an app password**: a separate password just
  for Stealth, so it never sees your real one. Step 3 below shows how to make one.
- **Somewhere safe to write down a recovery code**: paper, or a password manager.

## 1. Download and install

1. Go to the [Releases page](https://github.com/Anish25012/stealth/releases) and open the newest
   release. Don't use one marked "broker-list": that's the company list, not the app.
2. Under **Assets**, download `Stealth-…-windows-setup.exe`.
3. Double-click it.

**Windows may say "Windows protected your PC".** Stealth is free and isn't code-signed (a signing
certificate costs hundreds of pounds a year), so Windows doesn't recognise the publisher yet.
Choose **More info**, check it says the app is `Stealth-…-windows-setup.exe`, then choose
**Run anyway**. [Installing Stealth](installing.md) explains why, and how to check the download is
genuine first.

**Norton, Avast or another antivirus may warn about it too.** See
[Stealth and antivirus](antivirus.md).

The installer doesn't need administrator rights. It puts Stealth in your Start menu and opens it.

## 2. Try the demo (optional)

The welcome screen offers **Try the demo**. It shows Stealth working with made-up people and
companies, and sends nothing anywhere. Choose **Leave the demo** at the top when you're done.

## 3. Set it up

On the welcome screen, choose **Get started**. There are six steps.

**Who it's for.** Yourself, or someone else. If it's someone else, Stealth records how they agreed
to it, because the letters are written in their name. Only set it up for someone who has agreed.

**Details.** Their full name, any other names they've used, every email address companies might
have (old ones too), home addresses (current and past, with postcodes) and phone numbers. Also
where they live: leave this as United Kingdom. The more you add, the more records companies can
find. These details stay on this computer and only go into the letters sent to those companies.

**Email.** For Gmail, choose **Sign in with Google**. Your web browser opens Google's own
sign-in page:

1. Choose the Google account the letters should come from.
2. Google says **"Google hasn't verified this app"**. Stealth is a free project for family and
   friends, so it hasn't paid for Google's review. Choose **Advanced**, then **Go to Stealth**.
3. Tick **both** boxes (send email, and view your email), then choose **Continue**.
4. Go back to Stealth. It moves on by itself.

Stealth can send your letters (the ones you approve, or by itself with Autopilot on) and read your
inbox to spot replies. It can't change or delete anything. To take its access away later, go to
<https://myaccount.google.com/connections>. More in [Signing in with Google](google-sign-in.md).

For Yahoo, iCloud or another provider (or Gmail, if you'd rather), choose it and enter an app
password instead. To make one for Gmail: turn on 2-Step Verification, go to
<https://myaccount.google.com/apppasswords>, type "Stealth" as the name, choose **Create**, and
paste the 16-letter password Google shows. Stealth checks it can sign in and read the inbox before
saving anything.

Either way, the sign-in is kept in Windows Credential Manager, not in Stealth's own files.

**Recovery code.** Write it down or save it in a password manager, somewhere other than this
computer. If Windows is ever reinstalled, it's the only way to open Stealth's records again.
Nobody from Stealth will ever ask for it.

**Companies.** About 75 UK-relevant companies are ticked. You can untick any. "Also write to … more"
adds hundreds of mainly US companies where it's less clear UK law reaches them: it's off by
default, and turning it on shares only the person's name and email with them.

**Finish.** Stealth writes every letter, but **sends none of them yet**.

## 4. Approve the letters

Stealth opens **Waiting for your OK**. Without Autopilot, every letter waits there for your OK.
Read a few letters: they quote the law and give the company a date to reply by. Choose **Approve
and send** for the ones you're happy with.

With Autopilot on (the default for new profiles), Stealth sends the letters to your main list by
itself, from the day after setup, and only the other letters wait for your OK. To approve every
letter yourself, switch Autopilot off in **Settings**.

Stealth sends at most 40 a day, spaced out, so the email account isn't flagged for sending in
bulk. The rest go on the following days by themselves.

A few companies only accept requests through their own website. These appear under **Needs you**,
with a link to the form. Fill it in, then choose **I've filled in their form** so Stealth starts
the clock.

Stealth can fill these forms in and show you a picture before anything is sent, but that is held
back until it has passed a further safety check. When it arrives, this is how it will work:

- While the form is being filled in and shown to you, its browser window is cut off from the
  internet, so nothing typed can leave before you choose **Send it**.
- After that, one submission may go, to that company only, and only if it matches what you saw.
- If their page doesn't clearly say your request arrived, Stealth says **This may have gone**.
  Check for an email from them, then choose **It went** or **It didn't go**. Stealth won't try
  again unless you say it didn't go.
- You always do robot checks, ID, photos, signatures, payments and accounts yourself.

## 5. Let it run

Once a day (9am, unless you change it in **Settings**), Stealth:

- reads new replies in the inbox (it only reads, and never deletes or moves your email). If there
  is more than it can read in one go, it says so, reads the rest next time, and complains to nobody
  until it has;
- records clear answers, like "we've deleted your data", by itself (in a Gmail mailbox, only when
  Gmail confirms who sent them);
- with **Autopilot** on (the default for new profiles), sends first letters in daily batches
  within your limit, repeat requests, and formal complaints to companies that miss their deadline
  or refuse, and opens "click to confirm your request" links that lead straight to the company's own
  website, if Gmail confirms who sent the email, it answers Stealth's letter and nothing about the
  link or its page is in doubt (with another kind of mailbox, those links wait for you, and a
  confirmation email for a web form you filled in yourself is always left for you), and, once
  per request, answers a general ID request with polite pushback, sends your
  details when a company asks for more, and chases a reply that only says you've been
  unsubscribed, all listed under **Sent automatically**. Settings › Autopilot › **Start first
  letters on** holds new letters until a date you choose;
- with Autopilot off, lists any company that missed its one-month deadline under **Needs you**,
  with a formal complaint ready for you to send, and sends only letters you've approved;
- asks companies again every two or three months, because brokers re-list people.

Even on Autopilot, ID documents, ICO complaints and replies it can't read stay with you. So do web
forms, unless **Settings › Web forms** is set to **Fill them in and send**, which only runs while
Autopilot is on (form filling is held back in this version). If the computer was off at 9am, it
catches up soon after it's next on. Turn on **Start with Windows** in Settings so this happens even if nobody opens
Stealth. Its icon sits in the system tray (by the clock), and it pops up a notice when something
needs you.

## 6. When something needs you

**Needs you** in the sidebar shows everything waiting for a person:

- **A reply Stealth couldn't be sure about.** It shows its best guess. Read the reply and confirm
  what it meant. If it says the email failed its sender checks, it may not be from the company.
- **A link to confirm your request.** Stealth shows its address as text when it can. Once you've used
  it, choose **I've confirmed it myself with the link they sent**.
- **An email that says your letter didn't arrive.** If Stealth can't match it to your letter, it asks
  you whether it's right, and writes nothing to that company until you answer.
- **A company that wrote again after it was settled.** It's under **Optional**. Nothing changes
  because of it, and it goes once you've opened the email.
- **A company asking for ID.** Stealth drafts a polite reply explaining that ID isn't normally
  needed to stop marketing. You don't have to send a passport or driving licence.
- **Ready for the ICO.** A company had its deadline and a formal complaint and still didn't put it
  right. Choose **Download ICO complaint**, then submit it on the
  [ICO's website](https://ico.org.uk/make-a-complaint/) with the evidence Stealth saved.

## Everything else

- **Reports** has a month-by-month chart, a monthly report you can save as a PDF, and the evidence
  for every company.
- **Requests** lists every request with its reference, last update and status, with filters,
  search and sorting. **Data brokers** lists every company with its risk to you and its record
  with you, each rated by a simple rule the page explains.
- **Exposure** shows your exposure score and how it's worked out, and helps you search
  people-search sites for yourself. Stealth opens your own browser in a
  separate, empty window, you do the searching, and it saves what the page showed as evidence.
- **Phone view** (in Settings) lets you look at Stealth from a phone on the same Wi-Fi for 30
  minutes, read-only. The phone's browser warns about the certificate once; that's expected.
- **Updates.** Stealth checks GitHub when it starts and once a day. When a new version is out, it
  asks before downloading the installer, checks it's genuine and opens it: your records are kept.
  The list of companies updates by itself, and only if it's signed by the project. You can turn
  these checks off in **Settings** › **Updates**.
- **More than one person** can be set up on one computer, each kept separately: **Settings** ›
  **People**.

## If something goes wrong

- Error screens have a **Copy details** button. The details have personal information removed,
  so you can paste them to whoever is helping you, or into a
  [GitHub issue](https://github.com/Anish25012/stealth/issues).
- **"Stealth is no longer signed in to Google"?** That happens if the Google password changes,
  Stealth's access is removed, or Stealth isn't used for six months. Go to **Settings** ›
  **Email** › **Sign in with Google again**.
- A company's address bounced? Its page has a link to report it, so the list gets fixed for
  everyone.
- Stealth's records live in `%LOCALAPPDATA%\Stealth`, encrypted. Uninstalling the app (Windows
  **Settings** › **Apps**) leaves them in place, so reinstalling picks up where you left off.

This isn't legal advice. Stealth helps you use rights you already have; read what it sends.
