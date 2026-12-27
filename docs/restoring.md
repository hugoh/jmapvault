# Restoring

`jmapvault restore` writes backed-up items to a JMAP server: the account they
came from, or another one. It shows what it would do and writes nothing until you
add `--apply`.

```sh
jmapvault --profile personal restore mail            # dry run
jmapvault --profile personal restore mail --apply    # put back what is missing
```

It only adds: nothing is ever deleted from the server, and items already there are
left alone unless you ask otherwise. The backup is not modified either.
There is one command per type: `mail`, `contacts`, `calendars` (beta), `sieve`
and `settings`.

An interrupted restore is resumed by running the same command again: what is
already on the server is skipped.

## Common cases

**Undo a deletion.** `--deleted` restores what was deleted on the server, while
the backup still has it; `--deleted-since` narrows it down:

```sh
jmapvault restore mail --deleted-since 2026-12-01 --into Recovered --apply
```

Mail usually passes through the trash, so that is the mailbox it was last seen
in and goes back to. Use `--into` to have it elsewhere.

**Go back to a snapshot.** With `allow_delete = true` and a short grace period,
the backup soon forgets deleted items, and only older restic or borg snapshots
have them. Point `--from` at a restored or mounted one. The items it holds are
compared with the server, and the missing ones are added:

```sh
restic restore SNAPSHOT --target /tmp/old
jmapvault restore mail --from /tmp/old/srv/backup/mail-alice --mailbox Projects --apply
```

This also brings back what you deleted on purpose since then, so select with
`--mailbox`, `--since` and `--before`, or use `--into`.

**Look at old data beside the current one.** `--into NAME` puts everything under
a new mailbox (`NAME/Inbox`, ...), or into calendars and address books named
`NAME/...`.

**Move to another server.** Add a profile for the new account and name it with
`--to`:

```sh
jmapvault --profile old restore mail --to new --apply
```

Mailboxes are matched by role, then by path, and created when missing. Address
books and calendars are matched by name, and your default one goes to the default
one there.

## Credentials

Restoring needs a credential that may write. To keep scheduled backups on a
read-only one, give the write credential to a second profile with its own
`password_command`, and select that profile with `--to`. The keyring has one entry
per user and server, so two profiles for the same login would share it.
`JMAPVAULT_PASSWORD` and `JMAPVAULT_TOKEN` also work: they apply to the profile
being written to.

## Options

| Option | Types | Meaning |
|---|---|---|
| `--apply` | all | Write to the server |
| `--from DIR` | all | Read this backup directory instead of the profile's |
| `--to PROFILE` | all | Write to this profile's account |
| `--account ID`, `--to-account ID` | all | Which account to read, or to write to, when there are several |
| `--on-conflict` | all | `skip` (default), `replace`, or `duplicate` (not for settings) |
| `--mailbox`, `--address-book`, `--calendar`, `--script` | one each | Only these, by name or id (a mailbox also by path); repeatable |
| `--id ID` | mail, contacts, calendars | Only these items; repeatable |
| `--since DAY`, `--before DAY` | mail | By date received, UTC |
| `--deleted`, `--deleted-since DAY` | all but settings | Items deleted on the server, instead of live ones |
| `--into NAME` | mail, contacts, calendars | Restore beside the live data |

## What to expect

- **Mail** keeps its content, mailboxes, keywords and received date. A message
  counts as already there when the size and `Message-ID` match (without a
  `Message-ID`, the size and content). `replace` resets its mailboxes and keywords
  to the backed-up ones, except with `--deleted`: a message still on the server is
  left as it is. `duplicate` imports it again on every run.
- **Contacts and events** are matched by `uid`. `replace` brings back the old
  version. With `duplicate`, every copy gets its own `uid`, and so does one that is
  still elsewhere with `--into`. It is always the same, so a second run does not
  add another.
- **Photos and attachments** come back too. One missing from the backup, or
  damaged, is reported, and the item is restored without it. `replace` then keeps
  the one on the server.
- **No invitations are sent** for restored events.
- **Sieve scripts** are created inactive, and the **vacation response** comes back
  disabled: turn them on yourself. `replace` on the active script takes effect at
  once.
- **Identities** are restored where the server accepts the address.
- **Not restored:** quotas, sharing, and masked emails (the server chooses their
  addresses).

Exit codes: `0` success, `1` some items could not be restored (they are listed,
the rest is done), `2` fatal.
