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

From a checkout:

```sh
uv tool install .
```

From Git (the repository is not published yet):

```sh
uv tool install git+https://github.com/hugoh/jmapvault
```

Optional zstd compression of stored messages needs the `zstd` extra:

```sh
uv tool install '.[zstd]'
```

Python 3.12 or later is required.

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
   books and calendars, and which ones are backed up (see Excluding
   mailboxes, address books and calendars).

4. Preview the first run, which writes nothing (the plan goes to stdout, logs
   to stderr): `jmapvault --profile personal backup --dry-run`

5. Run it: `jmapvault --profile personal backup`

6. Inspect it: `jmapvault --profile personal status`

7. Check the files against the state database, offline:
   `jmapvault --profile personal verify --deep`

8. Export to Maildir or mbox when needed (see Exporting):
   `jmapvault --profile personal export mail --format maildir --output DIR`

`--profile` can be left out when the config holds a single profile.
`backup --all-profiles` runs every profile in turn, sorted by name, and exits
with the highest per-profile code; a fatal error in one profile does not stop
the others. It cannot be combined with `--profile`.
`backup` accepts `--only mail,contacts` (any of `mail`, `contacts`,
`calendars`, `sieve`, `settings`) and `--concurrency N`. `verify --deep`
re-hashes stored content; `verify --json` prints the report as JSON.

Credentials are resolved in this order: the `JMAPVAULT_PASSWORD` environment
variable (`JMAPVAULT_TOKEN` when `auth = "bearer"`), then `password_command`,
then the keyring. Secrets are never written to the backup directory.

### OAuth2

With `auth = "oauth2"` there is no password. Authorize once, then scheduled
runs use the stored token and refresh it on their own:

```sh
jmapvault --profile personal auth login    # prints a URL and a user code
jmapvault --profile personal auth logout   # deletes the stored token
```

`auth login` runs the device flow by default (open the URL on any device and
enter the code; nothing needs to run a browser on the backup host). With
`flow = "browser"` it opens a browser and listens for the redirect on
127.0.0.1 (PKCE). The access token, refresh token and expiry are stored as
JSON in the keyring (service `jmapvault-oauth`, username = `user`), and a
refreshed token is written back automatically. Tokens are never printed or
written to the backup directory. `auth set` does not apply to OAuth2
profiles. If the refresh token is revoked or expires, the run exits 2 and
asks you to run `jmapvault auth login` again.

The authorization server is discovered from the JMAP server (RFC 9728 then
RFC 8414) unless `issuer` is set. Without `client_id` the client registers
itself dynamically (RFC 7591), which the server must support.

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

## Excluding mailboxes, address books and calendars

Mailboxes (folders, or labels on Fastmail), address books and calendars can be
left out of the backup:

```toml
[profiles.personal.mail]
exclude_mailboxes = ["Archive", "Lists/*"]
exclude_roles = ["junk", "trash"]

[profiles.personal.contacts]
exclude_address_books = ["Shared*"]

[profiles.personal.calendars]
exclude_calendars = ["Holidays", "Ca1x7"]
```

Patterns are matched case sensitively, with shell wildcards `*`, `?` and
`[...]` (write `[*]` for a literal `*`).

- `exclude_mailboxes` holds paths such as `Parent/Child`. Wildcards work
  inside one path level (`*` never crosses `/`). A pattern also covers every
  subfolder: `Archive` excludes `Archive/2020` too, and `Lists/*` excludes
  everything under `Lists` but not `Lists` itself.
- `exclude_roles` holds JMAP mailbox roles (`junk`, `trash`, `sent`,
  `drafts`, `archive`, ...). Roles do not depend on the folder's name or
  language. A role also covers the folder's subfolders. The two lists are
  separate, so a folder that happens to be named `junk` is only matched by
  `exclude_mailboxes`.
- `exclude_address_books` and `exclude_calendars` match the whole name, or
  an exact id, since two address books or calendars may share a name.
  `jmapvault containers` shows the ids.
- An item is left out only when every mailbox, address book or calendar it
  is in is excluded: an email in `Archive` and `Inbox` is still backed up.
