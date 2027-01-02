<p align="center">
  <img src="frontend/public/favicon.svg" alt="" width="64">
</p>

<h1 align="center">metomail</h1>

<p align="center">
  Self-hosted webmail that keeps a full copy of your mail on your own disk<br>
  and searches it locally, in a Gmail-style interface.
</p>

<p align="center">
  <a href="https://github.com/merttokgozoglu/metomail/actions/workflows/ci.yml"><img src="https://github.com/merttokgozoglu/metomail/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="CHANGELOG.md"><img src="https://img.shields.io/github/v/release/merttokgozoglu/metomail" alt="Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue.svg" alt="License: AGPL-3.0"></a>
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#a-tour">Tour</a> ·
  <a href="#agents">Agents</a> ·
  <a href="#compared-with">Compared with</a> ·
  <a href="docs/">Docs</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/inbox-dark.png">
  <img src="docs/images/inbox-light.png" alt="The metomail inbox with a demo mailbox" width="100%">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme/at-a-glance-dark.svg">
  <img src="docs/images/readme/at-a-glance-light.svg" alt="71 ms for a page of search results on a 431,000-message mailbox; a 6.1 GB index for 37 GB of mail; 1,263 tests on every change, 68 in a real browser; one container for amd64 and arm64" width="100%">
</picture>

metomail mirrors your IMAP accounts to Maildir with mbsync, indexes them
with notmuch, and serves a web interface that reads and searches that local
copy. Archiving, deleting and labelling go back to the server. It exists
because the only fast way to search years of mail was the provider's own web
app, on the provider's terms; with the mail on a disk you control, search is
a local index lookup, and the archive stays yours if the account goes away.

## Install

You need Docker or Podman. metomail is one container (about 350 MB, amd64
and arm64) with one data volume, listening on `127.0.0.1:9700`.

```bash
curl -fsSL https://github.com/merttokgozoglu/metomail/releases/latest/download/install.sh | sh
```

| | |
|---|---|
| **1 · Start it** | Run the line above. It finds Docker or Podman (offers to install Podman), starts the container and opens the setup page.<br><sub>Windows: [`install.ps1`](docs/install.md).</sub> |
| **2 · Claim it** | Enter the one-time setup code the installer shows and choose a password.<br><sub>Only someone with that code can claim a fresh instance.</sub> |
| **3 · Add mail** | Add an IMAP account. Gmail, iCloud, Yahoo and Fastmail want an [app password](docs/providers.md).<br><sub>The first sync downloads everything, inbox first; mail shows up as it arrives.</sub> |

<details>
<summary>Docker Compose instead of the installer</summary>

```bash
mkdir metomail && cd metomail
curl -fsSLO https://raw.githubusercontent.com/merttokgozoglu/metomail/main/docker-compose.yml
docker compose up -d --wait
docker compose exec metomail metomail setup-code
```

Open <http://localhost:9700>. On a remote machine, tunnel first
(`ssh -L 9700:127.0.0.1:9700 you@server`) or put it behind a TLS reverse
proxy: [docs/deployment.md](docs/deployment.md) has Caddy and nginx
examples. Run the installer again, or `docker compose pull && docker compose up -d`, to update.
</details>

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme/how-it-works-dark.svg">
  <img src="docs/images/readme/how-it-works-light.svg" alt="mbsync mirrors the IMAP server to a local Maildir, notmuch indexes it, metomail serves lists and search from the index to the browser, and applies archive, delete and move on the server first" width="100%">
</picture>

- **Reading is local.** mbsync mirrors every folder to Maildir; notmuch and
  Xapian answer every list and search. Read, starred and replied state travel
  as Maildir flags.
- **Writing goes to the server first.** Archive, delete and move are single
  IMAP commands (`UID MOVE`, or copy and expunge where MOVE is missing).
  mbsync then mirrors the result, so a server that refuses a change can never
  cost the original.
- **Gmail is handled natively.** All Mail is synced once and labels are read
  with Gmail's IMAP extensions, instead of one copy of a message per label.

What happens when you press <kbd>e</kbd> to archive:

