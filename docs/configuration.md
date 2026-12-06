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
| `METOMAIL_AUTH` | `true` | Set to `false` to disable the login. Only loopback host names (`localhost`, `127.0.0.1`) are then accepted, to stop DNS-rebinding attacks. Never expose such an instance. |
| `METOMAIL_TRANSLATE_URL` | unset | A [LibreTranslate](https://libretranslate.com)-compatible server. When set, messages can be translated; the text of a translated message is sent there. |
| `METOMAIL_TRANSLATE_KEY` | unset | API key for that server, if it needs one. |
| `METOMAIL_LOG_LEVEL` | `info` | `debug`, `info`, `warning` or `error`. |

## The data directory

```
/data
├── metomail.db              settings, sessions, accounts, queued changes (SQLite)
├── accounts/<id>/
│   ├── imap-password        mode 0600
│   ├── smtp-password        mode 0600, only if different
│   ├── mbsyncrc             generated on every sync
│   └── notmuch-config       generated on every sync
└── mail/<id>/               Maildir, one folder per IMAP folder
    └── .notmuch/            the search index for this account
```

Passwords for your mail accounts are stored in plain files readable only by
the metomail process, because mbsync and SMTP need them in clear text. Treat
the data directory like the mailbox it contains: back it up, and keep it on a
disk only you can read. See [deployment.md](deployment.md#backups).

## Command line

```bash
docker compose exec metomail metomail set-password   # reset the login password
docker compose exec metomail metomail --version
```

`set-password` reads the new password from the terminal, or from standard
input when piped. Changing the password signs out every session.
