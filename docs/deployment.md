# Deployment

The [installer](install.md) is the quickest way to a running metomail on
one machine. This page covers running it yourself with Compose, behind a
reverse proxy, and keeping it backed up.

## Docker Compose

```yaml
services:
  metomail:
    image: ghcr.io/merttokgozoglu/metomail:latest
    ports:
      - "127.0.0.1:9700:9700"
    volumes:
      - metomail-data:/data
    restart: unless-stopped
volumes:
  metomail-data:
```

The image is `ghcr.io/merttokgozoglu/metomail`, for amd64 and arm64, tagged
`latest`, `1.2` and `1.2.0` style. A copy hosted on GitLab publishes the same
tags to its own container registry (`registry.gitlab.com/<group>/metomail`
on gitlab.com); use that path instead if you prefer it.

On first start metomail makes a one-time **setup code**; print it with:

```bash
docker compose up -d --wait
docker compose exec metomail metomail setup-code
```

(It is also in the log. It stays the same across restarts until you have
chosen a password.)

Only someone with that code can choose the password, so an instance that
is briefly reachable before you finish setting it up cannot be claimed by a
stranger.

Wrong passwords are limited per client address (10 in 5 minutes) and for
everyone together (30 in 5 minutes, which pauses new sign-ins and logs a
warning). Sessions already signed in keep working.

## Behind a reverse proxy (TLS)

metomail speaks plain HTTP and leaves TLS to a reverse proxy. Keep the port
bound to loopback (as above) or to an internal Docker network, and tell
metomail which proxy to trust so it sees real client addresses and knows the
connection is HTTPS (which makes its session cookie `Secure`).

**Caddy** (automatic HTTPS):

```
mail.example.com {
    reverse_proxy 127.0.0.1:9700
}
```

**nginx**:

```nginx
server {
    listen 443 ssl;
    server_name mail.example.com;
    # ssl_certificate ... ;

    client_max_body_size 30m;   # attachments up to 25 MB

    location / {
        proxy_pass http://127.0.0.1:9700;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;          # live sync progress (server-sent events)
        proxy_read_timeout 1h;
    }
}
```

With the proxy on the host, the container's default
`METOMAIL_TRUSTED_PROXIES` is right: connections from the host arrive from
the Docker network's gateway, which it trusts. With the proxy in another
container, set it to that container's address or network, for example
`METOMAIL_TRUSTED_PROXIES=172.18.0.0/16`. Check that it works: after signing
in through the proxy, the session cookie should be marked `Secure`.

Do not expose metomail to the internet without TLS: the login password and
session cookie would travel in clear text.

## Backups

Everything lives in the data volume. Stop the container (or make sure no
sync is running), then copy the volume (Compose names it
`<project>_metomail-data`; `docker volume ls` shows the exact name):

```bash
docker compose stop metomail
docker run --rm -v metomail_metomail-data:/data -v "$PWD":/backup alpine \
    tar czf /backup/metomail-$(date +%F).tar.gz -C /data .
docker compose start metomail
```

The search index (`mail/*/.notmuch`) can always be rebuilt from the message
files, but labels and read/unread state that exist only locally live in it,
so include it.

## Upgrades

```bash
docker compose pull && docker compose up -d
```

metomail upgrades its own data on start. Read the [changelog](../CHANGELOG.md)
before upgrading across a major version.

## Without Docker

metomail needs Python 3.11+, `notmuch` and `mbsync` (package `isync`):

```bash
sudo apt install notmuch isync          # Debian/Ubuntu
pip install .                           # in a checkout of this repository
METOMAIL_DATA_DIR=~/.local/share/metomail metomail serve
```

Build the web UI once and tell the server where it is:

```bash
cd frontend && npm ci && npm run build && cd ..
METOMAIL_FRONTEND_DIR="$PWD/frontend/dist" metomail serve
```

(An editable install, `pip install -e .`, finds `frontend/dist` by itself. When
the server finds no UI it says so in its log and serves only the API.)

On Windows, use the [installer](install.md): metomail needs `notmuch` and
`mbsync`, which run there only inside its container.
