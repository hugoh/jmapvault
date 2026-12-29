import copy
import logging
import re
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, get_args

import anyio
import httpx
import typer
from jmap import JMAPError
from jmap.aio import AsyncJMAPClient
from jmap.core.session import Session
from rich.console import Console

from jmapvault.config import (
    AuthMethod,
    Config,
    DataType,
    ProfileConfig,
    default_config_path,
    load_config,
    load_effective_config,
    parse_config,
    save_config,
    select_profile,
)
from jmapvault.container_report import EXCLUDABLE, container_report
from jmapvault.container_view import render_container_report
from jmapvault.credentials import KeyringTokenStore, build_auth, store_secret
from jmapvault.discovery import discover_session
from jmapvault.discovery_view import render_report
from jmapvault.engine import run_backup
from jmapvault.errors import CredentialError, JmapvaultError
from jmapvault.exit_codes import ExitCode, worst_exit_code
from jmapvault.export import (
    ExportFormat,
    ExportResult,
    export_calendars,
    export_contacts,
    export_mail,
)
from jmapvault.export.view import render_export_result
from jmapvault.logging_setup import LogFormat, configure_logging
from jmapvault.meta import check_meta, ensure_meta, prepare_destination
from jmapvault.oauth import login_oauth
from jmapvault.progress import ProgressMode, choose_reporter
from jmapvault.restore import Conflict, RestoreError, RestoreOptions, RestoreResult, run_restore
from jmapvault.restore.view import render_restore_result
from jmapvault.runreport import RunReport, run_report_path
from jmapvault.runreport_view import render_run_report
from jmapvault.session import connect
from jmapvault.state import StateDB, state_db_path
from jmapvault.status_view import render_status
from jmapvault.verify import verify_backup
from jmapvault.verify_view import render_verify_report

DEFAULT_PROFILE_NAME = "default"

app = typer.Typer(help="Back up a JMAP account.", no_args_is_help=True)
auth_app = typer.Typer(help="Check or update credentials.", no_args_is_help=True)
app.add_typer(auth_app, name="auth")
export_app = typer.Typer(
    help="Convert the stored backup to standard formats (offline).", no_args_is_help=True
)
app.add_typer(export_app, name="export")
restore_app = typer.Typer(
    help="Write backed-up items back to a server; a dry run unless --apply.",
    no_args_is_help=True,
)
app.add_typer(restore_app, name="restore")


@dataclass
class Options:
    config_path: Path
    profile_name: str | None
    console: Console


def _options(ctx: typer.Context) -> Options:
    return ctx.obj


@app.callback()
def main(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Config file (env: JMAPVAULT_CONFIG)."),
    ] = None,
    profile: Annotated[str | None, typer.Option("--profile", help="Profile name.")] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
    log_format: Annotated[
        LogFormat,
        typer.Option("--log-format", help="Log format on stderr; json is one object per line."),
    ] = LogFormat.text,
) -> None:
    console = Console(stderr=True)
    configure_logging(log_format, verbose, console)
    ctx.obj = Options(config or default_config_path(), profile, console)


def _fail(message: str) -> typer.Exit:
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(ExitCode.FATAL)


def _fail_unexpected(error: Exception) -> typer.Exit:
    logging.getLogger(__name__).debug("unexpected failure", exc_info=error)
    return _fail(str(error))


@app.command()
def discover(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Print the report as JSON.")] = False,
) -> None:
    """Report server capabilities and what can be backed up."""
    report = _with_session(_options(ctx), discover_session)
    if as_json:
        typer.echo(report.model_dump_json(indent=2))
    else:
        render_report(report, Console())


class ContainerType(StrEnum):
    mail = "mail"
    contacts = "contacts"
    calendars = "calendars"


JsonOption = Annotated[bool, typer.Option("--json", help="Print the report as JSON.")]


@app.command()
def containers(
    ctx: typer.Context,
    types: Annotated[
        list[ContainerType] | None,
        typer.Option("--type", help="mail, contacts or calendars; repeatable (default: all)."),
    ] = None,
    as_json: JsonOption = False,
) -> None:
    """List mailboxes, address books and calendars, and whether they are backed up."""
    _show_containers(_options(ctx), [t.value for t in types] if types else None, as_json)


