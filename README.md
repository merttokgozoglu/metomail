<div align="center">

# metomail

**Your email, on your own disk.**<br>
A self-hosted, Gmail-style webmail that keeps a complete local copy of every
IMAP account and searches all of it in milliseconds.

[![CI](https://github.com/merttokgozoglu/metomail/actions/workflows/ci.yml/badge.svg)](https://github.com/merttokgozoglu/metomail/actions/workflows/ci.yml)
[![License: AGPL v3](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![Container](https://img.shields.io/badge/ghcr.io-metomail-2496ED?logo=docker&logoColor=white)](https://github.com/merttokgozoglu/metomail/pkgs/container/metomail)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/inbox-dark.png">
  <img src="docs/images/inbox-light.png" alt="The metomail inbox" width="900">
</picture>

</div>

---

Your mail provider holds the only searchable copy of years of your life, and
reads it on its terms. metomail mirrors your mailboxes to a machine you
control, indexes them with [notmuch](https://notmuchmail.org), and gives you
a fast, keyboard-driven web interface on top — while staying in two-way sync,
so archiving here archives on your phone too.

- **Any IMAP account.** Gmail, Fastmail, iCloud, Yahoo, mailbox.org, Posteo,
  your own Dovecot — several at once, each isolated in its own index.
- **Local and fast.** Every message lives on your disk as plain Maildir
  files, indexed by Xapian. Searches over a mailbox of several hundred
  thousand messages come back in tens of milliseconds, in Gmail's syntax.
- **Two-way sync.** Read, star, archive, delete and move here; the changes
  reach the server (and from there every other client) within seconds.
  Changes made elsewhere come back the same way. Gmail labels sync too; other
  servers have no labels, so labels you add there stay in metomail.
- **Private by default.** Remote images and tracking pixels are blocked until
  you allow a sender. Message HTML is rendered in a script-less sandbox. No
  analytics, no external calls, no account with us — there is no us.
- **Yours to keep.** If a provider closes your account or deletes old mail,
  your archive is still a folder of standard files you can back up, grep, or
  open with any Maildir client.
- **One command.** The installer sets up the container on Linux, macOS or
  Windows and opens the browser on the setup page. No config files to edit.

## Quick start

**Linux and macOS:**

```bash
curl -fsSL https://github.com/merttokgozoglu/metomail/releases/latest/download/install.sh | sh
```

**Windows** (PowerShell):

```powershell
irm https://github.com/merttokgozoglu/metomail/releases/latest/download/install.ps1 | iex
```

The installer uses Docker or Podman (and offers to install Podman if you have
neither), starts metomail on <http://localhost:9700> and opens it with the
one-time setup code filled in: choose a password and add your first account.
Run it again to update. Options, uninstalling and what it does:
[docs/install.md](docs/install.md).

**With Docker Compose** instead:

```bash
curl -O https://raw.githubusercontent.com/merttokgozoglu/metomail/main/docker-compose.yml
docker compose up -d --wait
docker compose exec metomail metomail setup-code
```

Open <http://localhost:9700> and enter that code. On a remote server, reach it
through an SSH tunnel first: `ssh -L 9700:127.0.0.1:9700 you@server`.

The first sync of a large mailbox can take a while; mail shows up as it
arrives, inbox first.

> **Gmail, iCloud, Yahoo, Fastmail** and most large providers require an
> **app password** for IMAP. See [docs/providers.md](docs/providers.md).
> Gmail and Google Workspace can also [sign in with Google](docs/oauth.md)
> (experimental) instead, with an OAuth client from your own Google Cloud
> project.

To reach metomail from other devices, put it behind a TLS reverse proxy —
[docs/deployment.md](docs/deployment.md) has a five-line Caddy example.

## Features

| | |
|---|---|
| **Search** | Gmail syntax: `from:` `to:` `subject:` `is:unread` `has:attachment` `label:` `in:` `larger:5M` `newer_than:7d` `after:2024/01/31` `-term` `"exact phrase"` `{a b}` `OR`, and more ([full list](docs/search.md)) |
| **Reading** | Conversation and message views, inline images, calendar invitations, attachments, "download original" |
| **Organizing** | Archive, delete, spam, star, read/unread, labels, move between folders, multi-select, undo |
| **Writing** | Compose, reply, reply all, forward with attachments, per-account signatures, local draft autosave |
| **Accounts** | Many accounts with a switcher; provider presets; connection test with readable errors |
| **Keyboard** | `j` `k` `o` `u` `e` `#` `!` `s` `x` `l` `c` `r` `a` `f` `/` — press `?` in the app |
| **Privacy** | Remote content blocked by a Content-Security-Policy inside the message frame; per-sender and per-domain allow lists |
| **Translation** | Optional, through your own [LibreTranslate](https://libretranslate.com) server; off unless configured |
| **Look** | Light, dark and automatic themes |

<p align="center">
  <img src="docs/images/thread-dark.png" alt="A conversation with a calendar invitation, in dark mode" width="900">
</p>

## How it works

```
             ┌──────────── one container ─────────────┐
 IMAP ◀────▶ │ mbsync ─▶ Maildir ─▶ notmuch (Xapian) │ ◀──▶ browser
 server      │     ▲                       │          │
             │     └── metomail (FastAPI) ─┘          │
 SMTP ◀───── │          sends, queues changes          │
             └─────────────────────────────────────────┘
```

- **[mbsync](https://isync.sourceforge.io)** mirrors each IMAP folder to a
  local Maildir folder and back; a flag set locally becomes an IMAP flag.
- **Moves and deletions happen on the server first**, as single IMAP
  operations (`UID MOVE`), and mbsync then mirrors the result. The server
  never drops an original before its copy exists.
- **[notmuch](https://notmuchmail.org)** indexes the Maildir with Xapian and
  answers every query. One database per account keeps accounts isolated.
- **metomail** translates Gmail search syntax, keeps tags such as `inbox` and
  `spam` in step with folders, queues your actions for the sync worker, and
  serves the React UI. Gmail's label model is handled natively: labels are
  imported through Gmail's IMAP extensions rather than downloaded once per
  label.

More in [docs/architecture.md](docs/architecture.md).

## Documentation

- [Deployment](docs/deployment.md) — reverse proxy, TLS, backups, upgrades
- [Configuration](docs/configuration.md) — every environment variable
- [Installing](docs/install.md) — the installer, its options, how it was tested
- [Providers](docs/providers.md) — app passwords and provider notes
- [Signing in with Google](docs/oauth.md) — OAuth client setup and how it works
- [Search syntax](docs/search.md)
- [Architecture](docs/architecture.md)
- [Development](docs/development.md) — run it locally, tests, the dev stack
- [Security model](SECURITY.md)

## FAQ

**How is this different from Roundcube or SnappyMail?**
Those are IMAP clients: every search and every folder view is a request to
your mail server. metomail keeps the mail itself and searches locally, which
is what makes full-history search instant, works when the provider is slow,
and leaves you with a copy you own.

**Can I use it with Thunderbird or my phone at the same time?**
Yes. The server stays the source of truth for everyone; metomail syncs both
ways like any other client.

**Is it multi-user?**
No. One metomail instance serves one person, with as many mail accounts as
they like. Run one instance per person.

**What about Outlook / Microsoft 365?**
Microsoft only allows OAuth2 for IMAP. metomail signs in with OAuth2 to
Google so far; Microsoft is next.
It is the top item on the roadmap.

**Does it send my mail anywhere?**
No. metomail talks to your IMAP and SMTP servers and, only if you configure
it, to a translation server of your choice. Nothing else.

## Roadmap

- OAuth2 sign-in for Microsoft 365 / Outlook.com (Google is done)
- Unified inbox across accounts
- Server-side drafts and scheduled send
- Push (IMAP IDLE) instead of interval polling
- Installable PWA and a mobile layout

## Contributing

Bug reports, provider reports ("works with X") and pull requests are welcome.
Start with [CONTRIBUTING.md](CONTRIBUTING.md); security issues go to
[SECURITY.md](SECURITY.md).

## License

[GNU Affero General Public License v3.0 or later](LICENSE). You may run,
study, change and share metomail; if you offer a modified version to others
over a network, you must offer them its source too.
