# Providers

metomail works with any IMAP server. Large providers need a few settings on
their side first. If yours is missing here, the generic guess (`imap.<your
domain>`, port 993) plus the connection test usually gets you there; please
report what worked in an issue ([CONTRIBUTING.md](../CONTRIBUTING.md#ways-to-help)).

| Provider | IMAP | SMTP | What to do first |
|---|---|---|---|
| **Gmail / Google Workspace** | imap.gmail.com:993 | smtp.gmail.com:465 | Turn on 2-step verification and create an [app password](https://myaccount.google.com/apppasswords). Experimental: [sign in with Google](oauth.md) with your own OAuth client. |
| **Fastmail** | imap.fastmail.com:993 | smtp.fastmail.com:465 | Create an app password with IMAP and SMTP access. |
| **iCloud Mail** | imap.mail.me.com:993 | smtp.mail.me.com:587 (STARTTLS) | Create an [app-specific password](https://account.apple.com). |
| **Yahoo / AOL** | imap.mail.yahoo.com:993 | smtp.mail.yahoo.com:465 | Generate an app password in account security. |
| **mailbox.org** | imap.mailbox.org:993 | smtp.mailbox.org:465 | Your normal password (or an app password if you use 2FA). |
| **Posteo** | posteo.de:993 | posteo.de:465 | Your normal password. |
| **GMX / WEB.DE** | imap.gmx.net / imap.web.de:993 | port 587 (STARTTLS) | Enable IMAP access in the web settings. |
| **Zoho, Yandex, Mail.ru** | presets included | | App password recommended. |
| **Proton Mail** | 127.0.0.1:1143 (STARTTLS) via [Proton Mail Bridge](https://proton.me/mail/bridge) | 127.0.0.1:1025 | Run Bridge where metomail can reach it; use the Bridge password. |
| **Your own server** (Dovecot, Cyrus, Stalwart…) | usually your host:993 | your host:465 or 587 | Nothing special. |
| **Outlook.com / Microsoft 365** | — | — | Not supported yet: Microsoft requires OAuth2 sign-in, which metomail has for Google only so far. Planned. |
| **Tuta** (tuta.com, tutanota.com, …) | — | — | No IMAP or SMTP. Keep a **local archive** and import the mail export of Tuta's desktop app into it, again whenever you like: [import.md](import.md). Read-only: it cannot send as Tuta. |

## How folders are understood

Folder roles (Sent, Drafts, Trash, Spam, Archive) come from the server's
RFC 6154 *SPECIAL-USE* flags. Servers that advertise none are matched by
common folder names in several languages.

**Gmail** is different: every message lives in *All Mail* and the other
"folders" are labels. metomail detects this and syncs Inbox, Sent, Drafts,
Spam, Trash and All Mail, then imports your labels without downloading a
copy per label. Archiving removes the Inbox label, as in Gmail; labels you
add here are written back to Gmail.

For other servers, labels added in metomail are local tags (plain IMAP has no
labels); use *Move to* to file messages into server folders.

## Sent mail

metomail saves a copy of each message you send in the account's Sent folder.
Gmail does this itself, so the copy is skipped for Gmail; turn it off in
Settings → Accounts for any other provider that files sent mail on its own.
