# Goal

Name: jmapvault

Build a utility to backup email, calendar, contacts from a JMAP server.

Interface:

- primarily meant to run as a scheduled job; want to see some progress when
  running (with ETA?).
- modern CLI shape
- enable dry-run and state review

Feature: ability to discover JMAP data types (email, sieve, ...); point out
which data types are supported for backup and which are not.

Configuration: server definition, credentials stored securely (e.g., keyring,
encrypted file), backup location, what to backup (email, calendar, contacts,
...), whether to allow delete or not, ....

Backup format: propose different formats (e.g., mbox or maildir for email, vCard
for contacts, iCalendar for calendar) and allow the user to choose. Think about
formats that would play well with a backup utility (e.g., incremental backups,
deduplication, compression).

Design:

- Exponential backoff for retries on failures.
- Parallelize tasks.
- One error should not stop the entire process; log errors and continue; report
  them at the end.

Implementation approach:

- base the implementation on jmaplib in Python.
- tell me about the best way to store backup state - it should be stored close
  to the backup data, so that if the backup is moved, the state moves with it.
- Propose well-known, modern libraries (arg parse, logging, progress reporting,
  retries, etc.)
- is there a standard algorithm (or library) for sync'ing or state storage that
  is widely used in backup utilities?

Prior art:

- <https://github.com/stalwartlabs/vandelay>
- isync / mbsync
- <https://codeberg.org/derat/jmapsync>
