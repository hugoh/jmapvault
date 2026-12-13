# jmapvault

`jmapvault` backs up email, contacts, calendars, Sieve scripts and account
settings from a JMAP server into a plain directory tree:

- **Incremental.** Each run fetches only what changed since the last one.
- **Read-only.** The server is never modified.
- **Plain files.** Every message, contact and event is its own file in an
  open format, so restic or borg can deduplicate and version the result.
- **Self-contained.** The sync state lives inside the backup directory, so
  the directory can be moved or restored as a whole.

The command is `jmapvault`; `jvault` is a short alias.

!!! note "Status: alpha"
    Formats and config keys may still change. Calendar backup is beta: it
    relies on `draft-ietf-jmap-calendars`, which is not final. There is no
    restore command yet; the native JSON formats are kept so one can be added.

## Install

```sh
uv tool install jmapvault
```

or `pipx install jmapvault`. Python 3.12 or later is required. For optional
zstd compression of stored messages, install the `zstd` extra:
`uv tool install 'jmapvault[zstd]'`.

## Quick start

Global options (`--config`, `--profile`, `--verbose`, `--log-format`) go
before the subcommand. `--profile` can be left out when the config holds a
single profile.

1. Create a profile. Here the secret is stored in the system keyring (you are
   prompted for it):

        jmapvault --profile personal init \
          --server https://mail.example.com \
          --user alice@example.com \
          --destination /srv/backup/mail-alice \
          --store-in-keyring

    `--server` can be omitted to discover the server from the user's domain.
    To read the secret from a password manager instead, or to use OAuth2, see
    [Authentication](authentication.md).

2. Check the credentials and see what the server offers:

        jmapvault --profile personal auth test
        jmapvault --profile personal discover
        jmapvault --profile personal containers

    `containers` lists the mailboxes, address books and calendars and which
    ones are backed up; see [Exclusions](exclusions.md) to leave some out.

3. Preview the first run (writes nothing), then run it:

        jmapvault --profile personal backup --dry-run
        jmapvault --profile personal backup

4. Inspect and check the result, offline:

        jmapvault --profile personal status
        jmapvault --profile personal verify --deep

Then [schedule it and pair it with restic or borg](operations.md).

## What is backed up

| Data | Stored as | Export |
|---|---|---|
| Mail | `.eml`, optionally zstd-compressed | Maildir or mbox |
| Mailboxes | `mailboxes.json` | none |
| Contacts | JSContact JSON, one file per card | vCard 4.0 `.vcf` |
| Calendars (beta) | JSCalendar JSON, one file per event | iCalendar `.ics` |
| Sieve scripts | `.sieve` plus `scripts.json` | none |
| Settings | identities, vacation, quota, masked emails (JSON) | none |

A type is backed up only if the account advertises the matching JMAP
capability; `discover` shows which ones it does. Exports are made on demand
from the backup, without contacting the server; see [Exporting](exporting.md).

## Guides

[Configuration](configuration.md)
:   Where the config file lives, profiles, and every key.

[Authentication](authentication.md)
:   Where the secret comes from: environment variables, a password command, the keyring, or OAuth2.

[Exclusions](exclusions.md)
:   Leaving mailboxes, address books and calendars out of the backup.

[Exporting](exporting.md)
:   Producing Maildir, mbox, vCard and iCalendar from the backup.

[Operations](operations.md)
:   Running and scheduling backups, restic and borg, exit codes and logging.

[Storage](storage.md)
:   The on-disk layout, how incremental runs work, and what happens to
    deleted items.

## Project

- Source and issues: [github.com/hugoh/jmapvault](https://github.com/hugoh/jmapvault)
- [Release notes](https://github.com/hugoh/jmapvault/releases)
- Design decisions, for contributors: [DESIGN.md](https://github.com/hugoh/jmapvault/blob/main/DESIGN.md)
- License: AGPL-3.0