@app.command()
def mailboxes(ctx: typer.Context, as_json: JsonOption = False) -> None:
    """List mailboxes and whether they are backed up (containers --type mail)."""
    _show_containers(_options(ctx), ["mail"], as_json)


def _show_containers(options: Options, requested: list[str] | None, as_json: bool) -> None:
    profile = _load_profile(options)
    configured = [name for name in profile.types if name in EXCLUDABLE]
    if requested is None:
        data_types = configured
    else:
        missing = [name for name in requested if name not in configured]
        if missing:
            raise _fail(f"{', '.join(missing)} not in the profile's types")
        data_types = list(dict.fromkeys(requested))

    async def run(client: AsyncJMAPClient):
        return await container_report(profile, client, data_types)

    report = _connect_and_run(profile, run)
    if as_json:
        typer.echo(report.model_dump_json(indent=2))
    else:
        render_container_report(report, Console())


_DURATION = re.compile(r"(?:(?P<hours>\d+)h)?(?:(?P<minutes>\d+)m)?(?:(?P<seconds>\d+)s)?")


def parse_duration(text: str) -> timedelta:
    match = _DURATION.fullmatch(text)
    parts = match.groupdict(default="0") if match else {}
    duration = timedelta(**{unit: int(value) for unit, value in parts.items()})
    if not duration:
        raise typer.BadParameter(f"{text!r} is not a duration such as 45s, 90m, 2h or 1h30m")
    return duration


@app.command()
def backup(
    ctx: typer.Context,
    only: Annotated[
        str | None,
        typer.Option(help="Comma-separated data types to back up (default: all configured)."),
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show what would change; write nothing.")
    ] = False,
    repair: Annotated[
        bool, typer.Option("--repair", help="Also fetch again stored items whose files are gone.")
    ] = False,
    concurrency: Annotated[
        int | None,
        typer.Option(min=1, help="Parallel downloads (overrides the profile)."),
    ] = None,
    progress: Annotated[
        ProgressMode,
        typer.Option(help="Progress display: rich bars on a terminal, log lines otherwise."),
    ] = ProgressMode.auto,
    all_profiles: Annotated[
        bool,
        typer.Option("--all-profiles", help="Back up every profile in turn, sorted by name."),
    ] = False,
    max_duration: Annotated[
        timedelta | None,
        typer.Option(
            parser=parse_duration,
            metavar="DURATION",
            help="Stop after this long (90m, 1h30m), keep what was fetched and exit 3.",
        ),
    ] = None,
    init_destination: Annotated[
        bool,
        typer.Option("--init", help="Start a new backup if the directory is empty or absent."),
    ] = False,
) -> None:
    """Run a backup."""
    deadline = time.monotonic() + max_duration.total_seconds() if max_duration else None
    options = _options(ctx)
    requested = _parse_types(only)
    if not all_profiles:
        profile = _load_profile(options)
        _check_selection(requested, [profile])
        raise typer.Exit(
            _backup_profile(
                options,
                profile,
                requested,
                concurrency,
                dry_run,
                progress,
                repair,
                init_destination=init_destination,
                deadline=deadline,
            )
        )
    if options.profile_name is not None:
        raise _fail("--all-profiles cannot be combined with --profile")
    config = _load_config(options)
    if not config.profiles:
        raise _fail("no profiles configured; run `jmapvault init`")
    _check_selection(requested, list(config.profiles.values()))
    use_env = len(config.profiles) == 1
    exit_code = ExitCode.OK
    for name in sorted(config.profiles):
        Console().print(f"== Profile {name} ==", markup=False, highlight=False)
        profile = config.profiles[name]
        try:
            code = _backup_profile(
                options,
                profile,
                requested,
                concurrency,
                dry_run,
                progress,
                repair,
                use_env=use_env,
                init_destination=init_destination,
                deadline=deadline,
            )
        except typer.Exit as fatal:
            code = fatal.exit_code
        exit_code = worst_exit_code(exit_code, code)
    raise typer.Exit(exit_code)


