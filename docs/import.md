# Importing mail: Tuta exports and Maildir backups

metomail can bring in mail that no IMAP server offers:

- **Tuta.** Tuta has no IMAP, but its desktop app exports mail as `.eml`
  files: select messages (or a whole folder) and choose **Export**, and it
  writes a `TutaExport-<date>` folder with one folder per Tuta folder.
- **Maildir backups** of mail servers that are gone: Dovecot's and Courier's
  Maildir++ (`cur/`, `new/`, `.Sent/`, `.INBOX.Work/`), and folders in folders
  (Dovecot's `LAYOUT=fs`, mbsync, metomail's own `mail/<id>/`).

Any other folder tree of `.eml` files is read like a Tuta export.

## Where it goes

Into any account:

- A **local archive** is an account with no mail server. Add one in **Add
  account → Keep a local archive** (a Tuta address offers it at once). The
  imported files are stored in its Maildir and indexed; archiving, moving and
  deleting change the archive itself. It cannot send mail. Its mail exists
  only on this server: back up the data directory.
- An **IMAP account**: every message is uploaded to its server (`APPEND`),
  through the same queue as the copies of mail you send, so the server has
  it first and the next sync brings it down. Each message keeps the day it
  arrived (its `INTERNALDATE`), so it sorts where it belongs.

Folders are matched by name: Inbox, Sent, Drafts, Trash, Spam/Junk and
Archive, also in the language Tuta or the old server used ("Gelen Kutusu",
"Gönderilenler", "Posteingang", "Papierkorb"…), go to the account's folder
for that role. Every other folder becomes a folder of its own with the same
name. An older Tuta export, with all files in one folder, goes to the inbox.

Read, starred, answered and draft state come along from a Maildir; "trashed"
does not. A Tuta export does not say which messages were unread, so its mail
comes in as read.

## Importing again

Importing the same export or backup again adds nothing twice, so a new Tuta
export can simply be imported on top of the last one:

- every message imported into an account is remembered by a digest of its
  bytes, so mail you deleted after an import stays deleted;
- a message whose Message-ID the account already had is left out (kept
  apart for Sent and Drafts, so mail you sent yourself keeps both copies).

Within one source, files that differ are all kept even when they share a
Message-ID: a message that came both directly and through a mailing list is
two deliveries in the mailbox it came from, and stays two here.

An import only adds. It never moves or deletes what is already in the
account, also when a message was moved to another folder in Tuta since the
last export.

Files changed in the last few seconds are left for the next import: a Tuta
export may still be writing them.

## From the web UI

The web UI imports from folders inside the **import folder** on the server,
`<data>/import` (in the container, `/data/import`), or `METOMAIL_IMPORT_DIR`.
It never reads anywhere else, and follows no symbolic links. With Docker,
mount your exports there read-only:

```yaml
    volumes:
      - metomail-data:/data
      - ./import:/data/import:ro
```

Put each export or backup in a folder of its own (`./import/tuta-2026-12`,
`./import/old-server`), then open **Settings → Accounts →** the account **→
Import mail**, pick it and press **Import**. The list shows what each folder
will become before anything happens.

## From the command line

The command line imports from anywhere:

```bash
# What would go where, without importing anything
metomail import ~/TutaExport-2026-12-21 --dry-run

# Into a new local archive
metomail import ~/TutaExport-2026-12-21 --new-local me@tuta.com --name "Ada Lovelace"

# Into an existing account (its id is in the data directory: accounts/<id>)
metomail import /backups/old-server/Maildir --account ada-example

# In the container
docker compose exec metomail metomail import /data/import/tuta-2026-12 --account me-tuta
```

`--kind tuta` or `--kind maildir` names the kind of source when the guess is
wrong. Into an IMAP account, the uploads wait in the account's queue until
the running metomail's next sync (or **Sync now**).

## Limits

- Messages larger than 64 MiB, files that are not mail, links and folders
  nested more than 12 deep are skipped and reported.
- Folder names are cleaned: quotes, slashes and control characters become
  `_`, a leading dot is dropped.
- Importing into Gmail puts archived mail in All Mail and other folders
  become labels; like the rest of metomail's Gmail writes, this is not
  tested against a real Gmail account.
