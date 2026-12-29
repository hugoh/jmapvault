# Configuration

Config file: the path in `JMAPVAULT_CONFIG` or `--config`, otherwise
`config.toml` in the user config directory (`~/.config/jmapvault/` on Linux,
`~/Library/Application Support/jmapvault/` on macOS). Unknown keys are
rejected. See [examples/config.toml](https://github.com/hugoh/jmapvault/blob/main/examples/config.toml).

Each profile is a table `[profiles.<name>]`. After writing one by hand, run
`jmapvault --profile <name> init` once to prepare its backup directory:
`backup` refuses a directory that was never prepared, so that a disk that is
not mounted does not start a new full backup in its place. `backup --init`
prepares it on the way; see [Starting a backup unattended](operations.md#starting-a-backup-unattended).

| Key | Type | Default | Description |
|---|---|---|---|
| `server` | string | none | JMAP server URL; discovered from `user` if unset |
| `user` | string | required | Login, usually an email address |
| `auth` | `basic`, `bearer`, `oauth2` | `basic` | `oauth2` needs `auth login`; see [Authentication](authentication.md#oauth2) |
| `password_command` | string | none | Command whose stdout is the secret |
| `credential` | `keyring` | none | Set by `init --store-in-keyring` and `auth set` |
| `destination` | path | required | Backup directory; `~` is expanded. Use an absolute path: a relative one depends on the current directory |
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
| `compress` | `none`, `zstd` | `none` | Compress stored messages |
| `exports` | list | `[]` | Rejected when non-empty: Maildir/mbox export is the on-demand `export mail` command, not a per-run export |
| `exclude_mailboxes` | list of path patterns | `[]` | Mailboxes (and their subfolders) not to back up; see [Exclusions](exclusions.md) |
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

## Environment variables

| Variable | Replaces |
|---|---|
| `JMAPVAULT_CONFIG` | The path of the config file |
| `JMAPVAULT_USER` | The profile's `user` |
| `JMAPVAULT_DESTINATION` | The profile's `destination` |
| `JMAPVAULT_SERVER` | The profile's `server` |
| `JMAPVAULT_PASSWORD`, `JMAPVAULT_TOKEN` | The secret; see [Authentication](authentication.md) |

The profile variables win over the file, which can then leave out `user` and
`destination`: a container can ship one config file and get what differs per
deployment from its environment. An empty variable counts as unset.

They apply to the profile chosen with `--profile`, or to the only one in the
file. When there are several and none is chosen, as with
`backup --all-profiles`, they are ignored with a warning, so that two profiles
never write to the same directory. `init` and `auth set` never save them to the
file; both need `user` and `destination` in an existing profile.