def _backup_profile(
    options: Options,
    profile: ProfileConfig,
    requested: set[str] | None,
    concurrency: int | None,
    dry_run: bool,
    progress: ProgressMode,
    repair: bool,
    *,
    use_env: bool = True,
    init_destination: bool = False,
    deadline: float | None = None,
) -> int:
    if concurrency is not None:
        profile = copy.replace(profile, concurrency=concurrency)
    reporter = choose_reporter(progress, options.console)

    async def run(client: AsyncJMAPClient) -> RunReport:
        return await run_backup(
            profile,
            client,
            only=requested,
            dry_run=dry_run,
            reporter=reporter,
            repair=repair,
            deadline=deadline,
        )

    try:
        if not dry_run:
            prepare = prepare_destination if init_destination else check_meta
            prepare(profile.destination, server=profile.server, user=profile.user)
        with reporter:
            report = _connect_and_run(profile, run, use_env=use_env)
    except (OSError, sqlite3.Error) as error:
        raise _fail_unexpected(error) from error
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    report_path = None if dry_run else run_report_path(profile.destination, report.started_at)
    render_run_report(report, Console(), report_path)
    return report.exit_code


def _check_selection(requested: set[str] | None, profiles: list[ProfileConfig]) -> None:
    """Refuse ``--only`` types no profile is configured for: they would not be backed up."""
    if requested is None:
        return
    configured = {name for profile in profiles for name in profile.types}
    missing = sorted(requested - configured)
    if missing:
        raise _fail(f"--only: {', '.join(missing)} not in the configured types")


def _parse_types(value: str | None) -> set[str] | None:
    if value is None:
        return None
    requested = {name.strip() for name in value.split(",") if name.strip()}
    known = set(get_args(DataType))
    unknown = sorted(requested - known)
    if unknown:
        raise _fail(
            f"unknown data type(s) {', '.join(unknown)}; choose from {', '.join(sorted(known))}"
        )
    if not requested:
        raise _fail("--only names no data type")
    return requested


@app.command()
def status(ctx: typer.Context) -> None:
    """Show the state of the backup."""
    profile = _load_profile(_options(ctx))
    db_path = state_db_path(profile.destination)
    console = Console()
    if not db_path.exists():
        console.print("No runs recorded yet.")
        return
    try:
        with StateDB(db_path, read_only=True) as db:
            render_status(db, console)
    except (OSError, sqlite3.Error) as error:
        raise _fail_unexpected(error) from error
    except JmapvaultError as error:
        raise _fail(str(error)) from error


@app.command()
def verify(
    ctx: typer.Context,
    deep: Annotated[bool, typer.Option("--deep", help="Re-hash stored content.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the report as JSON.")] = False,
) -> None:
    """Check the backup files against the state database (offline)."""
    profile = _load_profile(_options(ctx))
    try:
        report = verify_backup(profile.destination, deep=deep)
    except (OSError, sqlite3.Error) as error:
        raise _fail_unexpected(error) from error
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    if as_json:
        typer.echo(report.model_dump_json(indent=2))
    else:
        render_verify_report(report, Console())
    raise typer.Exit(report.exit_code)


OutputOption = Annotated[
    Path, typer.Option("--output", help="Directory to write to (must be empty or absent).")
]
AccountOption = Annotated[
    str | None, typer.Option("--account", help="Account id (needed when several have data).")
]
ForceOption = Annotated[
    bool, typer.Option("--force", help="Export into a non-empty output directory; old files stay.")
]


class ContactsFormat(StrEnum):
    vcf = "vcf"


class CalendarsFormat(StrEnum):
    ics = "ics"


@export_app.command("mail")
def export_mail_command(
    ctx: typer.Context,
    format: Annotated[
        ExportFormat, typer.Option("--format", help="maildir (Maildir++ folders) or mbox (mboxrd).")
    ],
    output: OutputOption,
    account: AccountOption = None,
    mailbox: Annotated[
        list[str] | None,
        typer.Option("--mailbox", help="Mailbox name, path (A/B) or id; repeatable."),
    ] = None,
    include_deleted: Annotated[
        bool, typer.Option("--include-deleted", help="Also export emails deleted on the server.")
    ] = False,
    force: ForceOption = False,
) -> None:
    """Export backed-up email to Maildir or mbox."""
    destination = _load_profile(_options(ctx)).destination
    _run_export(
        lambda: export_mail(
            destination,
            output,
            format,
            account=account,
            mailboxes=mailbox or [],
            include_deleted=include_deleted,
            force=force,
        ),
        item_noun="message",
        container_noun="mailbox",
    )


