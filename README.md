# jmapvault

`jmapvault` backs up email, contacts, calendars, Sieve scripts and account
settings from a JMAP server into a plain directory tree. Runs are incremental
(only changes since the last run are fetched), the state lives inside the
backup directory so it can be moved, and every item is its own file so tools
such as restic or borg can deduplicate and version the result. The server is
never modified.

The command is `jmapvault`; `jvault` is a short alias.

## Status

Alpha. Formats and config keys may still change. Calendar backup is beta: it
relies on `draft-ietf-jmap-calendars`, which is not final. There is no restore
command yet; the native JSON formats are kept so one can be added.

## Install

```sh
uv tool install jmapvault
```

or `pipx install jmapvault`. Python 3.12 or later is required. Optional zstd
compression of stored messages needs the `zstd` extra:
`uv tool install 'jmapvault[zstd]'`.

To run the development version: `uv tool install git+https://github.com/hugoh/jmapvault`.

## Quick start

Global options (`--config`, `--profile`, `--verbose`, `--log-format`) go
before the subcommand.

1. Create a profile. The secret comes from a command...

   ```sh
   jmapvault --profile personal init \
     --server https://mail.example.com \
     --user alice@example.com \
     --destination /srv/backup/mail-alice \
     --password-command "op read op://Personal/jmap/app-password"
   ```

   ...or from the system keyring (prompts for the secret and stores it under
   service `jmapvault`, username = `--user`):

   ```sh
   jmapvault --profile personal init \
     --server https://mail.example.com \
     --user alice@example.com \
     --destination /srv/backup/mail-alice \
     --store-in-keyring
   ```

   `--server` can be omitted to discover the server from the user's domain.
   Missing `--user` and `--destination` are prompted for. Without
   `--profile`, the profile is named `default`.

2. Check the credentials: `jmapvault --profile personal auth test`.
   To store or replace the keyring secret later, run
   `jmapvault --profile personal auth set` (prompts, hidden) or pipe it in
   with `--stdin`.

3. See what the server offers and what can be backed up:
   `jmapvault --profile personal discover` (`--json` for machine output).
   `jmapvault --profile personal containers` lists the mailboxes, address
   books and calendars, and which ones are backed up (see
   [Exclusions](https://github.com/hugoh/jmapvault/blob/main/docs/exclusions.md)).

4. Preview the first run, which writes nothing (the plan goes to stdout, logs
   to stderr): `jmapvault --profile personal backup --dry-run`

5. Run it: `jmapvault --profile personal backup`

6. Inspect it: `jmapvault --profile personal status`

7. Check the files against the state database, offline:
   `jmapvault --profile personal verify --deep`

8. Export to Maildir or mbox when needed (see [Exporting](https://github.com/hugoh/jmapvault/blob/main/docs/exporting.md)):
   `jmapvault --profile personal export mail --format maildir --output DIR`

`--profile` can be left out when the config holds a single profile. Other
credential sources, including OAuth2, are in
[Authentication](https://github.com/hugoh/jmapvault/blob/main/docs/authentication.md).

## What is backed up

| Data | Native format (source of truth) | Derived export |
|---|---|---|
| Mail | raw RFC 5322 `.eml`, optionally `.eml.zst` | Maildir or mbox, on demand (`export mail`) |
| Mailboxes | `mailboxes.json` | none |
| Contacts | JSContact JSON, one file per card | vCard 4.0 `.vcf`; `export contacts` |
| Calendars (beta) | JSCalendar JSON, one file per event | iCalendar `.ics`; `export calendars` |
| Sieve scripts | `.sieve` plus `scripts.json` | none |
| Settings | identities, vacation response, quota, Fastmail masked emails as JSON | none |

Recurring events are stored as one master event with its recurrence rule and
overrides, never expanded. Properties that vCard or iCalendar cannot express
are only present in the JSON files.

A type is backed up for an account only if the account advertises the
matching JMAP capability. `discover` shows which ones it does.

## Documentation

- [Configuration](https://github.com/hugoh/jmapvault/blob/main/docs/configuration.md): config file location and every key
- [Authentication](https://github.com/hugoh/jmapvault/blob/main/docs/authentication.md): passwords, tokens, the keyring and OAuth2
- [Exclusions](https://github.com/hugoh/jmapvault/blob/main/docs/exclusions.md): leaving mailboxes, address books and calendars out
- [Exporting](https://github.com/hugoh/jmapvault/blob/main/docs/exporting.md): Maildir, mbox, vCard and iCalendar from the backup
- [Operations](https://github.com/hugoh/jmapvault/blob/main/docs/operations.md): running and scheduling backups, restic and
  borg, exit codes, logging
- [Storage](https://github.com/hugoh/jmapvault/blob/main/docs/storage.md): on-disk layout, incremental runs and deletions
- [Release notes](https://github.com/hugoh/jmapvault/releases)

## Development

```sh
uv sync
uv tool install .   # install the checkout as the `jmapvault` command
uv run pytest
hk check        # lint and format checks; hk fix to apply fixes
```

Unit tests mock JMAP over HTTP and never touch a real server. Integration
tests against a Stalwart server are being added; `scripts/stalwart-test-server.sh`
starts one. See [DESIGN.md](https://github.com/hugoh/jmapvault/blob/main/DESIGN.md) for design decisions.

## License

AGPL-3.0. See [LICENSE](https://github.com/hugoh/jmapvault/blob/main/LICENSE).
