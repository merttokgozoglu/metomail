# Signing in with Google (OAuth 2.0)

> **Experimental.** Google sign-in is tested end to end against a fake Google
> token endpoint and a Dovecot server speaking XOAUTH2, but has not yet been
> run against Google itself. App passwords remain the default and the
> recommended way. If you try it, please report how it went in an issue
> ([CONTRIBUTING.md](../CONTRIBUTING.md) says where).

A Gmail or Google Workspace account can sign in to metomail either with an
[app password](providers.md) or with Google sign-in. Google sign-in needs no
2-step-verification app password, can be revoked from your Google Account
like any other app, and keeps working where an administrator has turned app
passwords off.

metomail does not ship an OAuth client of its own: you create one, once, in
your own Google Cloud project. It takes about ten minutes and costs nothing.

## 1. Create the OAuth client

In the [Google Cloud console](https://console.cloud.google.com/):

1. **Create a project** (or pick one), e.g. "metomail".
2. **Google Auth platform → Branding** (formerly *OAuth consent screen*):
   app name "metomail", your address as the support and developer contact.
3. **Audience**:
   - *Google Workspace, your own domain*: choose **Internal**. Nothing else to
     do here, and the 7-day limit below does not apply.
   - *Personal Gmail* (`@gmail.com`): choose **External**, add your address
     under **Test users → Add users**, then **Publish app** so the status is
     **In production**. Read [the 7-day trap](#the-7-day-trap) below before
     you skip this.
4. **Data Access → Add or Remove Scopes**: add `https://mail.google.com/`
   (shown as "Read, compose, send and permanently delete all your email from
   Gmail"). IMAP and SMTP accept no narrower scope. If it is not in the list,
   paste it into the box for adding scopes manually, or enable the **Gmail
   API** (APIs & Services → Library) first; IMAP and SMTP do not call the API
   itself.
5. **Clients → Create Client**: application type **Desktop app**, any name.
   Copy the **client ID** and the **client secret**.

No redirect URI needs to be registered: Desktop clients may redirect to any
port on `localhost` / `127.0.0.1`, which is all metomail uses.

## 2. Give it to metomail

Either in the web UI, **Settings → Accounts → Google sign-in**: paste the
client ID and secret and save. They are stored in
`<data>/oauth/google.json` (mode 0600); the secret is never shown again.

Or in the environment, which takes precedence and makes the UI read-only:

```bash
METOMAIL_GOOGLE_CLIENT_ID=1234-abc.apps.googleusercontent.com
METOMAIL_GOOGLE_CLIENT_SECRET=GOCSPX-...
```

Google itself says a Desktop client's secret cannot be kept confidential;
metomail treats it as a secret anyway (0600 files, never in the API, the
database or logs).

## 3. Sign in

**Add account**, enter your Gmail address, **Sign in with Google**, choose the
account and allow access. What happens next depends on the address you opened
metomail at:

- **`http://localhost:…` or `http://127.0.0.1:…`** — on the same machine, or
  through an SSH tunnel such as `ssh -L 9700:localhost:9700 server` — Google
  sends you straight back to metomail and the account is added.
- **Anywhere else** (a reverse proxy with your own domain, a LAN address):
  metomail shows a link to Google's sign-in page. Open it, allow access, and
  the tab ends on a page that cannot be reached, at
  `http://127.0.0.1:41771/?state=…&code=…`. That is expected. Copy the whole
  address from the address bar, paste it into the box metomail shows, and
  press **Finish sign-in**.

The address carries a one-time code. It is useless on its own: metomail uses
PKCE, so the code only works together with a secret that never left the
metomail server, and only once.

An existing account that uses an app password switches in **Settings →
Accounts → Switch to Google sign-in**, and back with **Switch to app
password**. You must sign in as the same Google account; mail, folders and
sync state stay as they are. An account that sends through another SMTP
server (a relay) cannot switch: a Google token only ever goes to Google's own
servers (`imap.gmail.com`, `smtp.gmail.com`), encrypted, and only to a server
that offers XOAUTH2.

## When the sign-in stops working

Google invalidates a sign-in when you revoke metomail's access
([Google Account → Security → Third-party access](https://myaccount.google.com/connections)),
change your Google password, leave it unused for six months, or when the
client is deleted. Sync then stops with *"Google no longer accepts metomail's
sign-in for this account"*; **Settings → Accounts → Sign in with Google
again** fixes it without downloading anything again.

### The 7-day trap

An **External** app whose publishing status is still **Testing** gets refresh
tokens that **expire after 7 days**: everything works for a week, then every
account signed in through it stops. Publish the app (step 3). Google will not
review a personal app; when you sign in it shows *"Google hasn't verified
this app"* — choose **Advanced → Go to metomail (unsafe)**. That warning is
about your own client, which only you use. Unverified apps are limited to
100 users, which a personal server never reaches.

## How it works

- Consent is OAuth 2.0's authorization-code flow with PKCE (S256), offline
  access and the scopes `https://mail.google.com/ openid email`. `openid
  email` tell metomail which Google account consented, so signing in with the
  wrong one is refused instead of syncing another mailbox.
- Google's device flow ("enter this code on another device") would avoid the
  copy-and-paste step, but Google does not allow the Gmail scope in it.
- The refresh token is stored in `<data>/accounts/<id>/oauth.json` (0600),
  together with the client it was issued to, so replacing the server's client
  does not break accounts already signed in. The current access token and its
  expiry are cached in `oauth-token.json` (0600) next to it.
- Access tokens last an hour and are refreshed when less than five minutes
  remain, under a file lock, by whichever needs one first: the sync worker
  before each mbsync run, mbsync itself through its `PassCmd`
  (`metomail oauth-token <account dir>`), the IMAP client for server-side
  moves, or SMTP when sending.
- IMAP and SMTP sign in with SASL `XOAUTH2`. mbsync needs Cyrus SASL's
  XOAUTH2 plugin: the container image includes it; elsewhere install
  `libsasl2-modules-kdexoauth2` (Debian, Ubuntu) or your distribution's
  `cyrus-sasl-xoauth2`.

Microsoft 365 / Outlook.com sign-in is planned for a later release.