@export_app.command("contacts")
def export_contacts_command(
    ctx: typer.Context,
    output: OutputOption,
    format: Annotated[ContactsFormat, typer.Option("--format", help="Output format.")] = (
        ContactsFormat.vcf
    ),
    account: AccountOption = None,
    force: ForceOption = False,
) -> None:
    """Export backed-up contacts to a single contacts.vcf."""
    destination = _load_profile(_options(ctx)).destination
    _run_export(
        lambda: export_contacts(destination, output, account=account, force=force),
        item_noun="contact",
        container_noun="file",
    )


@export_app.command("calendars")
def export_calendars_command(
    ctx: typer.Context,
    output: OutputOption,
    format: Annotated[CalendarsFormat, typer.Option("--format", help="Output format.")] = (
        CalendarsFormat.ics
    ),
    account: AccountOption = None,
    force: ForceOption = False,
) -> None:
    """Export backed-up calendars to one .ics file per calendar."""
    destination = _load_profile(_options(ctx)).destination
    _run_export(
        lambda: export_calendars(destination, output, account=account, force=force),
        item_noun="event",
        container_noun="calendar",
    )


def _run_export(run: Callable[[], ExportResult], *, item_noun: str, container_noun: str) -> None:
    try:
        result = run()
    except (OSError, sqlite3.Error) as error:
        raise _fail_unexpected(error) from error
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    render_export_result(result, Console(), item_noun=item_noun, container_noun=container_noun)
    raise typer.Exit(result.exit_code)


ApplyOption = Annotated[
    bool, typer.Option("--apply", help="Write to the server (default: only show what would be).")
]
FromOption = Annotated[
    Path | None,
    typer.Option("--from", help="Backup directory (default: the profile's), e.g. a snapshot."),
]
ToOption = Annotated[
    str | None, typer.Option("--to", help="Profile to restore to (default: the backup's own).")
]
ToAccountOption = Annotated[
    str | None, typer.Option("--to-account", help="Account id to restore to.")
]
ConflictOption = Annotated[
    Conflict, typer.Option("--on-conflict", help="What to do with items already on the server.")
]
IdOption = Annotated[
    list[str] | None, typer.Option("--id", help="Item id in the backup; repeatable.")
]
DeletedOption = Annotated[
    bool, typer.Option("--deleted", help="Restore items deleted on the server, not live ones.")
]
DeletedSinceOption = Annotated[
    datetime | None,
    typer.Option(
        "--deleted-since", formats=["%Y-%m-%d"], help="Like --deleted, only since this day (UTC)."
    ),
]
IntoOption = Annotated[
    str | None, typer.Option("--into", help="Restore under this name (A/B), beside live data.")
]
ProgressOption = Annotated[ProgressMode, typer.Option(help="Progress display.")]


def _utc(day: datetime | None) -> datetime | None:
    return day.replace(tzinfo=UTC) if day is not None else None


@restore_app.command("mail")
def restore_mail_command(
    ctx: typer.Context,
    mailbox: Annotated[
        list[str] | None,
        typer.Option("--mailbox", help="Mailbox name, path (A/B) or id; repeatable."),
    ] = None,
    item_id: IdOption = None,
    since: Annotated[
        datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Only mail received from this day on (UTC)."),
    ] = None,
    before: Annotated[
        datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Only mail received before this day (UTC)."),
    ] = None,
    deleted: DeletedOption = False,
    deleted_since: DeletedSinceOption = None,
    into: IntoOption = None,
    on_conflict: ConflictOption = Conflict.skip,
    from_directory: FromOption = None,
    account: AccountOption = None,
    to: ToOption = None,
    to_account: ToAccountOption = None,
    apply: ApplyOption = False,
    progress: ProgressOption = ProgressMode.auto,
) -> None:
    """Restore email, with its mailboxes, keywords and dates."""
    options = RestoreOptions(
        apply=apply,
        account=account,
        to_account=to_account,
        conflict=on_conflict,
        containers=tuple(mailbox or ()),
        ids=tuple(item_id or ()),
        deleted=deleted,
        deleted_since=_utc(deleted_since),
        since=_utc(since),
        before=_utc(before),
        into=into,
    )
    _run_restore(_options(ctx), "mail", options, from_directory, to, progress)