```mermaid
sequenceDiagram
    actor You
    participant UI as Web UI
    participant M as metomail
    participant S as Mail server
    participant L as Maildir + notmuch
    You->>UI: e (archive)
    UI->>M: archive this conversation
    M->>L: tag it archived at once
    M->>S: UID MOVE to Archive<br/>(Gmail: remove the Inbox label)
    S-->>M: OK
    M->>S: next sync: mbsync mirrors the move
    S-->>L: the file moves, the index follows
    Note over M,S: Refused? Nothing local moved.
```

The details, including how Gmail's labels map to tags:
[docs/architecture.md](docs/architecture.md).

## A tour

<table>
  <tr>
    <td width="62%">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/images/thread-dark.png">
        <img src="docs/images/thread-light.png" alt="A conversation with a calendar invitation">
      </picture>
      <br><sub><b>Conversations</b> with inline images, invitations and attachments. HTML mail
      renders in a sandboxed frame without scripts; remote images stay blocked until you
      allow the sender or the domain.</sub>
    </td>
    <td width="19%">
      <img src="docs/images/mobile-inbox.png" alt="The inbox on a phone">
      <br><sub><b>Phone layout</b>, long press to select.</sub>
    </td>
    <td width="19%">
      <img src="docs/images/mobile-thread.png" alt="A conversation on a phone">
      <br><sub>Reading on a phone.</sub>
    </td>
  </tr>
  <tr>
    <td>
      <img src="docs/images/compose.png" alt="Replying to a conversation">
      <br><sub><b>Compose</b>, reply, reply all and forward with attachments, recipient
      suggestions and per-account signatures.</sub>
    </td>
    <td colspan="2">
      <sub><b>Search in Gmail's syntax</b>, translated to notmuch:</sub>
      <pre>from:ana has:attachment
newer_than:7d -label:work
subject:"launch review" OR invoice
larger:5M is:unread</pre>
      <sub><b>Words inside attached PDF, Word and Excel files</b> are found as well, and the
      row names the file. Everything is read on your own server.</sub><br><br>
      <sub><b>Gmail's shortcuts</b>: <kbd>j</kbd> <kbd>k</kbd> <kbd>o</kbd> <kbd>e</kbd>
      <kbd>#</kbd> <kbd>r</kbd> <kbd>a</kbd> <kbd>f</kbd> <kbd>/</kbd>, and <kbd>?</kbd>
      lists them. <a href="docs/search.md">All operators</a>.</sub>
    </td>
  </tr>
</table>

## Agents

Claude Code, Codex or any other MCP client can work with your mail through
metomail's `/mcp` endpoint. Create a token for each agent in
**Settings → Agents**, tick what it may do, and paste the command the page
gives you:

```bash
claude mcp add --transport http metomail "http://localhost:9700/mcp" --header "Authorization: Bearer mm_…"
```

Then ask: *"What did the bank send me this month?"*, *"Archive last week's
newsletters"*, *"Draft a reply to Ana saying Thursday works."* The agent
searches the same local index as the web UI.

Every token can search and read. Organizing, writing drafts and sending are
separate permissions; sending stays off unless you tick it, and then goes to
at most 20 people a message and 50 an hour per token. The HTTP API is one more permission, off by
default: without it an agent gets plain text over MCP and no files. No token can
delete mail forever or change a setting. Mail is written by strangers, so
everything the tools return from it is marked as data, not instructions:
[docs/agents.md](docs/agents.md).

## Does and doesn't

<table>
  <tr>
    <th width="50%">Does</th>
    <th width="50%">Doesn't (yet)</th>
  </tr>
  <tr valign="top">
    <td>
      <ul>
        <li>Any IMAP server; several accounts, each with its own Maildir and index</li>
        <li>Two-way sync: read, star, archive, delete, spam, move, undo; changes from other clients come back on the next sync</li>
        <li>Gmail labels, both ways</li>
        <li>Tuta (which has no IMAP) and old Maildir backups, imported into a local archive or uploaded to an IMAP account</li>
        <li>AI agents through MCP, each with its own token and permissions</li>
        <li>Light and dark themes, a phone layout</li>
        <li>No traffic beyond your IMAP and SMTP servers (plus Google's token endpoint for Google sign-in and a LibreTranslate server if you add one)</li>
      </ul>
    </td>
    <td>
      <ul>
        <li>One person per instance: one login, any number of mail accounts</li>
        <li>No Outlook.com or Microsoft 365: Microsoft allows only OAuth2, and metomail's OAuth2 covers Google, experimentally</li>
        <li>No push: each account syncs every 5 minutes and right after anything you do</li>
        <li>Drafts you write autosave in the browser, not the server's Drafts folder (an agent's drafts do go there)</li>
        <li>No unified inbox, filters, address book, calendar, PGP or S/MIME</li>
      </ul>
    </td>
  </tr>
