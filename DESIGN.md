# jmapvault — Design

Back up email, contacts, calendars, Sieve scripts and account settings from a
JMAP server into a plain, incremental, relocatable directory tree.

Command: `jmapvault` (short alias `jvault`). License: AGPL-3.0 (inherited from
`jmaplib`).

## Goals

- Run unattended (cron, systemd timer, launchd) with useful output: live
  progress with ETA on a TTY, periodic log lines otherwise.
- Incremental: after the first run, only fetch what changed.
- Relocatable: the backup state lives inside the backup directory.
- Play well with restic / borg / kopia: write immutable, one-item-per-file
  data so external tools handle dedup, compression, encryption and history.
- Resilient: retries with exponential backoff; one failure never aborts the
  run; errors are summarized at the end and reflected in the exit code.
- Transparent: `discover`, `--dry-run`, `status` and `verify` let the user see
  what is supported, what would change, and what was done.

## Non-goals (v1)

- Two-way sync. The server is the source of truth; only an explicit `restore
  --apply` writes to it.
- Our own dedup / encryption / snapshot history. Delegate to restic or borg.

## Architecture

```text
cli (Typer)
 └── commands: init, discover, containers, backup, status, verify, export, restore
      ├── config      pydantic + TOML, credential resolution
      ├── session     jmaplib AsyncJMAPClient, capability discovery
      ├── engine      orchestrates per-type syncers, concurrency, errors
      │    └── syncers  mail, contacts, calendars, sieve, settings
      ├── store       on-disk layout, atomic writes, content addressing
      ├── state       SQLite state database
      └── report      progress (rich), logging, run summary, exit code
```

Each syncer implements the same interface:

```python
class Syncer[P: Plan = Any](Protocol):
    data_type: str                      # "mail", "contacts", ...
    capabilities: tuple[str, ...]       # JMAP capability URIs; any one suffices
    async def plan(self, ctx) -> P      # read-only: compute changes
    async def apply(self, ctx, plan: P) -> None
```

`--dry-run` runs `plan()` only and prints it. `plan()` only calls JMAP
`/get`, `/query` and `/changes` methods, which do not modify anything. A dry
run takes no lock, opens an existing `state.db` read-only and immutable (an
in-memory database when there is none), does not record a run and writes no
file in the destination.

`SyncContext` is built per (account, data type). Run statistics are keyed
`"<accountId>/<dataType>"`. An account is synced for a type only if its own
`accountCapabilities` contains any of the syncer's capability URNs (the
session-level map is not enough: it applies to every account). The primary
account is the first of those URNs with a `primaryAccounts` entry.

Masked emails (`MaskedEmail/get`) are a Fastmail extension jmaplib has no spec
for, so `rawcall.raw_call` posts the request itself with the extension URN in
`using`; unlike other API calls it is not retried.

jmaplib facts the engine relies on: `client.call(name, args, account_id=...)`
returns the typed response (`GetResponse.items/.state/.not_found`,
`QueryResponse.ids/.total`) and raises `MethodError` (a `JMAPError`) for a
method-level error; `client.download(blob_id, account_id=...)` returns the
whole blob as bytes and does not retry, so it is not used for backups (see
*Blob downloads*); `client.http` is the authenticated `httpx.AsyncClient`
and `jmap.blobs.download_url(session, ...)` expands the session's
`downloadUrl` template; `Email/get` with more ids than `maxObjectsInGet` is
split automatically.

## Library choices

| Concern | Library | Notes |
|---|---|---|
| JMAP | `jmaplib` (import `jmap`), pinned | Async client, discovery, `/changes`, blobs, OAuth2. Calendars need `experimental=True`, which `session.connect` passes only when the profile's `types` includes `calendars`. |
| CLI | `typer` | |
| Progress | `rich.progress` | Falls back to log lines when stdout is not a TTY. Log lines show durations via `humanize`. Mail fetches the `size` of the missing emails before downloading, so the log ETA is bytes-based (item sizes vary too much for an item-count ETA); other types estimate from item counts. |
| Logging | stdlib `logging` + `rich.logging.RichHandler`; `--log-format json` for scheduled runs | |
| Retries | `jmaplib` `RetryPolicy` (API calls), `stamina` (blob downloads only) | jmaplib's client does not retry downloads; both use the profile's `retries` settings. |
| Concurrency | `anyio` task groups + `CapacityLimiter` | |
| Config | `pydantic`, `tomllib`, `tomlkit` | `tomlkit` edits the file in place, keeping comments. The config path, the secret, and the profile's `user`, `destination` and `server` can come from the environment. |
| Secrets | `keyring`, `password_command`, env var | |
| iCalendar export | `icalendar` | |
| vCard export | in-house JSContact → vCard 4 mapping (RFC 9555) | Narrow scope; add a library if one emerges. |
| Compression | stdlib `compression.zstd` | |
| Dev | `uv`, `ruff`, `pytest`, `pytest-asyncio`/anyio plugin, `respx`, Stalwart in Docker | |

`jmaplib` is wrapped behind a thin `session` module so a version bump or a
library swap touches one place.

## Configuration

