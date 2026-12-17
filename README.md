# metomail

[![CI](https://github.com/merttokgozoglu/metomail/actions/workflows/ci.yml/badge.svg)](https://github.com/merttokgozoglu/metomail/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/merttokgozoglu/metomail)](CHANGELOG.md)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)

metomail is a self-hosted webmail client that keeps a full copy of your
mail on your own disk. It mirrors IMAP accounts to Maildir with mbsync,
indexes them with notmuch, and serves a Gmail-style web interface that reads
and searches that local copy, while archiving, deleting and labelling go back
to the server.

It exists because the only fast way to search years of mail was the
provider's own web app, on the provider's terms. With the mail on a disk you
control, search is a local index lookup, and the archive stays yours if the
account goes away.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/inbox-dark.png">
  <img src="docs/images/inbox-light.png" alt="The metomail inbox with a demo mailbox" width="900">
</picture>

## Install

You need Docker or Podman. metomail is one container (about 350 MB
unpacked, amd64 and arm64) with one data volume, listening on
`127.0.0.1:9700`.

**Installer** (Linux, macOS; Windows with `install.ps1`, see
[docs/install.md](docs/install.md)):

```bash
curl -fsSL https://github.com/merttokgozoglu/metomail/releases/latest/download/install.sh | sh
```

It finds Docker or Podman (and offers to install Podman if neither is
there), starts the container, and opens the browser on the setup page with
the one-time code filled in. Run it again to update.

**Docker Compose:**

```bash
mkdir metomail && cd metomail
curl -fsSLO https://raw.githubusercontent.com/merttokgozoglu/metomail/main/docker-compose.yml
docker compose up -d --wait
docker compose exec metomail metomail setup-code
```

Open <http://localhost:9700>, enter the setup code, choose a password, and
add a mail account. On a remote machine, tunnel first:
`ssh -L 9700:127.0.0.1:9700 you@server`.

Gmail, iCloud, Yahoo and Fastmail want an app password for IMAP;
[docs/providers.md](docs/providers.md) lists what each provider needs. To
use metomail from other devices, put it behind a TLS reverse proxy
([docs/deployment.md](docs/deployment.md) has Caddy and nginx examples).

The first sync downloads every message, Inbox first, and mail appears as it
arrives. Gmail limits IMAP downloads to about 2.5 GB a day, so a mailbox of
tens of gigabytes takes days to weeks to complete.

## What it does

- Any IMAP server, several accounts at once, each with its own Maildir and
  notmuch database. Folder roles come from the server's SPECIAL-USE flags.
  Gmail's All Mail is synced once and labels are read with Gmail's IMAP
  extensions, rather than downloading a copy of each message per label.
- Search in Gmail's syntax (`from:` `to:` `subject:` `is:unread`
  `has:attachment` `label:` `in:` `newer_than:7d` `after:2024/01/31`
  `larger:5M` `-term` `"phrase"` `OR`), translated to notmuch queries
  ([docs/search.md](docs/search.md)). On a mailbox of a few hundred thousand
  messages a page of results takes under 100 ms.
- Two-way sync: read, star, archive, delete, mark as spam, move and undo
  here, and the server has the change within seconds. Changes made in other
  clients come back on the next sync. Gmail labels sync both ways.
- Conversations, inline images, calendar invitations, attachments and the
  original message; compose, reply, reply all and forward with attachments,
  recipient suggestions, per-account signatures.
- Remote images and other remote content blocked until you allow the sender
  or the domain; message HTML in a sandboxed frame without scripts.
- Gmail's keyboard shortcuts (`j` `k` `o` `e` `#` `r` `a` `f` `/`; `?`
  lists them), light and dark themes, a phone layout.
- No other network traffic: metomail talks to your IMAP and SMTP servers,
  to Google's token endpoint if you use Google sign-in, and to a
  LibreTranslate server if you set one up for translating messages.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/thread-dark.png">
  <img src="docs/images/thread-light.png" alt="A conversation with a calendar invitation" width="900">
</picture>

<p>
  <img src="docs/images/compose.png" alt="Replying to a conversation" width="560">
  <img src="docs/images/mobile-inbox.png" alt="The inbox on a phone" width="160">
  <img src="docs/images/mobile-thread.png" alt="A conversation on a phone" width="160">
</p>

## What it does not do

- One person per instance: one login password, any number of mail
  accounts. Run another instance for another person.
- No Outlook.com or Microsoft 365. Microsoft allows only OAuth2 for IMAP,
  and metomail has OAuth2 for Google only, which is experimental and has not
  yet been run against Google itself. App passwords are the default.
- No push. Each account syncs every 5 minutes and right after anything you
  do; IMAP IDLE is not used.
- Drafts are autosaved in the browser that wrote them, not in the server's
  Drafts folder. No scheduled send.
- Labels on servers other than Gmail stay in metomail, since plain IMAP has
  no labels. Use folders if other clients need to see them.
