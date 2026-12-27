# Exporting

`jmapvault export` converts the stored backup to standard formats. It is
offline: it reads `state.db` read-only and the stored files, never contacts
the server and needs no credentials (the profile only names the backup
directory). The output directory must be empty or absent, unless `--force`.
`--force` deletes nothing: files of an earlier export stay, and a message whose
flags changed since then ends up twice in a Maildir. The output directory
cannot be inside the backup. With several accounts in the backup, pass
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