User config: `~/.config/jmapvault/config.toml` (XDG; platform dir on macOS).
Profiles are `[profiles.<name>]` tables validated by pydantic models in
`jmapvault.config`, with unknown keys rejected. The keys are documented once,
in [docs/configuration.md](docs/configuration.md), with a commented example in
[examples/config.toml](examples/config.toml).

`JMAPVAULT_USER`, `JMAPVAULT_DESTINATION` and `JMAPVAULT_SERVER` override the
selected profile before validation (`config.load_effective_config`), so the
file may leave out the required keys among them. With several profiles and none
selected they are ignored. Commands that save the config start from the file
alone (`config.load_config`), so an override is never written to it.

Credential resolution order: `JMAPVAULT_PASSWORD` / `JMAPVAULT_TOKEN` env var →
`password_command` → keyring; with several profiles, `--all-profiles` skips
the environment. Secrets are never written to the backup
directory or logs. Keyring entries are named `<user>@<server host>`
(`credentials.keyring_username`), or `<user>` without a `server`, so one
login on two servers keeps two secrets. No other name is tried: an entry under
the bare `user` belongs to a profile without a `server`, maybe on another host.

OAuth2: `auth login` discovers the authorization server (RFC 9728 protected
resource metadata, then RFC 8414) unless `oauth.issuer` is set, registers a
public client dynamically (RFC 7591) unless `oauth.client_id` is set, then
runs the device flow (default; headless friendly) or the browser PKCE flow
with a 127.0.0.1 loopback redirect. The grant is one JSON value in the
keyring (service `jmapvault-oauth`, same entry name): `client_id`, `issuer`
and the token (access, refresh, expiry, scope). `build_auth` returns jmaplib's
`OAuth2Auth` with a refresh callable and a keyring-backed `TokenStore`, so a
refreshed (possibly rotated) token is persisted before it is used. With no
stored token, or when the refresh is refused (`invalid_grant`, revoked), the
run fails fatally (exit 2) with a hint to run `jmapvault auth login`. Tokens
are never printed or logged. An unreachable authorization server is not a
refusal: the refresher raises `httpx.ConnectError`, so the request that needed
the token is retried like any other.

The backup directory carries a small `.jmapvault/meta.toml` (server URL, user,
account ids, format version, created-at) so a moved backup can be identified
and an accidental cross-profile write is refused. Only `init` and
`backup --init` create it, the latter only in an absent or empty directory:
`backup` refuses a destination without one, since that is most likely a disk
that is not mounted.

## Accounts

