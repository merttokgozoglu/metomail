# Importing mail: Tuta exports and Maildir backups

metomail can bring in mail that no IMAP server offers:

- **Tuta.** Tuta has no IMAP, but its desktop app exports mail as `.eml`
  files: select messages (or a whole folder) and choose **Export**, and it
  writes a `TutaExport-<date>` folder with one folder per Tuta folder.
- **Maildir backups** of mail servers that are gone: Dovecot's and Courier's
  Maildir++ (`cur/`, `new/`, `.Sent/`, `.INBOX.Work/`), and folders in folders
  (Dovecot's `LAYOUT=fs`, mbsync, metomail's own `mail/<id>/`).

Any other folder tree of `.eml` files is read like a Tuta export.

The mailbox may sit anywhere below the folder you name, so a whole
`/var/vmail` or home directory will do: what is above the mailbox
(`var/vmail/example.com/alice/Maildir`) stays out of the folder names. With
several mailboxes in one source, or exports of several people, each goes into
folders of its own name (`alice`, `alice/Sent`), and none into your inbox; to
restore one of them, name that one. The same goes for a Tuta export beside
the mail of somebody else.

**Look at the preview first** (**Import mail** in the web UI, `--dry-run` on
the command line): it shows where the mailbox was found, what each folder
becomes, and what will not be read. A folder metomail has no permission to
read is named there. In the container metomail runs as user 1000: a backup
unpacked by root often needs `chown -R 1000 ./import/old-server` first.

## Where it goes

Into any account:

- A **local archive** is an account with no mail server. Add one in **Add
  account → Keep a local archive** (a Tuta address offers it at once). The
  imported files are stored in its Maildir and indexed; archiving, moving and
  deleting change the archive itself. It cannot send mail. Its mail exists
  only on this server: back up the data directory.
- An **IMAP account**: every message is uploaded to its server (`APPEND`),
  through the same queue as the copies of mail you send, so the server has
  it first and the next sync brings it down. The uploads begin when a sync
  has caught up with the server, and each message is looked for once more
  before it goes: mail that came or was moved there meanwhile is not uploaded
  a second time. Each message keeps the day it arrived (its `INTERNALDATE`),
  so it sorts where it belongs.

Folders are matched by name: Inbox, Sent, Drafts, Trash, Spam/Junk and
Archive, also in the language Tuta or the old server used ("Gelen Kutusu",
"Gönderilenler", "Posteingang", "Papierkorb"…), go to the account's folder
for that role. The inbox is known by its name in 20 languages, the others in
fewer: the preview shows what each folder becomes. Every other folder becomes
a folder of its own with the same name, also when it is the only one in the
export. An older Tuta export, with all files in one folder, goes to the inbox,
and so do messages saved right beside an export.

Read, starred, answered and draft state come along from a Maildir; "trashed"
does not. A Tuta export does not say which messages were unread, so its mail
comes in as read.

An IMAP account takes imports once its first download is over. Before that,
metomail does not know what the server has, and would upload it again.

## What is left out

Importing the same export or backup again adds nothing twice, so a new Tuta
export can simply be imported on top of the last one:

- every message imported into an account is remembered by a digest of its
  bytes and its folder in the export, so mail you deleted after an import
  stays deleted;
- a message the account already had is left out, and remembered as well. It is
  the same when its sender, date, subject, Message-ID and text are; a shared
  Message-ID is not enough. Sent, Drafts, Trash and Spam count apart from the
  rest: mail you sent yourself keeps both copies, and mail that is only in
  your Trash comes back from a backup that has it in the inbox.

The result says how many of the messages left out were deleted here since. To
get those back, import the backup into a new local archive. Of a message with
neither a Message-ID nor a date it cannot say that in an IMAP account, and
does not call the import whole then.

Within one source, everything is kept. A message filed in two folders goes
into both, and one that came both directly and through a mailing list stays
two, as in the mailbox it came from. In a local archive the two are archived
and moved together, as the one message the web UI shows. They are deleted
for good together only when they are the same mail. Some devices give
different mails one Message-ID; the web UI shows one of them at a time, only
that one is deleted, and the next takes its place. When metomail cannot tell
that the one it would delete is the one you saw, it deletes none and says so.
A message with a copy in Trash or Spam is listed there, and found elsewhere
only by a search for `in:anywhere`. In an IMAP account copies
in one folder are left alone when you archive or delete the message: metomail
never guesses which one of two you meant on a server.

An import only adds. It never moves or deletes what is already in the
account, also when a message was moved to another folder in Tuta since the
last export.

Files changed in the last few seconds are tried again at the end of the
import, and left for the next one if they still change: a Tuta export may
still be writing them.

## When the export can go

**Keep the export or backup until Import mail says "All mail of … is in this
archive" or "… on the mail server".** It says so only when every file in the
source is accounted for: nothing was skipped, unreadable, left aside, deleted
here since or added during the import, and nothing waits for upload or was
refused. When it says otherwise, the notes name what is missing; a file you
know to be no mail (a program's settings, say) is no reason to worry, but
metomail does not decide that for you.

For an IMAP account that takes a while: "imported" means queued, and a mail
server needs hours for a large import. The uploads run for two minutes at a
time, so new mail keeps coming in, and what you archive, move or send
meanwhile goes first. After a change to another mail server, metomail no
longer calls the import whole: import again, and it brings what the new server
lacks. While an import runs, the server cannot be changed. When the server
takes nothing for now (the mailbox is full, too many requests), the import
waits, and the panel shows what the server says. A message that is on the
server but flagged as deleted there does not count as being there: it goes
when a mail program empties that folder.

A local archive's sync and an import take turns with its files. One that
stands still (stopped with Ctrl-Z in a terminal) keeps the archive waiting;
the page says so, and your changes are carried out when it goes on or ends.

A message the server refuses for good (its folder name is too long, a gateway
hangs up on it) is given up after five tries and kept in
`<data>/accounts/<id>/outbox/failed`; **Settings → Accounts** says how many
there are. Importing the same source again tries them again. When you remove
an account, whatever its server never took moves to `<data>/unfiled/`. Both
keep folders, flags and dates, and `metomail import` takes them like any
backup, into a local archive for instance.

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

It exits with 0 only when every file in the source is accounted for and its
mail is in the account or queued for its server:

| Exit code | |
|---|---|
| 0 | all of it is in |
| 1 | the import failed, was stopped, or could not start |
| 2 | wrong arguments |
| 4 | not all of it is in: something was left out, and is named |

## Limits

- Not taken, but always counted or named in the preview and the result:
  messages larger than 64 MiB, files that are not mail, symbolic links,
  folders nested more than 12 deep, hidden files inside a Maildir (what a
  copy cut short leaves), in a local archive messages with neither sender,
  recipient nor subject (nothing could show them), snapshots and wastebaskets (`.snapshot`,
  `.Trash-1000`), and `.eml` files beside a Maildir (import their folder on
  its own).
- mbox files are not read: convert them to Maildir. Messages that Dovecot's
  compression plugin stored are unpacked (zstd needs Python 3.14, which the
  container has).
- Folder names are cleaned: quotes, slashes and control characters become
  `_`, a leading dot is dropped, and a very long name is cut.
- A folder that cannot be stored does not stop the others. Its messages are
  counted as "could not be stored", with the reason, and tried again by the
  next import.
- Importing into Gmail puts archived mail in All Mail and other folders
  become labels; like the rest of metomail's Gmail writes, this is not
  tested against a real Gmail account.
