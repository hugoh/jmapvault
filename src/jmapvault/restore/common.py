"""What every ``restore`` type shares: options, target account, results and ``/set`` calls."""

import tomllib
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, StrEnum, auto
from pathlib import Path
from typing import Any

import anyio
from jmap.aio import AsyncJMAPClient
from jmap.core.errors import JMAPError, MethodError
from jmap.core.ids import Id
from jmap.core.session import CORE_URN
from jmap.models.mail.irregular import EmailImportResponse

from jmapvault.config import ProfileConfig
from jmapvault.engine import Reporter, describe_error
from jmapvault.errors import JmapvaultError, reraise_if_authentication_failure
from jmapvault.exit_codes import ExitCode
from jmapvault.meta import meta_path
from jmapvault.state import Item, StateDB, state_db_path

MAX_BATCH = 50
MAX_PAGE_SIZE = 500
MAX_LISTING_ATTEMPTS = 3
# Refusals that would meet every later write too.
HOPELESS_METHOD_ERRORS = frozenset({"accountReadOnly", "accountNotFound", "forbidden"})
HOPELESS_SET_ERRORS = frozenset({"overQuota"})


class RestoreError(JmapvaultError):
    """The restore cannot start, or cannot go on."""


class Conflict(StrEnum):
    skip = "skip"
    replace = "replace"
    duplicate = "duplicate"


@dataclass(frozen=True)
class RestoreOptions:
    apply: bool = False
    account: str | None = None
    to_account: str | None = None
    conflict: Conflict = Conflict.skip
    containers: tuple[str, ...] = ()
    ids: tuple[str, ...] = ()
    deleted: bool = False
    deleted_since: datetime | None = None
    since: datetime | None = None
    before: datetime | None = None
    into: str | None = None

    @property
    def only_deleted(self) -> bool:
        return self.deleted or self.deleted_since is not None

    @property
    def wants_copies(self) -> bool:
        """Whether an item is written even though the account has it already."""
        return self.into is not None or self.conflict is Conflict.duplicate

    @property
    def is_filtered(self) -> bool:
        return bool(self.containers or self.ids or self.only_deleted or self.since or self.before)

    @property
    def into_path(self) -> tuple[str, ...]:
        if self.into is None:
            return ()
        path = tuple(self.into.split("/"))
        if not all(part.strip() for part in path):
            raise RestoreError(f"--into {self.into!r} has an empty path segment")
        return path


@dataclass(frozen=True)
class RestoreProblem:
    item_id: str
    message: str