A JMAP session can expose several accounts (the user's own plus shared ones).
Everything — layout, state tables, progress — is keyed by `accountId` from the
start. `accounts = "primary"` is the default; `all` or an explicit list
enables shared accounts.

Multiple servers or users are handled as multiple profiles, each with its own
destination. `jmapvault backup` runs one profile; `--all-profiles` runs each in
sequence. This keeps one backup root = one credential = one session, which is
simple to reason about and to restore.

## On-disk layout

```text
<destination>/
  .jmapvault/                # mode 0700; state.db and lock are 0600
    meta.toml
    state.db                 # SQLite, WAL mode
    runs/2026-12-05T10-00-00Z.json
    lock                     # prevents concurrent runs
  <accountId>/
    mail/
      objects/ab/cd/<sha256>.eml[.zst]
      mailboxes.json         # mailbox tree: id, name, parentId, role, sharing...
      mailboxes-removed.json # mailboxes gone from the server, once there are any
      index.jsonl            # one line per email; rebuilt from state.db
    contacts/
      <addressBookId>/<contactId>.json
      <addressBookId>/<contactId>.vcf       # if export enabled
      <addressBookId>/<contactId>.<sha256>.blob  # photos and other blobs
      addressbooks.json      # and addressbooks-removed.json
    calendars/
      <calendarId>/<eventId>.json
      <calendarId>/<eventId>.ics            # if export enabled
      <calendarId>/<eventId>.<sha256>.blob  # attachments
      calendars.json         # and calendars-removed.json
    sieve/
      <scriptId>.sieve
      scripts.json           # id, name, isActive, blobId, sha256
    settings/
      identities.json
      vacation.json
      quota.json
      maskedemail.json
    .trash/                  # not used by mail (see below)
```

All writes go to a temp file in the same directory, `fsync`, then `rename`.
A real (non-dry) run first deletes the `.*.tmp` files an interrupted run left
behind (downloads and atomic writes alike), once it holds the lock.

Every JMAP id used as a path component (account, address book, calendar,
object and script ids) is encoded so that two ids differing only in case
never collide on case-insensitive filesystems (macOS APFS, Windows). JMAP
ids use `[A-Za-z0-9_-]`, so `^` is free: each uppercase letter becomes `^`
followed by its lowercase letter, everything else is kept. `Mab-C` is stored
as `^mab-^c`. The encoding is stable and reversible; `state.db` and the
JSON files keep the original ids, and `<accountId>` above stands for the
encoded form. Mail object paths use lowercase SHA-256 hex and are unaffected.

### Email: content-addressed eml store

- The raw RFC 5322 message (from the email's `blobId`) is stored once under
  its SHA-256. JMAP messages are immutable, so the file never changes.
- An email in several mailboxes is stored once; mailbox membership and
  keywords live in `state.db` and `index.jsonl`.
- Identical messages dedup within an account. Each account has its own object
  tree, so a message in two accounts is stored twice; restic or borg dedup it.
- `index.jsonl` (id, sha256, mailboxIds, keywords, receivedAt, size, subject,
  from) is a human/grep-friendly mirror of the state DB, rewritten atomically
  at the end of a run that changed mail, so the backup is usable without our
  tool. The run's final transaction sets a `_mail_index_stale` bookkeeping row
  in `sync_state`, deleted once the index is written, so an index an
  interrupted run left behind is rewritten by the next run.
- Optional per-file zstd. Leave off when the directory is backed up by
  restic/borg (they compress, and uncompressed files dedup better).
- Maildir/mbox are generated from the store on demand by the `export mail`
  command (see *Commands*), never as part of a run.

### Contacts and calendars

Native JSContact / JSCalendar JSON per object is the source of truth
(lossless, restorable via JMAP). vCard / iCalendar files are derived
exports, regenerated when the object changes.

Contacts: a card may belong to several address books (`addressBookIds`). Its
files live in the directory of the first address book id in sorted order; all
ids are in the item's `meta` (`addressBookIds`), and a card that moves between
books has its files relocated. Each item's `meta.files` lists the JSON and the
`.vcf`, which are trashed, deleted and purged together. `items.sha256` is the
hash of the JSON bytes. The vCard 4.0 export (`jmapvault.vcard`, RFC 9555
mapping) covers uid, kind, name (N/FN), nicknames, organizations, titles,
emails, phones, addresses, links/online services (URL), birth/death/wedding
dates, notes, keywords (CATEGORIES) and `updated` (REV); other properties are
only in the JSON.

Blobs: servers replace an inline photo or attachment by a `blobId`, which dies
with the object, so every blob an object refers to is stored next to its JSON as
`<id>.<sha256>.blob`. `meta.blobs` maps each `blobId` to its path and hash, and
the files are in `meta.files`, so they are trashed, moved and purged with the
object. A blob that cannot be fetched is an error, listed in `meta.missingBlobs`,
and does not hold back the JSON; the object is fetched again on the next run.
Objects stored before blobs were (no `meta.blobs`) are fetched again once.

Containers gone from the server: the index files mirror the current list, but
items deleted along with their mailbox, address book or calendar still refer to
it. Its last known row moves to `<index>-removed.json` with a `removedAt`, for
`export` and `restore` to name it. With `allow_delete = true` the row is dropped
after `delete_grace_days`, like the items.

Calendars (beta, draft-ietf-jmap-calendars, JSCalendar) follow the same
scheme as contacts, through a shared `ObjectSyncer` base
(`syncers/objects.py`). Mail, contacts and calendars share one planner,
`PlannedSyncer` (`syncers/planning.py`): listing, `/changes`, resync,
pending retries and container-list changes are decided there, and each
syncer only says when a stored item is present. Calendars: `CalendarEvent`
objects in `Calendar` containers, JSON at
`<account>/calendars/<calendarId>/<eventId>.json`, `calendars.json` for the
container list, `meta.calendarIds`, and the `.ics` next to the JSON when
`calendars.exports` contains `ics`. Events are listed with `CalendarEvent/query`
without `expandRecurrences` and stored as the server returns them: a recurring
event is one master with its `recurrenceRule` (jscalendarbis) or
`recurrenceRules` (RFC 8984) and `recurrenceOverrides`; occurrences are never
expanded. The iCalendar export (`jmapvault.ical`, `icalendar` library) maps
uid, `updated`/`created` (DTSTAMP, LAST-MODIFIED), start with `timeZone`
(TZID, UTC `Z`, floating, or a date for `showWithoutTime`), duration (DTEND for
all-day events), title, description, locations (joined names), status,
`freeBusyStatus` (TRANSP), privacy (CLASS), priority, sequence, keywords
(CATEGORIES), recurrence rules (frequency, interval, count, until, byDay,
byMonthDay, byMonth, and the other numeric `by*` fields; `until` is converted
to UTC), excluded rules (EXRULE), excluded overrides (EXDATE), other overrides (an RDATE, since they may
add an occurrence, and an extra VEVENT with RECURRENCE-ID, patch paths
applied), participants (one ORGANIZER, from the owner, preferably the one
`organizerCalendarAddress` names, or from that property; other owners are
attendees; ATTENDEE with CN, PARTSTAT, ROLE, CUTYPE, RSVP) and
offset or absolute alerts (VALARM). VTIMEZONE components are generated by
`icalendar` (its bundled tz data, up to 2037); an unknown zone name degrades to
a floating time. Everything else is only in the JSON.

Sieve: scripts are listed in full on every run (RFC 9661 has no `/changes`);
a blob is downloaded only when its `blobId` changed. Settings: identities,
vacation response, quotas and Fastmail masked emails are fetched in full every
run and a file is rewritten only when its content changed. The `settings`
syncer runs for an account advertising any of `submission`,
`vacationresponse`, `quota` or `https://www.fastmail.com/dev/maskedemail`, and
fetches each part only when its own capability is advertised.

## State

SQLite at `.jmapvault/state.db`. Chosen because it is a single file that moves
with the data, gives atomic transactions, and is queryable for `status`.

```sql
CREATE TABLE sync_state (
  account_id TEXT, data_type TEXT,     -- e.g. "Email", "Mailbox", "ContactCard"
  state TEXT,                          -- JMAP state string
  updated_at TEXT,
  PRIMARY KEY (account_id, data_type)
);

CREATE TABLE items (
  account_id TEXT, data_type TEXT, item_id TEXT,
  path TEXT,                           -- relative to destination
  sha256 TEXT,
  meta TEXT,                           -- JSON: mailboxIds, keywords, etc.
  first_seen TEXT, last_seen TEXT,
  deleted_at TEXT,                     -- tombstone; NULL when live
  PRIMARY KEY (account_id, data_type, item_id)
);

CREATE TABLE runs (
  id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT,
  dry_run INTEGER, exit_code INTEGER,
  stats TEXT,                          -- JSON counts per type
  errors TEXT                          -- JSON list
);

CREATE TABLE pending (                 -- v2: items that failed, to retry
  account_id TEXT, data_type TEXT, item_id TEXT,
  attempts INTEGER,                    -- failed attempts so far
  last_error TEXT, updated_at TEXT,
  PRIMARY KEY (account_id, data_type, item_id)
);
```

Schema migrations are versioned (`PRAGMA user_version`); v2 adds `pending`,
v3 indexes `items.path` (the purge checks whether another item shares a file).

Commit discipline: a type's `sync_state.state` is only advanced after every
item from that `/changes` response (or listing) is durably written or
recorded in `pending`, in one transaction with the tombstones and `pending`
updates. A crash mid-run therefore replays at most one run's changes, and
writes are idempotent (content addressing, upserts).

Item errors do not hold the state back: one permanently failing item would
otherwise pin the type forever and make every run replay the same window.
The failed id goes to `pending` instead (`attempts` counts failures,
`last_error` keeps the latest message); `status` lists pending items and
counts, and the run report has a per-type `pending` count. Only type-level
failures (`/changes`, `/query` or the container `/get` failing) leave the
state where it was.

## Sync algorithm

Per account, per data type:

0. Every run first retries the type's `pending` ids: fetched again if not
   stored, refreshed if stored. Success removes them from `pending`; a
   `notFound` from `/get` tombstones the item and removes it; another
   failure bumps `attempts`.
1. No stored state → **full sync**: read the `state` first (`/get` with
   `ids: []`), then list all ids (see *Listing consistency*), `/get` in
   batches, write. Items already in `items` whose file exists are not fetched
   again (mail refreshes their `meta`). The captured state is stored once the
   listing is processed, even if some items failed (they are in `pending`).
2. Stored state → **incremental**: `/changes(sinceState, maxChanges)` until
   `hasMoreChanges` is false (`changes.collect_changes`, shared by all types).
   The pages are merged in order, the latest page winning: created+updated is
   created; created-then-destroyed stays destroyed (the item may already be
   stored, see below; tombstoning an unknown id is a no-op);
   destroyed-then-created (or updated) is live again and not destroyed.
   - `created` → fetch and write. An id already live with its file was
     written beyond the stored state (by a full listing, which stores the
     state read *before* listing, or by an earlier run that advanced past
     it); it takes the `updated` path so later edits are not lost.
   - `updated` → for email, `Email/get` of `mailboxIds` and `keywords` (content
     is immutable) and update `meta`. `size` and `receivedAt` are fetched too:
     they never change, so a difference means a rebuilt server reuses the id for
     another email. Mail then stops with an error before anything is written or
     downloaded; the rebuilt server needs a new backup directory. For other
     types, refetch, rewrite the JSON and exports, writing only files whose
     content changed.
   - `destroyed` → tombstone (`deleted_at`).
   - Enabled exports (vCard, iCalendar) are back-filled: live objects whose
     `meta["files"]` has no export are refetched and rewritten, so turning an
     export on later, or an export that failed, is caught up.
   - A `notFound` from any item `/get` tombstones the item.
   - Mailboxes: `Mailbox/changes`; if anything changed, all mailboxes are
     re-fetched and `mailboxes.json` is rewritten.
   - The new state is stored in the same transaction as the tombstones and
     `pending` updates (see *State*).
   - Deletion policy: with `allow_delete = true`, a tombstone older than
     `delete_grace_days` is purged from `items` and its file removed, unless any
     other item, live or still in its grace period, points at the same file. With
     `allow_delete = false` tombstones stay in `state.db` forever and are left
     out of `index.jsonl`. Mail files are never moved to `.trash/`: they are
     content-addressed and shared between items, so moving one would break the
     others; contacts, calendars and Sieve scripts (one file per item) are
     moved to `<account>/.trash/` at once when `allow_delete = false`, and
     deleted after the grace period when `allow_delete = true`.
3. `cannotCalculateChanges` (`ResyncRequired` in `jmapvault.changes`) →
   **resync**: list all ids, diff with `items`, fetch missing, tombstone
   vanished, refresh `meta` of the present ones, then store the state read
   before listing. Mail never re-downloads content already present; contacts and
   calendar events (small, mutable) refetch and rewrite every object, writing
   only files whose content changed.

**Container exclusions.** Mail (`mail.exclude_mailboxes`, path patterns, and
`mail.exclude_roles`, JMAP roles), contacts (`contacts.exclude_address_books`)
and calendars (`calendars.exclude_calendars`) share one implementation:
`container_filter.ContainerFilter` decides, `syncers.exclusions` applies it,
and each syncer declares a `ContainerKind` (object and container types, the
membership property, whether containers nest, how to read its rules from the
profile). Roles have their own key so a folder name can never be mistaken for
one.

- Matching: mailboxes are hierarchical. Patterns are split on `/` and matched
  segment by segment with `fnmatchcase` against the leading segments of the
  path, so a pattern also matches every subfolder; a role matches the mailbox
  or any ancestor. Address books and calendars are flat: a pattern matches
  the whole name, or the exact id (names may repeat; mailbox ids are not
  matched, since short server ids would collide with names).
- An object is excluded only when all its containers are (the semantics of
  JMAP's `inMailboxOtherThan` filter).

When rules are configured, or were in force on the last run, `plan()` fetches
`<Container>/get` (reused to write the container index file) and:

- drops missing objects that are only in excluded containers, using one
  `/get` of the membership property (mail adds `size`, for progress); the
  fetch path filters again for objects moved since. Stored contacts and
  events in excluded containers are not rewritten (only their membership in
  `meta` is updated, so a move is noticed), and the export back-fill skips
  them;
- with `allow_delete = true`, tombstones live items whose stored membership
  is all excluded, in the run's final transaction; the normal grace period
  and purge then apply. With `allow_delete = false` they stay and are never
  moved to `.trash/`;
- compares the excluded container ids with those stored by the last run (the
  `_<type>_exclusions` row of `sync_state`, a sorted JSON list; rows whose
  data type starts with `_` are bookkeeping and hidden from `status`). If a
  container excluded then still exists and is not now, `/changes` would never
  mention its objects, so the run does a full listing instead. After an unsettled listing
  the stored ids are not updated, so the next run lists again.

A rule that matches no container of the account is logged as a warning on
every run, dry or not. It is not an error: deleting a folder must not fail the
backup.

Objects moved into or out of an excluded container arrive as `updated`
through `/changes` and are handled by the rules above.

**Listing consistency.** `/query` is paged by `position`, so if an earlier
item is deleted between two page requests every later item shifts down and
one is skipped: it would never be backed up (`/changes` from the captured
state never mentions it) or, on resync, be tombstoned while still live.
Two safeguards (`syncers.consistency`):

- Each page's `queryState` is compared; if it changed during the listing,
  the listing is restarted, up to 3 attempts. If it never settles, the union
  of all ids seen is processed but the captured state is not stored (an
  error is reported), so the next run lists again.
- Ids that are live in `items` or pending but absent from the listing are
  only tombstoned when `/get` (`properties: ["id"]`) returns them in
  `notFound`; ids it still returns are fetched or refreshed like listed ones.

**Exports.** For contacts and calendars the export is rendered before any
file is written. The JSON is always written and recorded; if rendering or
writing the export fails, a warning error is reported, `meta["files"]` lists
only the JSON (a stale export is removed) and the back-fill rule above
retries it on the next run.

Mailboxes, address books and calendars (containers) are synced before their
items. Email blobs are downloaded by a pool of `concurrency` workers fed by a
prefetching `Email/get` pager, so a slow blob never holds back later pages;
results are committed to `state.db` every 100 downloads.

This mirrors IMAP CONDSTORE/QRESYNC and mbsync's journal, but JMAP's
`/changes` does the hard part server-side.

## Restore

`jmapvault restore TYPE` writes backed-up items to a JMAP account: the one they
came from, or another one (migration). It is the only command that changes data
on a server. `backup` stays read-only there.

Principles:

- *Nothing is written without `--apply`.* The default is a dry run that
  connects, compares and prints what would happen.
- *Add only.* Nothing on the server is ever deleted, and an existing item is
  changed only with `--on-conflict replace`.
- *The backup is not modified.* Restore opens `state.db` read-only like `export`
  and takes no lock, so it works from a read-only snapshot (`--from DIR`, such as
  a restic mount). A file purged meanwhile is a per-item error.
- *The server is the journal.* No restore state is kept. Each run compares the
  selection with the target, so an interrupted restore is resumed by running it
  again; this also covers a request whose outcome is unknown (writes are not
  retried after a timeout).
- *Ids are never compared.* A rebuilt server may hand out the same short ids for
  other objects, so matching goes by role, name and content, even when the
  target is the account the backup came from.

**Source and target.** `--profile` (or `--from DIR`) names the backup, `--to
PROFILE` the account to write to (default: the same profile). A second profile
is also how to use a write-capable credential for restores while scheduled
backups keep a read-only one. The target account is `--to-account`, else the
source account when the target is the server and user recorded in `meta.toml`,
else the primary account. A shared account's data must not land in a personal
one by accident, so `--to-account` is required when the backup holds several
accounts, when the same login no longer has the source account, and when only
one of `meta.toml` and the profile names a server and the source account is not
the primary one. A read-only account, or one without the
type's capability, is refused before anything is read.

**Selection.** Live items by default. `--deleted` selects the items deleted on
the server instead, `--deleted-since DATE` only those noticed since then. Also:
the container options (`--mailbox`, `--address-book`, `--calendar`, `--script`),
`--id`, and for mail `--since` / `--before` on `receivedAt`. An email chosen by
`--mailbox` keeps all its mailboxes.

**Containers.** Mailboxes are matched by role, then by path; address books and
calendars by name, then default to default (servers put the login in the default
name). One gone from the server goes to the same target as a live one of its
name. Missing ones are created, parents first. If a role is refused, the
mailbox is created without it. Only the containers the selected items need are
created, except that an unfiltered `restore mail` also recreates empty
mailboxes. `--into PATH` puts everything under a new parent instead
(`PATH/<mailbox path>`; a calendar or address book named `PATH/<name>`), beside
the live data and without roles. Sharing is recorded but never restored, since
principal ids mean nothing elsewhere.

**Conflicts** (`--on-conflict`, default `skip`)

| Type | Same item when | `replace` | `duplicate` |
|---|---|---|---|
| Mail | same size and Message-ID; without a Message-ID, same size and SHA-256 | set mailboxes and keywords | import again, every run |
| Contacts, events | same `uid` | patch to the backed-up properties | copy under a derived `uid`, even if the original is gone |
| Sieve | same name | replace the content | `<name> (restored)` |
| Identities | same address and name | update | not offered |
| Vacation response | target has a text | replace, disabled | not offered |

- Live emails are paired one to one, those in the same mailbox first, so two
  separate copies of a message stay two. Deleted ones are not: some servers give a moved message a new id, which
  leaves tombstones of messages that still exist. For the same reason `replace`
  with `--deleted` leaves a message found on the server as it is.
- Of several items deleted under one `uid` or script name, only the last deleted
  is restored.
- A message that cannot be downloaded for comparison is a per-item error, not
  imported: it could be a second copy. So is a copy the server refuses as
  `alreadyExists` with `--into` or `duplicate`.
- With `--into`, only what is already under `PATH` counts as existing for mail.
  A `uid` must be unique in an account, so a contact or event that also exists
  elsewhere gets a `uid` derived (UUIDv5) from the original and `PATH`: a second
  run finds it. Group `members` follow the new uids.

Fidelity and safety:

- Mail: the raw message, checked against its SHA-256, is uploaded and passed to
  `Email/import` with its keywords, mailboxes and `receivedAt`.
- Contacts and events: the native JSON minus server-set properties (`id`,
  `isOrigin`, `utcStart`, ...). Blobs are uploaded again and their `blobId`
  rewritten. A reference whose blob is not in the backup, or damaged there, is
  dropped and reported; `replace` then keeps what the server has in its place.
- Events are sent with `sendSchedulingMessages: false`: no invitations.
- Sieve scripts are created inactive, and the vacation response disabled. The
  report names the script that was active. `replace` on the active script does
  take effect.
- An identity whose address the target account does not own is refused by the
  server and listed as a problem.
- Quotas and masked emails are not restored: the server decides both (Fastmail
  chooses the address of a new masked email).
- Mail deleted from the trash was last seen there, so it goes back there, where a
  server may purge it again. The report says so; `--into` avoids it.

**Errors.** As for backups, a failed item is listed and the rest goes on (exit
1). A refused credential, a read-only account or a full quota ends the restore
(exit 2), with what was done so far still reported.

## Discovery

`jmapvault discover` connects, reads the session and prints each capability
with its backup status:

| Capability | Status |
|---|---|
| `urn:ietf:params:jmap:mail` | supported |
| `urn:ietf:params:jmap:contacts` | supported |
| `urn:ietf:params:jmap:calendars` | supported (beta) |
| `urn:ietf:params:jmap:sieve` | supported |
| `urn:ietf:params:jmap:submission` | supported (identities) |
| `urn:ietf:params:jmap:vacationresponse` | supported |
| `urn:ietf:params:jmap:quota` | supported (informational) |
| `https://www.fastmail.com/dev/maskedemail` | supported |
| `urn:ietf:params:jmap:filenode` | not supported |
| `urn:ietf:params:jmap:websocket` and others | not applicable |
| unknown URIs | not supported (listed) |

It also lists accounts (name, personal/shared, read-only) and the
server's limits (`maxObjectsInGet`, `maxConcurrentRequests`, upload/download
sizes), which seed the batch size and concurrency defaults.

## Commands

```text
jmapvault [--config PATH] [--profile NAME] [-v] [--log-format text|json] CMD
jmapvault init [--server URL] [--user U] [--destination DIR] [--auth METHOD]
               [--password-command CMD] [--store-in-keyring]
jmapvault auth test                    # connect and show the session
jmapvault auth set [--stdin]           # store the secret in the keyring
jmapvault auth login                   # oauth2: authorize, store the token
jmapvault auth logout                  # oauth2: delete the stored token
jmapvault discover [--json]
jmapvault containers [--type T ...] [--json]  # containers and whether backed up
jmapvault mailboxes [--json]           # containers --type mail
jmapvault backup [--only TYPES] [--dry-run] [--repair] [--concurrency N]
                 [--progress auto|rich|log|none] [--all-profiles] [--init]
                 [--max-duration DURATION]
jmapvault status
jmapvault verify [--deep] [--json]     # state vs files; --deep re-hashes
jmapvault export mail --format maildir|mbox --output DIR [--account ID]
                 [--mailbox NAME_OR_ID ...] [--include-deleted] [--force]
jmapvault export contacts [--format vcf] --output DIR [--account ID] [--force]
jmapvault export calendars [--format ics] --output DIR [--account ID] [--force]
jmapvault restore mail|contacts|calendars|sieve|settings [--apply]
                 [--from DIR] [--account ID] [--to PROFILE] [--to-account ID]
                 [--on-conflict skip|replace|duplicate] [selection] [--into PATH]
```

- Global options go before the subcommand. `--profile` selects the profile
  and may be omitted when the config holds a single one.
- `auth set` prompts for the secret (hidden, with confirmation), or reads it
  from stdin with `--stdin`, stores it in the keyring under the profile's
  entry name and sets `credential = "keyring"`. The secret is never echoed.
- `backup --all-profiles` runs every profile in turn, sorted by name, each
  with its own lock and state, and prints a header and summary per profile.
  A fatal error in one profile does not stop the others. The exit code is
  the most severe of the per-profile codes (`exit_codes.worst_exit_code`:
  2, 3, 1, 0). It cannot be combined with `--profile`.
- `backup --max-duration` sets one deadline for the whole command. The engine
  runs each syncer in a cancel scope that ends then, and does not start the
  remaining ones. Cancelling is as safe as a crash: downloaded emails are
  committed in a shielded scope, and the sync state is only stored in a type's
  final transaction, so the next run plans the rest again. The report's
  `unfinished` lists the types cut short.
- `backup --repair` adds the live items with a missing file to the plan.
  Ordinary runs do not check, since that means one `stat` per stored file.
- `backup --dry-run` prints its plan, one line per account and data type, on
  stdout (a rich console); logs and progress stay on stderr.
- `export` is an on-demand, offline conversion of what is already in the
  backup (`jmapvault.export`): it opens `state.db` read-only like `verify`,
  reads the stored files, never connects and needs no credentials; the
  profile only supplies the destination. It is not a per-run export, so the
  `mail.exports` config key stays rejected. The output directory must be
  empty or absent (`--force` to reuse one) and outside the backup; files are
  written atomically. With several accounts, `--account` is required.
  - Maildir: Maildir++ layout. The mailbox with role `inbox` is the root
    (`cur/new/tmp`); every other mailbox is `.<Parent>.<Child>` with a
    `maildirfolder` marker. Names escape `.`, `/`, `%` and control
    characters as `%XX`; case-insensitive duplicates get `~<mailboxId>`.
    Messages are `<receivedAt epoch>.<sha256[:16]>.jmapvault:2,<flags>` in
    `cur/` (flags from `$draft` D, `$flagged` F, `$answered` R, `$seen` S,
    sorted); same-name collisions get a `_<n>` suffix. A message in several
    mailboxes is hard-linked from its first copy, else copied; mtime is
    `receivedAt`.
  - mbox: mboxrd, one file per mailbox at its escaped path
    (`Parent/Child.mbox`). The `From` line uses the first `from` address
    (else `MAILER-DAEMON`) and `asctime` of `receivedAt` in UTC; CRLF becomes
    LF, lines starting with any number of `>` then `From` get one more
    `>`, a blank line ends each message. No header is added.
  - Blobs are decompressed and checked against their sha256. A missing,
    unreadable or corrupt blob is listed and skipped (exit 1); a fatal
    problem (no `state.db`, unknown account or mailbox, output refused) is
    exit 2. Tombstoned emails are skipped unless `--include-deleted`.
  - Contacts: all live cards through `jscontact_to_vcard` into one
    `contacts.vcf`. Calendars: one `.ics` per calendar; each event is
    rendered with `jscalendar_to_ics`, parsed back with `icalendar`, and its
    VEVENTs merged into one VCALENDAR with VTIMEZONEs de-duplicated by TZID.

Exit codes: `0` success, `1` completed with item errors, `2` fatal
(config, auth, lock held, server unreachable after retries), `3` incomplete
(stopped by `--max-duration`).

## Errors, retries, concurrency

- API calls: `jmaplib`'s client retries safe failures (connect errors, 429,
  503; other 5xx and timeouts only for non-mutating requests) with a policy
  built from the profile's `retries` (`JitteredRetryPolicy`: exponential
  backoff, jittered; `Retry-After` honored up to `max_wait_seconds`, beyond
  which the error surfaces). Waits are bounded per attempt, attempts by
  `max_attempts`.