- No unified inbox, filters, address book, calendar, PGP or S/MIME.
  Invitations are shown, not answered.
- A reply you send does not move its conversation up the Inbox as it does
  in Gmail: ordering by whole conversations was 50 to 100 times slower.
- On Windows it runs only in the container (Docker Desktop or Podman, both
  on WSL 2).

## How it works

```
IMAP server ◀── mbsync ──▶ Maildir ──▶ notmuch index (Xapian)
    ▲                                     │
    │ moves and deletions                 ▼
    └───────────────────────────────── metomail (FastAPI) ◀──▶ browser (React UI)
                                          │
SMTP server ◀──── sending ────────────────┘
```

- **mbsync** mirrors each IMAP folder to a Maildir folder and back. Read,
  starred and replied state travel as Maildir flags.
- **Moves and deletions happen on the server first**, as one IMAP command
  each (`UID MOVE`, or copy and expunge where MOVE is missing). mbsync then
  mirrors the result, so a server that refuses a copy never loses the
  original.
- **notmuch** indexes every message with Xapian and answers every list and
  search. Tags such as `inbox` and `spam` are derived from folders after
  each sync, which is how changes from other clients show up.
- **metomail** is one Python process: it schedules syncs, queues your
  actions for the server, translates Gmail queries, and serves the UI.

The details, including how Gmail's label model is mapped, are in
[docs/architecture.md](docs/architecture.md).

## Storage

All state is in the data volume: a SQLite database, account credentials
(mode 0600), and per account a Maildir plus its index. Plan for the size of
your mailbox plus about a sixth for the index. Measured on a 37 GB Gmail
mailbox of 427,000 messages on NVMe: a 6.1 GB index, built from scratch in
53 minutes. Back up the whole volume, index included: labels that exist
only in metomail live there ([docs/deployment.md](docs/deployment.md#backups)).

## Compared with

| | Where your mail is | Search | Runs as |
|---|---|---|---|
| **metomail** | full copy on your server | local notmuch index | one container, web UI, one user |
| **Roundcube**, **SnappyMail** | on the IMAP server | the server's IMAP SEARCH | PHP web app, many users |
| **aerc**, **alot**, **neomutt** with notmuch | your Maildir, synced by you | local notmuch index | terminal client on one machine |
| **Thunderbird** | optional offline copy per device | its own local index | desktop app |

Roundcube and SnappyMail are mature and multi-user, with address books,
Sieve filters and PGP; how fast they search depends on the mail server.
The notmuch clients share metomail's storage model and are more
scriptable, but you assemble mbsync, notmuch and sending yourself and read
mail in a terminal. Thunderbird does far more (calendar, contacts,
OpenPGP, filters) but each device keeps its own copy. metomail is for one
person who wants that local copy and search on a server, reachable from any
browser including a phone.

## Configuration

Environment variables; everything else (accounts, password, preferences)
is set in the web UI. The ones most installs touch:

| Variable | Default | |
|---|---|---|
| `METOMAIL_SYNC_INTERVAL` | `300` | seconds between background syncs; `0` syncs only after your actions |
| `METOMAIL_TRUSTED_PROXIES` | loopback and the Docker host | proxies whose `X-Forwarded-*` headers are believed |
| `METOMAIL_TRANSLATE_URL` | unset | a LibreTranslate server; enables translation |
| `METOMAIL_LOG_LEVEL` | `info` | `debug`, `info`, `warning`, `error` |

All of them, the data directory layout and the command line:
[docs/configuration.md](docs/configuration.md).

## Documentation

[Installing](docs/install.md) ·
[Deployment, TLS, backups](docs/deployment.md) ·
[Configuration](docs/configuration.md) ·
[Providers](docs/providers.md) ·
[Google sign-in](docs/oauth.md) ·
[Search syntax](docs/search.md) ·
[Architecture](docs/architecture.md) ·
[Development](docs/development.md) ·
[Changelog](CHANGELOG.md)

## Contributing

The project lives at <https://github.com/merttokgozoglu/metomail>: issues,
releases and the container image (`ghcr.io/merttokgozoglu/metomail`). It
also builds and releases on GitLab with the included `.gitlab-ci.yml`.

Reports of the form "works with provider X" or "fails with X like this"
help most. For code, a development stack with a real Dovecot server is one
command:

```bash
make dev       # metomail on http://localhost:19700 and a Dovecot test server
make seed      # a fictional mailbox on that server for demo@metomail.test
make lint test
```

Then add the account as [docs/development.md](docs/development.md)
describes, and read [CONTRIBUTING.md](CONTRIBUTING.md). Please report
security problems privately, as [SECURITY.md](SECURITY.md) explains; it
also has the threat model.

## License

[AGPL-3.0-or-later](LICENSE). You can run, change and share metomail; if
you let others use a modified version over a network, offer them its source.
