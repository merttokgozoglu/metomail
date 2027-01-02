# Security

metomail holds complete copies of people's mailboxes and the credentials to
reach them. Security reports are taken seriously and answered promptly.

## Reporting a vulnerability

Please **do not open a public issue**. Report it privately on whichever host
you use:

- **GitHub**: *Security → Report a vulnerability* on the repository
  (private vulnerability reporting).
- **GitLab**: a new issue with *This issue is confidential* ticked, so only
  the maintainers can read it.

Include the version, how to reproduce it, and what an attacker gains. You
will get an acknowledgement within a few days, and credit in the release
notes if you want it.

Supported versions: the latest release.

## Threat model

metomail is a single-user server meant to run on a machine its owner
controls, behind TLS when reachable from other devices.

**What it defends against**

- *Hostile mail.* Anyone can send you a message. Message HTML is shown in a
  sandboxed frame with no scripts; remote content (images, fonts, CSS) is
  blocked by a Content-Security-Policy until you allow the sender;
  sender-declared MIME types are never used as a response type or put into
  markup, and file names are sanitised before they reach a download header;
  Message-IDs, tags and folder names are quoted or validated before they
  reach a notmuch query, and tag changes travel on stdin, never argv.
  Attached documents are parsed, for searching, in a process that can open no
  file, no connection and no program (seccomp), with limits on memory and time;
  where that is not possible, they are not read.
- *Other websites in your browser.* Every state-changing request needs a
  CSRF token bound to the session and a same-origin `Origin`; the session
  cookie is `HttpOnly` and `SameSite=Strict`, and `Secure` behind HTTPS.
  With authentication disabled, only loopback host names are served, which
  defeats DNS rebinding.
- *Password guessing.* scrypt-hashed password, per-client lockout after
  repeated failures.
- *A server that is reachable before it is set up.* The first password can
  only be chosen with a one-time code printed to the server log.
- *Stolen sessions.* Sessions are stored as hashes; changing the password
  ends all of them.
- *Agents misled by mail* ([docs/agents.md](docs/agents.md)). An agent token
  reaches a fixed list of endpoints, each needing a permission the owner
  ticked; none reaches the session, settings, credentials, changes to
  accounts, other tokens or "delete forever"; sending is off unless granted,
  and then capped per hour; the HTTP API, which hands out raw messages and
  attachments, is a separate permission, off by default. What the MCP tools return from mail is marked as data written by
  others (the HTTP API returns plain JSON). Tokens are stored as hashes,
  expire after the period chosen (or never, if chosen), and are revoked at
  once; creating one takes the login password,
  and changing the password revokes them all, so a stolen session cannot
  leave a token behind.

**What it does not defend against**

- Someone with access to the data directory or the container. Mail account
  passwords are stored there in files readable by the metomail process,
  because IMAP and SMTP need them in clear text. Protect the disk.
- Running without TLS on an untrusted network.
- A compromised mail provider.
- An agent you allowed to send, talked by a message into sending something.
  The marking helps a careful model; it does not bind one. Grant **Send**
  only to an agent you watch.
- An agent that can run commands on a machine where metomail runs with
  `METOMAIL_AUTH=false`: the HTTP API then needs no token, so token
  permissions and the send cap do not bind it.
- An agent leaking what it reads through its own other tools (a browser, a
  shell, another service). metomail limits what a token does in metomail,
  not what the agent does elsewhere.

## Hardening checklist

- Bind the port to loopback or an internal network; reach it through a TLS
  reverse proxy, and set `METOMAIL_TRUSTED_PROXIES` to that proxy only.
- Use app passwords or Google sign-in for mail accounts, so they can be
  revoked on their own.
- Keep the container updated (`docker compose pull`).
- Back up the data volume, and encrypt the backups.