- Blob downloads are not retried by `jmaplib`, so `stamina` wraps them with
  the same settings (transport errors, 429, 5xx). A `Retry-After` is waited
  exactly, as for API calls; one longer than `max_wait_seconds` ends the
  download as a per-item error, retried next run. A retry restarts the
  download from scratch and discards the partial temp file. Each attempt also
  has a stall deadline (60 s plus size at 32 KiB/s, extended per chunk) so a
  trickling stream is abandoned and retried.
- Blob downloads stream to disk (`retry.download_blob_to`): the response is
  read chunk by chunk through `client.http` (same auth) from the URL built
  with `download_url`, into a temp file named `.dl-*.tmp` next to its final
  location (same filesystem). The sha256 of the uncompressed bytes is
  computed incrementally and, with `compress = "zstd"`, zstd compresses on
  the fly. `Store.put_blob_file` renames it into the content-addressed path,
  replacing a file already there (one left by a crash before its fsync may be
  damaged, and the bytes are the same otherwise); it deletes the temp file
  only when the object exists in the other compression variant. Mail defers
  durability: before
  each `state.db` commit, `Store.sync_files` fsyncs the batch's files and each
  touched directory once (in a thread), so no item is recorded before its file
  is durable. Memory per download is a few chunks, whatever the
  message size. An email whose length is not the `size` the server gave is a
  per-item error: a cut connection must not pass for a whole message. A stream
  over 2 GiB is aborted as a per-item error, never retried. Temp files left by a crash are reported by `verify` as stale
  temp files until the next run deletes them. Sieve scripts use the same
  path, fsync each file (off the event loop) and replace their file
  atomically.