- `jmapvault containers` (`--type mail|contacts|calendars`, repeatable;
  `--json` for machine output) connects to the server and lists each
  mailbox, address book and calendar, whether it is backed up and the rule
  that excludes it. Mailboxes also show their role and email count.
  It warns about patterns and roles that match nothing.
  `jmapvault mailboxes` is short for `containers --type mail`.
  `backup --dry-run` shows how many new items would be skipped.

Items that are already in the backup when they become excluded (the config
changed, the container was renamed, or the item was moved):

- `allow_delete = false`: they stay in the backup. Emails still get their
  mailboxes and keywords updated; contacts and events are no longer updated.
- `allow_delete = true`: they are treated like items deleted on the server:
  left out of `index.jsonl` (mail) at once, and their files removed after
  `delete_grace_days`. Until then, removing the exclusion brings them back.

When a container stops being excluded (the rule was removed, or it was
renamed so it no longer matches), the next run lists every item of that type
once to fetch the ones it skipped. The run summary's `Excluded` column counts
items skipped or removed because of exclusions.

## Exporting

`jmapvault export` converts the stored backup to standard formats. It is
offline: it reads `state.db` read-only and the stored files, never contacts
the server and needs no credentials (the profile only names the backup
directory). The output directory must be empty or absent, unless `--force`.
It cannot be inside the backup. With several accounts in the backup, pass
`--account ID`.

```sh
# Maildir++ tree: INBOX in the root, other mailboxes as .Parent.Child
jmapvault --profile personal export mail --format maildir --output ~/mail-out

# one mboxrd file per mailbox (Parent/Child.mbox), only two mailboxes
jmapvault --profile personal export mail --format mbox --output ~/mbox-out \
  --mailbox Inbox --mailbox Archive/2025

# also emails deleted on the server
jmapvault --profile personal export mail --format mbox --output ~/all \
  --include-deleted

jmapvault --profile personal export contacts --output ~/contacts-out
jmapvault --profile personal export calendars --output ~/calendars-out
```

- `export mail --mailbox` takes a mailbox name, a path such as `Parent/Child`
  or an id, and can be repeated. `--include-deleted` adds emails that were
  deleted on the server (their content stays in the backup).
- Maildir: messages are named
  `<receivedAt epoch>.<sha256[:16]>.jmapvault:2,<flags>` in `cur/`, with
  flags from keywords (`$draft` D, `$flagged` F, `$answered` R, `$seen` S).
  An email in several mailboxes appears in each, hard-linked when possible.
  File times are set to `receivedAt`. Dots and slashes in mailbox names are
  written as `%2E` and `%2F`.
- mbox: mboxrd, LF line endings, `From` line built from the sender and
  `receivedAt` (UTC). Message content is otherwise unchanged.
- `export contacts` writes `contacts.vcf`; `export calendars` writes one
  `.ics` per calendar, events merged with each time zone defined once.
- Exit codes: `0` success, `1` some stored messages were missing or
  corrupt (they are listed, the rest is exported), `2` fatal.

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
  still uses the same file. Until then their files stay where they were;
  `.trash/` is not used.

Mail is never moved to `.trash/`: files are content-addressed and shared, so
moving one could break another message.

## Pairing with restic or borg

jmapvault keeps a current mirror; use a snapshot tool for history,
encryption and off-site copies. Run the backup, then the snapshot:

```sh
jmapvault --profile personal backup && restic backup /srv/backup/mail-alice
```

Do not set `mail.compress = "zstd"` when restic or borg backs up the
directory: they compress themselves, and uncompressed files deduplicate
better.

## Scheduling

Ready-made units are in `examples/`:

- [systemd user units](examples/systemd): `jmapvault@.service` and
  `jmapvault@.timer`, one instance per profile
- [launchd agent](examples/launchd/net.hugoh.jmapvault.plist) for macOS
- [example config](examples/config.toml)

Scheduled runs should use `--log-format json --progress log`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Completed, but some items or data types had errors |
| 2 | Fatal: bad config, authentication failure, lock held, server unreachable |

`verify` exits 1 when it finds missing or corrupt files, and 2 when there is
no state database. `export` uses the same codes (see Exporting).

## Logging and progress

- `--log-format text|json` (global, default `text`): logs go to stderr; `json`
  prints one object per line with `timestamp`, `level`, `logger`, `message`
  and, where relevant, `account`, `data_type` and `item_id`.
