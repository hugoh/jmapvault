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

or `pipx install jmapvault`. Python 3.12 or later is required.

## Documentation

The documentation is at <https://jmapvault.larve.net/>. Its home page has a
quick start that sets up a profile and runs a first backup in a few
commands.

Release notes are on the [releases page](https://github.com/hugoh/jmapvault/releases).

## Development

To install the development version: `uv tool install git+https://github.com/hugoh/jmapvault`.
To work on a checkout:

```sh
uv sync
uv tool install .   # install the checkout as the `jmapvault` command
uv run pytest
hk check        # lint and format checks; hk fix to apply fixes
```

Unit tests mock JMAP over HTTP and never touch a real server. Integration tests
run against a Stalwart server, in CI and locally:
`scripts/stalwart-test-server.sh` starts one. See
[DESIGN.md](https://github.com/hugoh/jmapvault/blob/main/DESIGN.md) for design
decisions.

## License

AGPL-3.0. See [LICENSE](https://github.com/hugoh/jmapvault/blob/main/LICENSE).