- Exhausted retries become a per-item or per-type error, never a crash.
- Errors are also logged at WARNING with `account`, `data_type`, `item_id`.
- Per-item failures (bad blob, malformed object, a failed `/get` batch) are
  reported and recorded in `pending`; the type's state still advances and
  the next run retries them first.
- `jmaplib` refuses a whole `/get` response when one object holds invalid JSON
  text (an unpaired surrogate in a subject). `consistency.fetch_objects`
  splits such a batch in halves until the bad object is alone, so only that
  one goes to `pending`. Other errors fail the batch as a whole. Requested ids
  the server returns neither in `list` nor in `notFound` also go to `pending`.
- Per-type failures (`/changes` or `/query` method error) stop that type,
  not the run, and leave its state unchanged.
- A full, over-quota or read-only disk during a mail download is a per-type
  failure, not a per-item one: every later email would fail the same way.
- Authentication failures are fatal. A 401 on an API call or blob download
  (jmaplib `AuthenticationError`) or a refused OAuth refresh
  (`CredentialError`) becomes `AuthenticationFailed`, which every per-item
  and per-type handler re-raises instead of recording. Task groups unwrap
  it from the `ExceptionGroup` and cancel sibling downloads (in-flight
  temp files are removed). `run_backup` records one error entry, skips the
  remaining types, adds nothing to `pending`, leaves the type's sync state
  alone, still finishes the run record (exit code 2), writes the run
  report and releases the lock. The CLI exits 2 with a hint to run
  `jmapvault auth login` or `auth set`; `--all-profiles` goes on with the
  next profile.
