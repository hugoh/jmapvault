import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Protocol

import anyio
from jmap.aio import AsyncJMAPClient
from jmap.core.ids import Id
from jmap.core.session import CORE_URN, Session

from jmapvault.config import ProfileConfig
from jmapvault.errors import AuthenticationFailed, authentication_failure
from jmapvault.exit_codes import ExitCode, worst_exit_code
from jmapvault.lock import run_lock
from jmapvault.runreport import (
    KEPT_RUNS,
    ErrorEntry,
    RunReport,
    TypeStats,
    prune_run_reports,
    write_run_report,
)
from jmapvault.state import IN_MEMORY, StateDB, state_db_path, utc_now
from jmapvault.store import Store, remove_stale_temp_files

logger = logging.getLogger(__name__)


class Reporter(Protocol):
    def start(self, data_type: str, total: int | None, total_bytes: int | None = None) -> None: ...

    def advance(self, data_type: str, n: int = 1, bytes: int = 0) -> None: ...

    def finish(self, data_type: str) -> None: ...

    def log(self, message: str) -> None: ...


class _AccountReporter:
    """Prefixes data types with the account so several accounts get separate bars."""

    def __init__(self, inner: Reporter, account_id: str) -> None:
        self._inner = inner
        self._account_id = account_id

    def _key(self, data_type: str) -> str:
        return stats_key(self._account_id, data_type)

    def start(self, data_type: str, total: int | None, total_bytes: int | None = None) -> None:
        self._inner.start(self._key(data_type), total, total_bytes)

    def advance(self, data_type: str, n: int = 1, bytes: int = 0) -> None:
        self._inner.advance(self._key(data_type), n, bytes)

    def finish(self, data_type: str) -> None:
        self._inner.finish(self._key(data_type))

    def log(self, message: str) -> None:
        self._inner.log(message)


@dataclass
class Plan:
    """What a syncer would do; ``summary`` reads after "<account> <type>: "."""

    count: int
    summary: str


@dataclass
class SyncContext:
    client: AsyncJMAPClient
    account_id: Id
    data_type: str
    state: StateDB
    store: Store
    profile: ProfileConfig
    reporter: Reporter
    errors: list[ErrorEntry]
    plan_lines: list[str]
    limiter: anyio.CapacityLimiter
    dry_run: bool
    stats: TypeStats
    repair: bool = False

    def record_error(self, message: str, *, item_id: str | None = None) -> None:
        logger.warning(
            message,
            extra={"account": self.account_id, "data_type": self.data_type, "item_id": item_id},
        )
        self.stats.errors += 1
        self.errors.append(
            ErrorEntry(
                account=self.account_id,
                data_type=self.data_type,
                item_id=item_id,
                message=message,
            )
        )


class Syncer[P: Plan = Any](Protocol):
    """A syncer runs for an account that advertises any of ``capabilities``.

    ``P`` is the plan it makes and applies; the engine only passes it from one to the
    other, so a plain ``Syncer`` stands for any of them.
    """

    data_type: str

    @property
    def object_type(self) -> str | None:
        """The type its items are recorded under in ``state.db``; ``None`` when they are not."""
        ...

    @property
    def capabilities(self) -> tuple[str, ...]: ...

    async def plan(self, ctx: SyncContext) -> P: ...

    async def apply(self, ctx: SyncContext, plan: P) -> None: ...


def _app_version() -> str:
    try:
        return version("jmapvault")
    except PackageNotFoundError:
        return "unknown"


def stats_key(account_id: str, data_type: str) -> str:
    return f"{account_id}/{data_type}"


