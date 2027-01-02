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
so include it. `accounts/*/attachments.db`, the text of attached documents, is
made again when it is missing; you can leave it out.

## A folder that was made again on the server

Each folder on a mail server has a number of its own, its UIDVALIDITY. When a
folder is deleted and made again under the same name, or the mail is moved to
another server or restored from a backup, that number is new, and so are those
of the messages. metomail then goes on by itself when the messages are still
the same ones, or when none from before is left here.

Otherwise the page says that the folder **was made again on the server**, and
metomail leaves it alone: it removes nothing here, uploads nothing and fetches
nothing. The messages here may be the only ones left, or be on the server under
other numbers, and some may never have been uploaded. To go on, put the old
folder aside and let metomail fetch the new one. Labels that exist only in
metomail are lost for its messages. (When it is Gmail's All Mail, labels and
archiving done in Gmail do not come here either until then.)

The log has the names of all such folders as you need them here, after "made
again, not synced" (`docker compose logs metomail`). They are the folders below
`/data/mail/ID`, where ID is the account: the inbox is `INBOX`, and a folder in
another one is `Projects/2026`. Put all of them aside at once, and leave out
those below another one of them, which go with it:

```bash
docker compose stop metomail
docker run --rm -v metomail_metomail-data:/data alpine sh -ec '
    cd /data/mail/ID
    before=/data/before/ID
    for folder in "Projects/2026" "Travel"; do
        mkdir -p "$before/$(dirname "$folder")"
        mv "$folder" "$before/$(dirname "$folder")/"
    done
    mkdir -p "$before/INBOX/cur" "$before/INBOX/new"'
docker compose start metomail
```

(The last line makes an empty inbox beside them, if there is none: by it the
import knows that `Projects/2026` is a folder in `Projects`.)

After the next sync the folders have what the server has. If something from
before is missing, [import](import.md) what you put aside. See first, with
`--dry-run`, that it names the folders as they were:

```bash
docker compose exec metomail metomail import /data/before/ID --account ID --dry-run
docker compose exec metomail metomail import /data/before/ID --account ID
```

That uploads only messages that the account does not have, but among them those
that were deleted on the server on purpose. It leaves out messages that an
earlier import brought here, and says of them that they were deleted here since:
to get those back, import the folder [into a new local archive](import.md#what-is-left-out).

Keep `/data/before` until the import says that all of it is on the mail server.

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

On Ubuntu 26.04 mbsync needs a permission first, or no mail is synced: see
[below](#mbsync-may-not-read-its-config-file).

Build the web UI once and tell the server where it is:

```bash
cd frontend && npm ci && npm run build && cd ..
METOMAIL_FRONTEND_DIR="$PWD/frontend/dist" metomail serve
```

(An editable install, `pip install -e .`, finds `frontend/dist` by itself. When
the server finds no UI it says so in its log and serves only the API.)

On Windows, use the [installer](install.md): metomail needs `notmuch` and
`mbsync`, which run there only inside its container.

## mbsync may not read its config file

Ubuntu 26.04 has an AppArmor profile for `/usr/bin/mbsync`. It lets mbsync open
`~/.mbsyncrc` and the mail in `~/Mail`, but not metomail's files, and it does not
let mbsync run the command that gives it the password. No mail is synced then,
and the page says that mbsync is not allowed to read its config file. Before
1.7.2 it said only "Some messages could not be synced; will retry."

**In a container** this concerns images before 1.7.2, where the container has no
AppArmor profile of its own: in rootless Podman, and probably in rootless Docker
(not tried). AppArmor goes by the program's path, also within such a container. In
later images mbsync is at another path. [Update](install.md#updating-and-removing),
and the mail comes; nothing has to be changed on the computer.

**Without a container** the profile needs an addition of your own. For the data
directory used above:

```bash
sudo tee -a /etc/apparmor.d/local/mbsync <<'END'
owner @{HOME}/.local/share/metomail/accounts/*/mbsyncrc r,
owner @{HOME}/.local/share/metomail/mail/{,**} rwk,
/usr/bin/dash Ux,
END
sudo apparmor_parser -r /etc/apparmor.d/mbsync
```

The first two lines are for the config file and the mail. With another
`METOMAIL_DATA_DIR`, change the paths in them; a directory below `~/Mail` needs
them as well. The third lets mbsync start a shell that the profile does not
hold, for the password. It applies to every use of mbsync on this computer, so
the profile then protects much less than it did. (Tried with Ubuntu 26.04.1 and
an account that signs in with a password.)
