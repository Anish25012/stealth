# Microsoft sign-in and Google's 100-user limit: research notes

Looked up on 22 December 2026 from Microsoft's and Google's own pages. Nothing here is built:
Stealth has no Microsoft sign-in, and nothing was changed in Google Cloud. Check the pages again
before acting on any of it, because these rules change.

## Microsoft sign-in (Outlook, Hotmail, Live)

**Short answer: it's free, but most people need to give a card to register the app.**

- **Registering the app.** An app that signs in personal Microsoft accounts is registered in
  Microsoft Entra, and the registration has to sit inside a directory (tenant). Registering
  outside a directory ended in June 2024. Microsoft's pages say only paying customers can make a
  new workforce directory; everyone else is sent to the Azure free account, which asks for a
  phone number and a credit or debit card as an identity check. The card isn't charged.
  - [Register an application](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-register-app)
  - [Create a new tenant](https://learn.microsoft.com/en-us/entra/fundamentals/create-new-tenant)
  - [Azure free account FAQ](https://azure.microsoft.com/en-us/free/free-account-faq/)
- **No card is needed if the Microsoft account already has a directory.** Sign in at
  `entra.microsoft.com` and look: if a directory is there, the app can be registered in it.
- **The Microsoft 365 Developer Program isn't a way round it.** Its sandbox now needs a paid
  Visual Studio subscription, partner status or a support contract.
  - [Developer Program FAQ](https://learn.microsoft.com/en-us/office/developer-program/microsoft-365-developer-program-faq)
- **Fewest permissions that work:** Microsoft Graph `Mail.Send` to send, `Mail.Read` to read
  replies, and `offline_access` to stay signed in. `Mail.Read` covers the whole mailbox; there
  is no narrower permission that can read a reply's text (`Mail.ReadBasic` leaves out the body).
  IMAP and SMTP with OAuth also work for Outlook.com but give wider access, not narrower.
  - [Graph permissions reference](https://learn.microsoft.com/en-us/graph/permissions-reference)
- **How a desktop app signs in:** authorisation code with PKCE, a `http://localhost` redirect
  and no client secret. Refresh tokens for this kind of app last 90 days and are replaced each
  time they're used.
  - [Authorisation code flow](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-auth-code-flow)
  - [Refresh tokens](https://learn.microsoft.com/en-us/entra/identity-platform/refresh-tokens)
- **What people would see.** One person on their own can't become a verified publisher: that
  needs a Microsoft partner account, a work account and a custom domain. So the consent screen
  would say "Unverified". No limit on the number of personal-account users is documented.
  - [Publisher verification](https://learn.microsoft.com/en-us/entra/identity-platform/publisher-verification-overview)
- **Sending limits.** Outlook.com limits how many people an account can email in a day, with
  lower limits for accounts that don't pay and for new accounts, and a separate limit for people
  never emailed before. Stealth's first letters all go to new recipients, so batches would have
  to stay small.
  - [Sending limits in Outlook.com](https://support.microsoft.com/en-us/office/sending-limits-in-outlook-com-279ee200-594c-40f0-9ec8-bb6af7735c2e)
- **App passwords.** Outlook.com stopped accepting basic sign-in on 16 September 2024, which is
  why Stealth can't use an app password there.
- **Microsoft's API terms** ask for the fewest permissions, a privacy statement that links to
  `https://account.live.com/consent/Manage`, and no advertising use of the data.
  - [Microsoft APIs Terms of Use](https://learn.microsoft.com/en-us/legal/microsoft-apis/terms-of-use)

**Not confirmed:** whether a free trial "external" directory can hold an app for personal
accounts; Graph's rate limits for Outlook.com; the exact sending limits for accounts that don't
pay.

**If this is ever built, the part only the maintainer can do:** check for a directory at
`entra.microsoft.com` (or make an Azure free account), register an app for "Personal Microsoft
accounts only" as a public client with the redirect `http://localhost`, add the delegated Graph
permissions `Mail.Send`, `Mail.Read` and `offline_access`, and pass on the application (client)
ID. There is no secret to keep.

## Google's 100-user limit

Stealth's Google sign-in is an unverified app under Google's limited-audience rule.

- **The limit is 100 new users over the whole life of the Google Cloud project.** It can't be
  reset or raised, and people who later remove Stealth's access still count.
  - [Unverified apps](https://support.google.com/cloud/answer/15549945)
- **Where to see the count:** Google Cloud console, Google Auth Platform, **Audience**. Only the
  project's owner can see it, so it isn't recorded here.
- **Why the limit applies:** `gmail.readonly` is a restricted scope and `gmail.send` is a
  sensitive one.

What could be done about it, none of it started:

| Option | For | Against |
|---|---|---|
| Stay as it is | No work. Fine for family and friends | Stops for good at 100 people |
| App password instead of Google sign-in (already in Stealth) | No limit | Needs 2-Step Verification; some antivirus blocks the mail ports |
| Each person makes their own Google client | No limit, no warning screen | Far too fiddly for most people |
| Narrower permissions | Would avoid the restricted scope | Reading replies needs it, so it doesn't work |
| Google's verification | Removes the limit and the warning | A privacy policy on the site's domain, a demo video and a review. The yearly security assessment is only required when Gmail data goes through a server, which Stealth's doesn't, so it probably wouldn't apply |

- [Restricted scope verification](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification)
