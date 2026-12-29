# Operations

## Running backups

`--profile` can be left out when the config holds a single profile.
`backup --all-profiles` runs every profile in turn, sorted by name, and exits
with the most severe per-profile code (2, then 3, then 1); a fatal error in one
profile does not stop the others. It cannot be combined with `--profile`.
`backup` accepts `--only mail,contacts` (any of `mail`, `contacts`,
`calendars`, `sieve`, `settings`; each must be in the profile's `types`, or in
at least one profile's with `--all-profiles`) and `--concurrency N`. `verify --deep`
re-hashes stored content, including what is kept of items deleted on the
server; `verify --json` prints the report as JSON.

If `verify` reports missing files, `backup --repair` fetches them again from
the server; ordinary runs only look at what changed there. For a corrupt file,
delete it first, then repair. An item the server no longer has is marked as
deleted.

## Limiting how long a run takes

`backup --max-duration 2h` (or `45s`, `90m`, `1h30m`) stops the run once that
time has passed. Emails already downloaded are kept and recorded, transfers in
progress are dropped, and the run exits 3: run it again to continue. A long
first backup can so be spread over several runs. Until one of them finishes,
`index.jsonl` does not list the new emails.

With `--all-profiles`, the profiles share the time. The limit does not cover
connecting to the server, or the last local writes, so leave some margin before
a hard limit such as a container's.

## Starting a backup unattended

`backup` refuses a directory that `init` never prepared, since that is most
likely a disk that is not mounted. Where nobody can run `init` first, such as
in a container that starts with an empty disk, `backup --init` prepares the
directory if it is absent or empty, and otherwise carries on with the backup
it holds. It refuses a directory that holds anything else.

Pass it only when a new backup is expected, for example when your snapshot tool
has no snapshot to restore. On every run it would defeat the check: an
unmounted disk leaves an empty directory.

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

- [systemd user units](https://github.com/hugoh/jmapvault/tree/main/examples/systemd): `jmapvault@.service` and
  `jmapvault@.timer`, one instance per profile
- [launchd agent](https://github.com/hugoh/jmapvault/blob/main/examples/launchd/net.hugoh.jmapvault.plist) for macOS
- [example config](https://github.com/hugoh/jmapvault/blob/main/examples/config.toml)

Scheduled runs should use `--log-format json --progress log`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Completed, but some items or data types had errors |
| 2 | Fatal: bad config, authentication failure, lock held, server unreachable |
| 3 | Incomplete: stopped by `--max-duration`; run again to continue |

A run that is both incomplete and had errors exits 3; its report lists the
errors.

A type the server does not offer is skipped with a log line. If the backup
already holds items of that type, the run exits 1 instead: the server or the
credential lost access to data that used to be backed up. With
`accounts = "all"`, the same goes for an account that is no longer in the
session, such as a revoked share; if that is expected, list the accounts to
back up in `accounts`.

`verify` exits 1 when it finds missing or corrupt files (a file gone from
`.trash/` is only a warning), and 2 when there is
no state database. `export` uses the same codes (see [Exporting](exporting.md)).

## Logging and progress

- `--log-format text|json` (global, default `text`): logs go to stderr; `json`
  prints one object per line with `timestamp`, `level`, `logger`, `message`
  and, where relevant, `account`, `data_type` and `item_id`.
- `-v` / `--verbose`: debug logging for jmapvault.
- `backup --progress auto|rich|log|none`: `auto` shows progress bars on a
  terminal and log lines otherwise. `log` writes a line per data type every 30
  seconds or 10%, and at the end.

Each real run writes a record to `.jmapvault/runs/` and prints a summary. The
last 1000 records are kept.
