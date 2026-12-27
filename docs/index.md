# jmapvault

`jmapvault` backs up email, contacts, calendars, Sieve scripts and account
settings from a JMAP server into a plain directory tree:

- **Incremental.** Each run fetches only what changed since the last one.
- **Read-only.** A backup never modifies the server. Only `restore --apply`
  writes to one.
- **Plain files.** Every message, contact and event is its own file in an
  open format, so restic or borg can deduplicate and version the result.
- **Self-contained.** The sync state lives inside the backup directory, so
  the directory can be moved or restored as a whole.

The command is `jmapvault`; `jvault` is a short alias.

!!! note "Status: beta"
    Formats and config keys may still change, calendars most of all: they
    rely on `draft-ietf-jmap-calendars`, which is not final.

## Install

```sh
uv tool install jmapvault
```

or `pipx install jmapvault`. Python 3.14 or later is required.

## Quick start

Global options (`--config`, `--profile`, `--verbose`, `--log-format`) go
before the subcommand. `--profile` can be left out when the config holds a
single profile.

**1. Create a profile.** Here the secret is stored in the system keyring (you
are prompted for it):

```sh
jmapvault --profile personal init \
  --server https://mail.example.com \
  --user alice@example.com \
  --destination /srv/backup/mail-alice \
  --store-in-keyring
```

`--server` can be omitted to discover the server from the user's domain. To
read the secret from a password manager instead, or to use OAuth2, see
[Authentication](authentication.md).

**2. Check the credentials and see what the server offers.** `containers`
lists the mailboxes, address books and calendars and which ones are backed
up; see [Exclusions](exclusions.md) to leave some out.

```sh
jmapvault --profile personal auth test
jmapvault --profile personal discover
jmapvault --profile personal containers
```

**3. Preview the first run, then run it.** `--dry-run` writes nothing.

```sh
jmapvault --profile personal backup --dry-run
jmapvault --profile personal backup
```

**4. Inspect and check the result**, offline:

```sh
jmapvault --profile personal status
jmapvault --profile personal verify --deep
```

Then [schedule it and pair it with restic or borg](operations.md).

## What is backed up

| Data | Stored as | Export |
|---|---|---|
| Mail | `.eml`, optionally zstd-compressed | Maildir or mbox |
| Mailboxes | `mailboxes.json` | none |
| Contacts | JSContact JSON, one file per card, plus photos | vCard 4.0 `.vcf` |
| Calendars (beta) | JSCalendar JSON, one file per event, plus attachments | iCalendar `.ics` |
| Sieve scripts | `.sieve` plus `scripts.json` | none |
| Settings | identities, vacation, quota, masked emails (JSON) | none |

A type is backed up only if the account advertises the matching JMAP
capability; `discover` shows which ones it does. Exports are made on demand
from the backup, without contacting the server; see [Exporting](exporting.md).
Everything but quotas and masked emails can be [restored](restoring.md) to a server.

## Guides

[Configuration](configuration.md)
:   Where the config file lives, profiles, and every key.

[Authentication](authentication.md)
:   Where the secret comes from: environment variables, a password command,
    the keyring, or OAuth2.

[Exclusions](exclusions.md)
:   Leaving mailboxes, address books and calendars out of the backup.

[Exporting](exporting.md)
:   Producing Maildir, mbox, vCard and iCalendar from the backup.

[Restoring](restoring.md)
:   Putting items back on the server, or moving to another one.

[Operations](operations.md)
:   Running and scheduling backups, restic and borg, exit codes and logging.

[Storage](storage.md)
:   The on-disk layout, how incremental runs work, and what happens to
    deleted items.

## Project

- Source and issues: [github.com/hugoh/jmapvault](https://github.com/hugoh/jmapvault)
- [Release notes](https://github.com/hugoh/jmapvault/releases)
- Design decisions, for contributors:
  [DESIGN.md](https://github.com/hugoh/jmapvault/blob/main/DESIGN.md)
- License: AGPL-3.0