@restore_app.command("contacts")
def restore_contacts_command(
    ctx: typer.Context,
    address_book: Annotated[
        list[str] | None,
        typer.Option("--address-book", help="Address book name or id; repeatable."),
    ] = None,
    item_id: IdOption = None,
    deleted: DeletedOption = False,
    deleted_since: DeletedSinceOption = None,
    into: IntoOption = None,
    on_conflict: ConflictOption = Conflict.skip,
    from_directory: FromOption = None,
    account: AccountOption = None,
    to: ToOption = None,
    to_account: ToAccountOption = None,
    apply: ApplyOption = False,
    progress: ProgressOption = ProgressMode.auto,
) -> None:
    """Restore contacts, with their photos."""
    options = RestoreOptions(
        apply=apply,
        account=account,
        to_account=to_account,
        conflict=on_conflict,
        containers=tuple(address_book or ()),
        ids=tuple(item_id or ()),
        deleted=deleted,
        deleted_since=_utc(deleted_since),
        into=into,
    )
    _run_restore(_options(ctx), "contacts", options, from_directory, to, progress)


@restore_app.command("calendars")
def restore_calendars_command(
    ctx: typer.Context,
    calendar: Annotated[
        list[str] | None, typer.Option("--calendar", help="Calendar name or id; repeatable.")
    ] = None,
    item_id: IdOption = None,
    deleted: DeletedOption = False,
    deleted_since: DeletedSinceOption = None,
    into: IntoOption = None,
    on_conflict: ConflictOption = Conflict.skip,
    from_directory: FromOption = None,
    account: AccountOption = None,
    to: ToOption = None,
    to_account: ToAccountOption = None,
    apply: ApplyOption = False,
    progress: ProgressOption = ProgressMode.auto,
) -> None:
    """Restore calendar events (beta); no invitation is sent."""
    options = RestoreOptions(
        apply=apply,
        account=account,
        to_account=to_account,
        conflict=on_conflict,
        containers=tuple(calendar or ()),
        ids=tuple(item_id or ()),
        deleted=deleted,
        deleted_since=_utc(deleted_since),
        into=into,
    )
    _run_restore(_options(ctx), "calendars", options, from_directory, to, progress)


@restore_app.command("sieve")
def restore_sieve_command(
    ctx: typer.Context,
    script: Annotated[
        list[str] | None, typer.Option("--script", help="Script name or id; repeatable.")
    ] = None,
    deleted: DeletedOption = False,
    deleted_since: DeletedSinceOption = None,
    on_conflict: ConflictOption = Conflict.skip,
    from_directory: FromOption = None,
    account: AccountOption = None,
    to: ToOption = None,
    to_account: ToAccountOption = None,
    apply: ApplyOption = False,
) -> None:
    """Restore Sieve scripts, without activating them."""
    options = RestoreOptions(
        apply=apply,
        account=account,
        to_account=to_account,
        conflict=on_conflict,
        containers=tuple(script or ()),
        deleted=deleted,
        deleted_since=_utc(deleted_since),
    )
    _run_restore(_options(ctx), "sieve", options, from_directory, to, ProgressMode.none)


@restore_app.command("settings")
def restore_settings_command(
    ctx: typer.Context,
    on_conflict: ConflictOption = Conflict.skip,
    from_directory: FromOption = None,
    account: AccountOption = None,
    to: ToOption = None,
    to_account: ToAccountOption = None,
    apply: ApplyOption = False,
) -> None:
    """Restore identities and the vacation response, which stays disabled."""
    if on_conflict is Conflict.duplicate:
        raise _fail("--on-conflict duplicate does not apply to settings")
    options = RestoreOptions(
        apply=apply, account=account, to_account=to_account, conflict=on_conflict
    )
    _run_restore(_options(ctx), "settings", options, from_directory, to, ProgressMode.none)