- `-v` / `--verbose`: debug logging for jmapvault.
- `backup --progress auto|rich|log|none`: `auto` shows progress bars on a
  terminal and log lines otherwise. `log` writes a line per data type every 30
  seconds or 10%, and at the end.

Each real run writes a record to `.jmapvault/runs/` and prints a summary.

## Configuration reference

Config file: the path in `JMAPVAULT_CONFIG` or `--config`, otherwise
`config.toml` in the user config directory (`~/.config/jmapvault/` on Linux,
`~/Library/Application Support/jmapvault/` on macOS). Unknown keys are
rejected. See [examples/config.toml](examples/config.toml).

Each profile is a table `[profiles.<name>]`.

| Key | Type | Default | Description |
|---|---|---|---|
| `server` | string | none | JMAP server URL; discovered from `user` if unset |
| `user` | string | required | Login, usually an email address |
| `auth` | `basic`, `bearer`, `oauth2` | `basic` | `oauth2` needs `auth login`; see OAuth2 |
| `password_command` | string | none | Command whose stdout is the secret |
| `credential` | `keyring` | none | Set by `init --store-in-keyring` and `auth set` |
| `destination` | path | required | Backup directory |
| `types` | list of `mail`, `contacts`, `calendars`, `sieve`, `settings` | all five | Data types to back up |
| `accounts` | `primary`, `all`, or list of account ids | `primary` | Which accounts to back up |
| `allow_delete` | bool | `false` | Purge deleted items after the grace period |
| `delete_grace_days` | int >= 0 | `30` | Days before a deleted item is purged |
| `concurrency` | int >= 1 | `8` | Parallel downloads |

`[profiles.<name>.oauth]` (only with `auth = "oauth2"`):

| Key | Type | Default | Description |
|---|---|---|---|
| `client_id` | string | none | Registered client id; if unset, registered dynamically |
| `issuer` | URL | none | Authorization server; if unset, discovered from the JMAP server |
| `scopes` | list of strings | `[]` | Scopes to request; empty leaves it to the server |
| `flow` | `device`, `browser` | `device` | `auth login` flow |

`[profiles.<name>.retries]`:

| Key | Type | Default | Description |
|---|---|---|---|
| `max_attempts` | int >= 1 | `5` | Attempts per request, first try included |
| `initial_backoff_seconds` | float >= 0 | `1.0` | First wait; grows exponentially |
| `max_wait_seconds` | float > 0 | `60.0` | Longest single wait, `Retry-After` included |

`[profiles.<name>.mail]`:

| Key | Type | Default | Description |
|---|---|---|---|
| `compress` | `none`, `zstd` | `none` | Compress stored messages (needs the `zstd` extra) |
| `exports` | list | `[]` | Rejected when non-empty: Maildir/mbox export is the on-demand `export mail` command, not a per-run export |
| `exclude_mailboxes` | list of path patterns | `[]` | Mailboxes (and their subfolders) not to back up; see Excluding mailboxes, address books and calendars |
| `exclude_roles` | list of mailbox roles | `[]` | Mailboxes with these roles (and their subfolders) not to back up |

`[profiles.<name>.contacts]`:

| Key | Type | Default | Description |
|---|---|---|---|
| `exports` | list of `vcard` | `["vcard"]` | Derived formats to write next to the JSON |
| `exclude_address_books` | list of name patterns or ids | `[]` | Address books not to back up |

`[profiles.<name>.calendars]`:

| Key | Type | Default | Description |
|---|---|---|---|
| `exports` | list of `ics` | `["ics"]` | Derived formats to write next to the JSON |
| `exclude_calendars` | list of name patterns or ids | `[]` | Calendars not to back up |

Environment variables: `JMAPVAULT_CONFIG`, `JMAPVAULT_PASSWORD`,
`JMAPVAULT_TOKEN`.

## Development

```sh
uv sync
uv run pytest
hk check        # lint and format checks; hk fix to apply fixes
```

Unit tests mock JMAP over HTTP and never touch a real server. Integration
tests against a Stalwart server are being added; `scripts/stalwart-test-server.sh`
starts one. See `CLAUDE.md` for conventions and `DESIGN.md` for design
decisions.

## License

AGPL-3.0. See `LICENSE`.