- Concurrency: one task group per run; blob downloads and `/get` batches are
  bounded by a limiter sized from config and `maxConcurrentRequests`.
- A lock file in `.jmapvault/` prevents overlapping scheduled runs.
- End of run: summary table (per type: new, updated, deleted, errors,
  pending, bytes, duration), errors listed, run record written to `runs` and
  `runs/*.json`; both keep the last 1000 runs (`runreport.KEPT_RUNS`).

## Progress

- `--progress auto|rich|log|none` (default `auto`: rich when the console is a
  terminal, log lines otherwise).
- Rich: one task per type (per account when several accounts are backed up)
  with bar, items, bytes, elapsed, ETA. Totals come from the plan counts.
  Progress and log output share one stderr console.
- Log: one line per type every 30 s or 10%, and at finish.
- `Reporter.log` lines go through the `jmapvault.report` logger.
- `--log-format json`: one JSON object per line on stderr (`timestamp`,
  `level`, `logger`, `message`, plus `account`, `data_type`, `item_id` when
  set). `-v` enables DEBUG for `jmapvault` loggers only.

## Testing

- TDD throughout; unit tests mock JMAP HTTP with `respx`.
- Store/state tests use temp dirs and assert crash-safety (kill between
  write and state commit, rerun, check no loss or duplication).
