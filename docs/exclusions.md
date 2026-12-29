# Excluding mailboxes, address books and calendars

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
- `backup` logs the same warning on every run, for each account, since a
  mistyped pattern or a renamed folder means that it is backed up again. It
  does not change the exit code.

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