def _run_restore(
    options: Options,
    data_type: str,
    restore_options: RestoreOptions,
    from_directory: Path | None,
    to: str | None,
    progress: ProgressMode,
) -> None:
    config = _load_config(options)
    try:
        if from_directory is None:
            destination = select_profile(config, options.profile_name)[1].destination
        else:
            destination = from_directory.expanduser()
        _, profile = select_profile(config, to or options.profile_name)
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    if data_type == "calendars" and "calendars" not in profile.types:
        # The connection only knows the experimental calendar methods when asked for them.
        profile = copy.replace(profile, types=[*profile.types, "calendars"])
    reporter = choose_reporter(progress, options.console)

    async def run(client: AsyncJMAPClient) -> RestoreResult:
        return await run_restore(destination, data_type, profile, client, restore_options, reporter)

    try:
        if not state_db_path(destination).exists():
            raise RestoreError(f"{destination} holds no backup; nothing to restore")
        with reporter:
            result = _connect_and_run(profile, run)
    except (OSError, sqlite3.Error) as error:
        raise _fail_unexpected(error) from error
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    render_restore_result(result, Console())
    raise typer.Exit(result.exit_code)


@app.command()
def init(
    ctx: typer.Context,
    server: Annotated[str | None, typer.Option(help="JMAP server URL.")] = None,
    user: Annotated[str | None, typer.Option(help="Account login (email address).")] = None,
    auth: Annotated[AuthMethod | None, typer.Option(help="Authentication method.")] = None,
    destination: Annotated[Path | None, typer.Option(help="Backup directory.")] = None,
    password_command: Annotated[
        str | None, typer.Option(help="Command that prints the password.")
    ] = None,
    store_in_keyring: Annotated[
        bool,
        typer.Option("--store-in-keyring", help="Prompt for the secret and store it."),
    ] = False,
) -> None:
    """Create or update a profile and prepare its backup directory."""
    options = _options(ctx)
    name = options.profile_name or DEFAULT_PROFILE_NAME
    try:
        config = _existing_config(options.config_path)
        changes = {
            "server": server,
            "user": user,
            "auth": auth,
            "destination": str(destination.expanduser().absolute()) if destination else None,
            "password_command": password_command,
            "credential": "keyring" if store_in_keyring else None,
        }
        profile = _merged_profile(config, name, changes, options.config_path)
        ensure_meta(profile.destination, server=profile.server, user=profile.user)
        if store_in_keyring:
            secret = typer.prompt("Secret", hide_input=True, confirmation_prompt=True)
            store_secret(profile, secret)
            _warn_if_secret_is_shadowed(profile)
        config.profiles[name] = profile
        save_config(config, options.config_path)
    except (OSError, sqlite3.Error) as error:
        raise _fail_unexpected(error) from error
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    typer.echo(f"Profile {name!r} saved to {options.config_path}")


def _existing_config(path: Path) -> Config:
    return load_config(path) if path.exists() else Config()


def _merged_profile(
    config: Config, name: str, changes: Mapping[str, object], source: Path
) -> ProfileConfig:
    existing = config.profiles.get(name)
    values = existing.model_dump(mode="json", exclude_unset=True) if existing else {}
    values.update({key: value for key, value in changes.items() if value is not None})
    for required in ("user", "destination"):
        if required not in values:
            answer = typer.prompt(required.capitalize())
            if required == "destination":
                answer = str(Path(answer).expanduser().absolute())
            values[required] = answer
    parsed = parse_config({"profiles": {name: values}}, source)
    return parsed.profiles[name]