- Integration tests against Stalwart in Docker (seed mail, contacts,
  calendars, sieve; run full + incremental; mutate; run again).

## Milestones

1. Project skeleton: uv, Typer app, config model, credential resolution,
   `init`, `auth test`.
2. `discover`: capability and account report.
3. State store and on-disk store: SQLite schema, migrations, atomic writes,
   lock, run records, `status`.
4. Mail full sync: mailboxes, email query, concurrent blob download into
   the eml store, `index.jsonl`.
5. Mail incremental: `/changes`, tombstones, `allow_delete`, resync fallback,
   `--dry-run`.
6. Reporting: rich progress / log fallback, `stamina` retries, error summary,
   exit codes, JSON logs.
7. Contacts (+ vCard export), Sieve, settings.
8. Calendars (beta, + iCalendar export).
9. `verify`, Stalwart integration tests, sample systemd timer and launchd
   plist.
10. Maildir/mbox/vCard/iCalendar `export`.
11. `restore` (see *Restore*).

## Risks

- `jmaplib` is young (first release Aug 2026) and calendars are experimental
  (draft spec): pin the version, wrap it, keep calendar backup marked beta.
- Server variance (Fastmail, Stalwart, Cyrus): test against Stalwart first;
  jmaplib also exposes legacy Fastmail/Cyrus contact APIs if needed.
- Large mailboxes: first run may be long; it must be resumable (it is, via
  per-batch state commits and idempotent writes).
