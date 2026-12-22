# Storage

## On-disk layout

```text
<destination>/
  .jmapvault/
    meta.toml            server, user, format version
    state.db             SQLite state
    runs/<timestamp>.json
    lock
  <accountId>/
    mail/
      objects/ab/cd/<sha256>.eml[.zst]
      mailboxes.json
      index.jsonl        id, sha256, mailboxIds, keywords, subject, ...
    contacts/<addressBookId>/<contactId>.json|.vcf
    calendars/<calendarId>/<eventId>.json|.ics
    sieve/<scriptId>.sieve
    settings/identities.json|vacation.json|quota.json|maskedemail.json
    .trash/
```

A message is stored once under its SHA-256, however many mailboxes it is in.
`index.jsonl` maps messages to mailboxes and keywords, so the backup is
readable without jmapvault. All writes are atomic (temp file, fsync, rename).
A lock in `.jmapvault/` prevents overlapping runs.

## Incremental runs and deletions

The first run lists everything and downloads it. It is resumable: if it is
interrupted, the next run skips what is already stored. After that, JMAP
`/changes` supplies only what is new, modified or destroyed. If the server
can no longer compute changes, jmapvault falls back to a full listing and
compares it with its state; mail content already stored is not downloaded
again.

Items destroyed on the server are marked as deleted in `state.db`, and what
happens next is up to two settings:

- `allow_delete = false` (default): nothing is ever removed from the backup.
  Files of deleted contacts, events and Sieve scripts are moved at once to
  `<accountId>/.trash/`. Mail files stay in place and are only left out of
  `index.jsonl`.
- `allow_delete = true`: after `delete_grace_days` (default 30), deleted items
  are purged from the state and their files removed, unless another item
  still uses the same file. Until then their files stay where they were.
  Nothing new goes to `.trash/`, and copies left there from before
  `allow_delete` was turned on are removed under the same rule.

Mail is never moved to `.trash/`: files are content-addressed and shared, so
moving one could break another message.