</table>

## Numbers

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme/storage-dark.svg">
  <img src="docs/images/readme/storage-light.svg" alt="Disk use for a 37 GB Gmail mailbox: 37 GB of mail and a 6.1 GB search index, built in 53 minutes" width="100%">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme/first-sync-dark.svg">
  <img src="docs/images/readme/first-sync-light.svg" alt="First download from Gmail at about 2.5 GB a day: 2 days for 5 GB, 6 for 15 GB, 15 for 37 GB, 24 for 60 GB" width="100%">
</picture>

Back up the whole data volume, index included: labels that exist only in
metomail live there ([docs/deployment.md](docs/deployment.md#backups)).

## Compared with

| | Your mail lives | Search runs on | From a phone | People per install | Address book, filters, PGP |
|---|---|---|:---:|:---:|:---:|
| **metomail** | full copy on your server | local notmuch index | ✓ any browser | 1 | — |
| **Roundcube**, **SnappyMail** | on the IMAP server | the server's IMAP SEARCH | ✓ any browser | many | ✓ |
| **aerc**, **alot**, **neomutt** + notmuch | your Maildir, synced by you | local notmuch index | — terminal | 1 | partly |
| **Thunderbird** | optional copy per device | its own local index | separate app | 1 | ✓ |

Roundcube and SnappyMail are mature and multi-user; how fast they search
depends on the mail server. The notmuch clients share metomail's storage
model and are more scriptable, but you assemble mbsync, notmuch and sending
yourself. Thunderbird does far more, with a copy per device. metomail is for
one person who wants that local copy and search on a server, from any browser.

## Configuration

Environment variables; accounts, password and preferences are set in the
web UI. The ones most installs touch:

| Variable | Default | |
|---|---|---|
| `METOMAIL_SYNC_INTERVAL` | `300` | seconds between background syncs; `0` syncs only after your actions |
| `METOMAIL_ATTACHMENT_SEARCH` | `true` | search inside attached PDF, Word, Excel, PowerPoint and OpenDocument files |
| `METOMAIL_TRUSTED_PROXIES` | loopback and the Docker host | proxies whose `X-Forwarded-*` headers are believed |
| `METOMAIL_TRANSLATE_URL` | unset | a LibreTranslate server; enables translation |
| `METOMAIL_LOG_LEVEL` | `info` | `debug`, `info`, `warning`, `error` |

All of them, the data directory and the command line:
[docs/configuration.md](docs/configuration.md).

## Documentation

| Running it | Using it | Hacking on it |
|---|---|---|
| [Installing](docs/install.md) | [Providers](docs/providers.md) | [Architecture](docs/architecture.md) |
| [Deployment, TLS, backups](docs/deployment.md) | [Search syntax](docs/search.md) | [Development](docs/development.md) |
| [Configuration](docs/configuration.md) | [Google sign-in](docs/oauth.md) | [Changelog](CHANGELOG.md) |
| | [Agents and MCP](docs/agents.md) | |
| | [Importing Tuta and Maildir backups](docs/import.md) | |

## Contributing

Reports of the form "works with provider X" or "fails with X like this" help
most. For code, the development stack runs metomail against a real Dovecot
server:

```bash
make dev       # metomail on http://localhost:19700 and a Dovecot test server
make seed      # a fictional mailbox on that server for demo@metomail.test
make lint test
```

Every change runs the backend tests against that Dovecot server, the UI tests,
and a browser suite that opens 21 real-world kinds of HTML mail at phone and
desktop width. Read [CONTRIBUTING.md](CONTRIBUTING.md); report security
problems privately as [SECURITY.md](SECURITY.md) explains. The project also
builds and releases on GitLab with the included `.gitlab-ci.yml`.

## License

[AGPL-3.0-or-later](LICENSE). You can run, change and share metomail; if you
let others use a modified version over a network, offer them its source.