@dataclass
class RestoreResult:
    """Counts are what was done, or what would be done when ``applied`` is false."""

    data_type: str
    source_account: str | None
    target_account: str
    target_name: str
    applied: bool
    created: int = 0
    replaced: int = 0
    skipped: int = 0
    containers_created: list[str] = field(default_factory=list)
    placements: Counter[str] = field(default_factory=Counter)
    problems: list[RestoreProblem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    fatal: str | None = None

    @property
    def exit_code(self) -> int:
        if self.fatal is not None:
            return ExitCode.FATAL
        return ExitCode.PARTIAL if self.problems else ExitCode.OK

    def fail(self, item_id: str, error: BaseException | str) -> None:
        message = error if isinstance(error, str) else describe_error(error)
        self.problems.append(RestoreProblem(item_id, message))


@dataclass
class Target:
    """The account written to, and the means to write to it."""

    client: AsyncJMAPClient
    profile: ProfileConfig
    account_id: Id
    reporter: Reporter
    limiter: anyio.CapacityLimiter
    options: RestoreOptions
    result: RestoreResult

    @property
    def page_size(self) -> int:
        return min(self.client.session.limits.max_objects_in_get, MAX_PAGE_SIZE)

    @property
    def batch_size(self) -> int:
        return max(1, min(self.client.session.limits.max_objects_in_set, MAX_BATCH))

    async def call(self, method: str, arguments: dict[str, Any]) -> Any:
        return await self.client.call(method, arguments, account_id=self.account_id)

    async def get_all(self, object_type: str) -> list[dict[str, Any]]:
        """Every object of a type with no ``/query``: containers, scripts, identities."""
        response = await self.call(f"{object_type}/get", {"ids": None})
        return [item.to_wire() for item in response.items]

    async def list_objects(self, object_type: str, properties: list[str]) -> list[dict[str, Any]]:
        ids = await self._list_ids(object_type)
        rows: list[dict[str, Any]] = []
        for start in range(0, len(ids), self.page_size):
            page = ids[start : start + self.page_size]
            response = await self.call(
                f"{object_type}/get", {"ids": page, "properties": ["id", *properties]}
            )
            rows.extend(item.to_wire() for item in response.items)
        return rows

    async def _list_ids(self, object_type: str) -> list[str]:
        """Every id. A listing that never holds still gives all the ids seen."""
        seen: dict[str, None] = {}
        for _ in range(MAX_LISTING_ATTEMPTS):
            ids: list[str] = []
            states: set[str | None] = set()
            while True:
                page = await self.call(
                    f"{object_type}/query", {"position": len(ids), "limit": self.page_size}
                )
                if not page.ids:
                    break
                states.add(page.query_state)
                ids.extend(page.ids)
            seen.update(dict.fromkeys(ids))
            if len(states) <= 1:
                return list(dict.fromkeys(ids))
        return list(seen)

    async def create(
        self,
        method: str,
        objects: Mapping[str, dict[str, Any]],
        done: Callable[[str], None],
        *,
        key: str = "create",
        **extra: Any,
    ) -> None:
        """Create objects named by backup id, calling ``done`` with the id of each one made.

        It is called before a refusal ends the restore, so the report has all that was done.
        The others are recorded as problems, except those already there, which are counted
        as skipped.
        """
        names = list(objects)
        for start in range(0, len(names), self.batch_size):
            batch = {f"r{n}": name for n, name in enumerate(names[start : start + self.batch_size])}
            arguments = {key: {alias: objects[name] for alias, name in batch.items()}, **extra}
            response = await self._write(method, arguments, batch.values())
            if response is None:
                continue
            refused: dict[str, dict[str, Any] | None] = {}
            for alias, name in batch.items():
                if alias in response.created:
                    done(name)
                else:
                    refused[name] = response.not_created.get(alias)
            self._refused(refused)

    async def update(
        self,
        method: str,
        patches: Mapping[str, tuple[str, dict[str, Any]]],
        done: Callable[[str], None],
        **extra: Any,
    ) -> None:
        """Apply ``backup id -> (target id, patch)``; ``done`` is as for ``create``."""
        names = list(patches)
        for start in range(0, len(names), self.batch_size):
            batch = names[start : start + self.batch_size]
            arguments = {"update": dict(patches[name] for name in batch), **extra}
            response = await self._write(method, arguments, batch)
            if response is None:
                continue
            refused: dict[str, dict[str, Any] | None] = {}
            for name in batch:
                target_id = patches[name][0]
                if target_id in response.updated:
                    done(name)
                else:
                    refused[name] = response.not_updated.get(target_id)
            self._refused(refused)

    async def _write(self, method: str, arguments: dict[str, Any], names: Iterable[str]) -> Any:
        try:
            response = await self.call(method, arguments)
        except JMAPError as error:
            reraise_if_authentication_failure(error)
            if isinstance(error, MethodError) and error.type in HOPELESS_METHOD_ERRORS:
                raise RestoreError(
                    f"the server refused {method}: {describe_error(error)}"
                ) from error
            for name in names:
                self.result.fail(name, f"{describe_error(error)}; run the restore again")
            return None
        # jmaplib has no response model registered for Email/import.
        return EmailImportResponse.model_validate(response) if type(response) is dict else response

    def _refused(self, errors: Mapping[str, dict[str, Any] | None]) -> None:
        hopeless: str | None = None
        for name, error in errors.items():
            kind = (error or {}).get("type")
            if kind != "alreadyExists":
                self.result.fail(name, describe_refusal(error))
            elif self.options.wants_copies:
                self.result.fail(
                    name, "not restored: the server has it already and refuses a second copy"
                )
            else:
                self.result.skipped += 1
            if kind in HOPELESS_SET_ERRORS:
                hopeless = hopeless or describe_refusal(error)
        if hopeless is not None:
            raise RestoreError(f"the target account cannot take more: {hopeless}")


def describe_refusal(error: Mapping[str, Any] | None) -> str:
    if not error:
        return "the server did not say what became of this item"
    parts = [str(error.get("type"))]
    if error.get("description"):
        parts.append(str(error["description"]))
    if error.get("properties"):
        parts.append(f"({', '.join(map(str, error['properties']))})")
    return " ".join(parts)


def read_backup(destination: Path) -> list[Item]:
    db_path = state_db_path(destination)
    if not db_path.exists():
        raise RestoreError(f"no state.db at {db_path}; nothing to restore")
    with StateDB(db_path, read_only=True) as db:
        return db.all_items()


def select_items(items: Iterable[Item], options: RestoreOptions) -> list[Item]:
    """The live or deleted items the options ask for, before any container or date filter."""
    chosen = list(items)
    if options.ids:
        unknown = sorted(set(options.ids) - {item.item_id for item in chosen})
        if unknown:
            raise RestoreError(f"not in the backup: {', '.join(unknown)}")
        chosen = [item for item in chosen if item.item_id in options.ids]
    if not options.only_deleted:
        return [item for item in chosen if item.deleted_at is None]
    return [
        item
        for item in chosen
        if item.deleted_at is not None
        and (
            options.deleted_since is None
            or datetime.fromisoformat(item.deleted_at) >= options.deleted_since
        )
    ]


def choose_target_account(
    client: AsyncJMAPClient,
    profile: ProfileConfig,
    destination: Path,
    capability: str,
    source_accounts: set[str],
    source: str | None,
    requested: str | None,
) -> Id:
    session = client.session
    primary = (
        session.primary_account_for(capability)
        or session.primary_account_for(CORE_URN)
        or session.implied_account()
    )
    identity = _compare_identity(destination, profile)
    if requested is not None:
        if requested not in session.accounts:
            raise RestoreError(
                f"account {requested!r} not on the server; known: {', '.join(session.accounts)}"
            )
        chosen = Id(requested)
    elif (
        source is not None
        and source in session.accounts
        and (identity is _Identity.same or (identity is _Identity.unsure and source == primary))
    ):
        chosen = Id(source)
    elif source is not None and identity is not _Identity.different:
        # It may be a shared account, whose data must not land in the personal one.
        reason = (
            "may not be the same one on this server"
            if source in session.accounts
            else "is not on the server"
        )
        raise RestoreError(
            f"the backed-up account {source} {reason}; say where to restore with --to-account"
        )
    elif len(source_accounts) > 1:
        raise RestoreError(
            f"the backup holds several accounts ({', '.join(sorted(source_accounts))}); "
            "say where to restore with --to-account"
        )
    else:
        if primary is None:
            raise RestoreError("the server names no primary account; pass --to-account")
        chosen = primary
    account = session.accounts[chosen]
    if account.is_read_only:
        raise RestoreError(f"account {chosen} ({account.name}) is read-only")
    if capability not in account.account_capabilities:
        raise RestoreError(f"account {chosen} ({account.name}) does not offer {capability}")
    return chosen


class _Identity(Enum):
    same = auto()
    unsure = auto()  # the same user, with a server recorded or configured, but not both
    different = auto()


def _compare_identity(destination: Path, profile: ProfileConfig) -> _Identity:
    try:
        recorded = tomllib.loads(meta_path(destination).read_text())
    except OSError, ValueError:
        return _Identity.different
    if recorded.get("user") != profile.user:
        return _Identity.different
    server = recorded.get("server")
    if server == profile.server:
        return _Identity.same
    return _Identity.different if server and profile.server else _Identity.unsure
