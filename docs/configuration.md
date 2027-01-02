# Configuration

metomail is configured with environment variables. Everything that changes
while it runs — accounts, the password, preferences — is managed in the web
UI and stored in the data directory.

| Variable | Default | Meaning |
|---|---|---|
| `METOMAIL_DATA_DIR` | `/data` in the container, `~/.local/share/metomail` otherwise | Where everything is stored (see below). |
| `METOMAIL_HOST` | `0.0.0.0` in the container, `127.0.0.1` otherwise | Address to listen on. |
| `METOMAIL_PORT` | `9700` | Port to listen on. |
| `METOMAIL_TRUSTED_PROXIES` | `127.0.0.1,::1,gateway` in the container, `127.0.0.1,::1` otherwise | Comma-separated addresses or networks whose `X-Forwarded-For` / `X-Forwarded-Proto` headers are believed. `gateway` means the container's default gateway, i.e. a reverse proxy running on the Docker host. For a proxy in another container, use its address or network. |
| `METOMAIL_SYNC_INTERVAL` | `300` | Seconds between background syncs per account. `0` syncs only on demand. Your own actions always sync within seconds. |
| `METOMAIL_ATTACHMENT_SEARCH` | `true` | Read attached PDF, Word, Excel, PowerPoint and OpenDocument files, so that [searching finds what is in them](search.md#inside-attached-documents). `false` does not read them, and keeps an index that is there without using it. |
| `METOMAIL_AGENT_RECIPIENTS_PER_HOUR` | `50` | People one [agent token](agents.md) may send to in an hour, through MCP and the HTTP API together (a message goes to at most 20). `0`: agents never send. Your own sending is not limited. |
| `METOMAIL_AUTH` | `true` | Set to `false` to disable the login. Only loopback host names (`localhost`, `127.0.0.1`) are then accepted, to stop DNS-rebinding attacks. Never expose such an instance. |
| `METOMAIL_TRANSLATE_URL` | unset | A [LibreTranslate](https://libretranslate.com)-compatible server. When set, messages can be translated; the text of a translated message is sent there. |
| `METOMAIL_TRANSLATE_KEY` | unset | API key for that server, if it needs one. |
| `METOMAIL_GOOGLE_CLIENT_ID` | unset | Google OAuth client for "Sign in with Google" ([oauth.md](oauth.md)). When set, it replaces the client entered in the UI, which becomes read-only. |
| `METOMAIL_GOOGLE_CLIENT_SECRET` | unset | That client's secret. |
| `METOMAIL_FRONTEND_DIR` | `/app/web` in the container; unset otherwise | The built web UI (`frontend/dist`). Without one only the API is served, and the log says so. |
| `METOMAIL_LOG_LEVEL` | `info` | `debug`, `info`, `warning` or `error`. |
| `METOMAIL_IMPORT_DIR` | `<data>/import` | The folder the web UI imports Tuta exports and Maildir backups from ([import.md](import.md)). It reads nothing outside it. |

## The data directory

```
/data
├── metomail.db              settings, sessions, accounts, queued changes (SQLite)
├── oauth/google.json         Google OAuth client entered in the UI, mode 0600
├── accounts/<id>/
│   ├── imap-password        mode 0600 (password sign-in)
│   ├── smtp-password        mode 0600, only if different
│   ├── oauth.json           mode 0600 (Google sign-in): refresh token and its client
│   ├── oauth-token.json     mode 0600, the current access token
│   ├── mbsyncrc             generated on every sync
│   ├── notmuch-config       generated on every sync
│   ├── attachments.db       the text of attached documents, for searching; safe to delete
│   ├── lists/               what large folders have on the server; safe to delete
│   └── outbox/              copies waiting to be filed on the server (Sent, imports);
│       └── failed/          those it refused, as a Maildir tree
├── import/                  exports and backups for the web UI to import (optional)
├── unfiled/                 what the servers of removed accounts never took (if any)
└── mail/<id>/               Maildir, one folder per IMAP folder
    └── .notmuch/            the search index for this account
```

A local archive ([import.md](import.md)) has no passwords and no `mbsyncrc`:
its `mail/<id>/` is the only copy of its mail.

Passwords and Google sign-in tokens for your mail accounts are stored in
plain files readable only by the metomail process, because mbsync and SMTP
need them in clear text. Treat
the data directory like the mailbox it contains: back it up, and keep it on a
disk only you can read. See [deployment.md](deployment.md#backups).

## Command line

```bash
docker compose exec metomail metomail set-password   # reset the login password
docker compose exec metomail metomail --version
```

`set-password` reads the new password from the terminal, or from standard
input when piped. Changing the password signs out every session.

`metomail import <folder> --account <id>` (or `--new-local <address>`)
imports a Tuta export or a Maildir backup; `--dry-run` shows what would go
where. See [import.md](import.md).

`metomail oauth-token <data>/accounts/<id>` prints a fresh access token for an
account that signs in with Google. mbsync runs it as its `PassCmd`; you never
need to.