def describe_error(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


async def run_backup(
    profile: ProfileConfig,
    client: AsyncJMAPClient,
    *,
    only: set[str] | None,
    dry_run: bool,
    reporter: Reporter,
    repair: bool = False,
    deadline: float | None = None,
) -> RunReport:
    """Run every configured, requested and advertised data type for the chosen accounts.

    With ``repair``, stored items whose files are missing are fetched again.

    Past ``deadline``, a ``time.monotonic()`` value, the run stops where it is. What was
    fetched is recorded but the sync state is not, so the next run fetches the rest.

    A dry run takes no lock, never calls ``begin_run`` and writes nothing: it reads an
    existing state.db read-only (immutable) and falls back to an in-memory database
    when there is none, so ``plan()`` still sees "nothing synced yet".
    """
    from jmapvault.syncers import default_syncers

    syncers = default_syncers()
    destination = profile.destination
    if dry_run:
        with _dry_run_state(destination) as state:
            return await _execute(
                profile, client, state, only, True, reporter, syncers, repair, deadline
            )
    with run_lock(destination), StateDB(state_db_path(destination)) as state:
        remove_stale_temp_files(destination)
        run_id = state.begin_run(dry_run=False)
        try:
            report = await _execute(
                profile, client, state, only, False, reporter, syncers, repair, deadline
            )
        except BaseException as error:
            state.finish_run(
                run_id,
                exit_code=ExitCode.FATAL,
                stats={},
                errors=[ErrorEntry(message=describe_error(error)).model_dump()],
            )
            raise
        state.finish_run(
            run_id,
            exit_code=report.exit_code,
            stats=report.stats_payload(),
            errors=report.errors_payload(),
        )
        write_run_report(destination, report)
        state.prune_runs(KEPT_RUNS)
        prune_run_reports(destination, KEPT_RUNS)
    return report


def _dry_run_state(destination: Path) -> StateDB:
    path = state_db_path(destination)
    if path.exists():
        return StateDB(path, read_only=True)
    return StateDB(Path(IN_MEMORY))


async def _execute(
    profile: ProfileConfig,
    client: AsyncJMAPClient,
    state: StateDB,
    only: set[str] | None,
    dry_run: bool,
    reporter: Reporter,
    syncers: Mapping[str, Syncer],
    repair: bool,
    deadline: float | None,
) -> RunReport:
    started_at = utc_now()
    reporter.log(f"jmapvault {_app_version()}: starting backup of {profile.user}")
    session = client.session
    errors: list[ErrorEntry] = []
    plan_lines: list[str] = []
    stats: dict[str, TypeStats] = {}
    limiter = anyio.CapacityLimiter(
        max(1, min(profile.concurrency, session.limits.max_concurrent_requests))
    )
    store = Store(profile.destination)
    selected = [
        syncers[name]
        for name in profile.types
        if name in syncers and (only is None or name in only)
    ]
    known_accounts, unknown_accounts = _resolve_accounts(profile, session)
    for account_id in unknown_accounts:
        message = f"account {account_id!r} not found in session"
        logger.warning(message, extra={"account": account_id})
        errors.append(ErrorEntry(account=account_id, message=message))
    planned = [
        (syncer, account_id)
        for syncer in selected
        for account_id in _accounts_for(syncer, profile, session, known_accounts)
    ]
    _report_unavailable(profile, state, session, selected, planned, known_accounts, errors)
    fatal = False
    several_accounts = len({account_id for _, account_id in planned}) > 1
    reporter.log(f"connected: {len(planned)} data set(s) to back up")
    unfinished: list[str] = []
    for syncer, account_id in planned:
        key = stats_key(account_id, syncer.data_type)
        if deadline is not None and time.monotonic() >= deadline:
            unfinished.append(key)
            continue
        type_stats = TypeStats()
        stats[key] = type_stats
        ctx = SyncContext(
            client=client,
            account_id=account_id,
            data_type=syncer.data_type,
            state=state,
            store=store,
            profile=profile,
            reporter=_AccountReporter(reporter, account_id) if several_accounts else reporter,
            errors=errors,
            plan_lines=plan_lines,
            limiter=limiter,
            dry_run=dry_run,
            stats=type_stats,
            repair=repair,
        )
        try:
            if not await _run_syncer(syncer, ctx, deadline):
                unfinished.append(key)
        except AuthenticationFailed:
            fatal = True
            break
    exit_code = worst_exit_code(
        ExitCode.PARTIAL if errors else ExitCode.OK,
        ExitCode.INCOMPLETE if unfinished else ExitCode.OK,
        ExitCode.FATAL if fatal else ExitCode.OK,
    )
    if unfinished:
        logger.warning("time is up; not finished: %s", ", ".join(unfinished))
    reporter.log(f"backup finished with {len(errors)} error(s)")
    return RunReport(
        started_at=started_at,
        finished_at=utc_now(),
        dry_run=dry_run,
        exit_code=exit_code,
        stats=stats,
        errors=errors,
        plan=plan_lines,
        unfinished=unfinished,
    )


async def _run_syncer(syncer: Syncer, ctx: SyncContext, deadline: float | None) -> bool:
    """Returns whether the syncer got to its end, even with errors, before ``deadline``."""
    began = time.monotonic()
    label = f"{ctx.account_id} {ctx.data_type}"
    try:
        with anyio.move_on_after(None if deadline is None else deadline - began) as scope:
            ctx.reporter.log(f"{label}: planning")
            plan = await syncer.plan(ctx)
            if ctx.dry_run:
                ctx.stats.new = plan.count
                ctx.plan_lines.append(f"{ctx.account_id} {ctx.data_type}: {plan.summary}")
            else:
                ctx.reporter.log(f"{label}: {plan.summary}")
                await syncer.apply(ctx, plan)
                ctx.reporter.log(f"{label}: done in {time.monotonic() - began:.0f}s")
        return not scope.cancelled_caught
    except Exception as error:
        failure = authentication_failure(error)
        ctx.record_error(str(failure) if failure else describe_error(error))
        if failure:
            raise failure from error
        return True
    finally:
        ctx.stats.duration = time.monotonic() - began


def _report_unavailable(
    profile: ProfileConfig,
    state: StateDB,
    session: Session,
    selected: list[Syncer],
    planned: list[tuple[Syncer, Id]],
    known_accounts: list[Id],
    errors: list[ErrorEntry],
) -> None:
    """Report configured types no account offers, so they are never skipped in silence.

    Many servers lack some of the default types, so this is a warning when the profile
    lists the type and an info line otherwise. It is an error when the backup already
    holds items of that type for a chosen account: the server or the credential then
    lost access to data that used to be backed up. With ``accounts = "all"`` every stored
    account counts as chosen, so one that left the session altogether is reported too.
    """
    for syncer in selected:
        covered = {account_id for other, account_id in planned if other is syncer}
        chosen = _chosen_accounts(syncer, profile, session, known_accounts)
        stored = state.accounts_with_items(syncer.object_type) if syncer.object_type else set()
        # Without a primary account there is nothing to compare with: any stored one counts.
        any_stored = profile.accounts == "all" or not chosen
        lost = sorted((stored if any_stored else stored & set(chosen)) - covered)
        for account_id in lost:
            if account_id in session.accounts:
                message = (
                    f"{syncer.data_type} is no longer offered by the server for this account; "
                    "its backup is not being updated (check the credential's permissions)"
                )
            else:
                message = (
                    f"the account is no longer in the session; its {syncer.data_type} backup is "
                    "not being updated (if that is expected, list the accounts to back up in "
                    "`accounts`)"
                )
            extra = {"account": account_id, "data_type": syncer.data_type}
            logger.warning(message, extra=extra)
            errors.append(
                ErrorEntry(account=account_id, data_type=syncer.data_type, message=message)
            )
        if not covered and not lost:
            logger.log(
                logging.WARNING if "types" in profile.model_fields_set else logging.INFO,
                "%s: not offered by the server for this account; skipped",
                syncer.data_type,
                extra={"data_type": syncer.data_type},
            )


def accounts_to_back_up(syncer: Syncer, profile: ProfileConfig, session: Session) -> list[Id]:
    """The accounts a backup would run ``syncer`` for."""
    known, _ = _resolve_accounts(profile, session)
    return _accounts_for(syncer, profile, session, known)


def _resolve_accounts(profile: ProfileConfig, session: Session) -> tuple[list[Id], list[Id]]:
    if profile.accounts == "primary":
        return [], []
    if profile.accounts == "all":
        return list(session.accounts), []
    requested = [Id(account_id) for account_id in profile.accounts]
    known = [account_id for account_id in requested if account_id in session.accounts]
    unknown = [account_id for account_id in requested if account_id not in session.accounts]
    return known, unknown


def _chosen_accounts(
    syncer: Syncer, profile: ProfileConfig, session: Session, chosen: list[Id]
) -> list[Id]:
    """The accounts the profile selects for ``syncer``, whether or not they support it."""
    if profile.accounts == "primary":
        primary = (
            next(
                (
                    found
                    for urn in syncer.capabilities
                    if (found := session.primary_account_for(urn))
                ),
                None,
            )
            or session.primary_account_for(CORE_URN)
            or session.implied_account()
        )
        return [primary] if primary else []
    return chosen


def _accounts_for(
    syncer: Syncer, profile: ProfileConfig, session: Session, chosen: list[Id]
) -> list[Id]:
    return [
        account_id
        for account_id in _chosen_accounts(syncer, profile, session, chosen)
        if any(
            urn in session.accounts[account_id].account_capabilities for urn in syncer.capabilities
        )
    ]