@auth_app.command("set")
def auth_set(
    ctx: typer.Context,
    from_stdin: Annotated[
        bool, typer.Option("--stdin", help="Read the secret from stdin instead of prompting.")
    ] = False,
) -> None:
    """Store the profile's secret in the system keyring."""
    options = _options(ctx)
    try:
        config = load_config(options.config_path)
        name, profile = select_profile(config, options.profile_name)
        if profile.auth == "oauth2":
            raise CredentialError(
                f"profile {name!r} uses OAuth2; run `jmapvault auth login` instead of `auth set`"
            )
        secret = _read_secret_from_stdin() if from_stdin else _prompt_secret()
        _, effective = _select_effective_profile(options)
        store_secret(effective, secret)
        _warn_if_secret_is_shadowed(profile)
        config.profiles[name] = _merged_profile(
            config, name, {"credential": "keyring"}, options.config_path
        )
        save_config(config, options.config_path)
    except OSError as error:
        raise _fail_unexpected(error) from error
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    typer.echo(f"Secret for profile {name!r} stored in the keyring")


def _warn_if_secret_is_shadowed(profile: ProfileConfig) -> None:
    if profile.password_command:
        typer.echo(
            "warning: the profile's password_command takes precedence over the keyring; "
            "remove it from the config to use the stored secret",
            err=True,
        )


def _prompt_secret() -> str:
    return typer.prompt("Secret", hide_input=True, confirmation_prompt=True)


def _read_secret_from_stdin() -> str:
    secret = sys.stdin.read().rstrip("\r\n")
    if not secret:
        raise CredentialError("no secret received on stdin")
    return secret


@auth_app.command("login")
def auth_login(ctx: typer.Context) -> None:
    """Authorize with OAuth2 and store the token in the system keyring."""
    options = _options(ctx)
    try:
        name, profile = _select_effective_profile(options)
        _require_oauth2(name, profile)
        login_oauth(profile, typer.echo)
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    typer.echo(f"Logged in; token for profile {name!r} stored in the keyring")


@auth_app.command("logout")
def auth_logout(ctx: typer.Context) -> None:
    """Delete the stored OAuth2 token."""
    options = _options(ctx)
    try:
        name, profile = _select_effective_profile(options)
        _require_oauth2(name, profile)
        removed = KeyringTokenStore(profile).delete()
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    typer.echo(
        f"Token for profile {name!r} deleted" if removed else f"No stored token for {name!r}"
    )


def _require_oauth2(name: str, profile: ProfileConfig) -> None:
    if profile.auth != "oauth2":
        raise CredentialError(f'profile {name!r} does not use auth = "oauth2"')


@auth_app.command("test")
def auth_test(ctx: typer.Context) -> None:
    """Connect to the server and show the session."""
    _with_session(_options(ctx), _print_session)


def _select_effective_profile(options: Options) -> tuple[str, ProfileConfig]:
    config = load_effective_config(options.config_path, options.profile_name)
    return select_profile(config, options.profile_name)


def _load_config(options: Options) -> Config:
    try:
        return load_effective_config(options.config_path, options.profile_name)
    except JmapvaultError as error:
        raise _fail(str(error)) from error


def _load_profile(options: Options) -> ProfileConfig:
    try:
        _, profile = _select_effective_profile(options)
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    return profile


def _with_session[T](options: Options, use: Callable[[Session], T]) -> T:
    async def run(client: AsyncJMAPClient) -> T:
        return use(client.session)

    return _connect_and_run(_load_profile(options), run)


def _connect_and_run[T](
    profile: ProfileConfig,
    use: Callable[[AsyncJMAPClient], Awaitable[T]],
    *,
    use_env: bool = True,
) -> T:
    try:
        auth = build_auth(profile, use_env=use_env)
        return anyio.run(_in_client, profile, auth, use)
    except JmapvaultError as error:
        raise _fail(str(error)) from error
    except (JMAPError, ValueError) as error:
        raise _fail(f"connection failed: {error}") from error


async def _in_client[T](
    profile: ProfileConfig,
    auth: httpx.Auth,
    use: Callable[[AsyncJMAPClient], Awaitable[T]],
) -> T:
    client = await connect(profile, auth)
    async with client:
        return await use(client)


def _print_session(session: Session) -> None:
    typer.echo(f"Authenticated as {session.username}")
    for account in session.accounts.values():
        kind = "personal" if account.is_personal else "shared"
        access = "read-only" if account.is_read_only else "read-write"
        typer.echo(f"  {account.id}  {account.name}  ({kind}, {access})")
