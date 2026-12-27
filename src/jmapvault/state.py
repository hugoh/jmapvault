import json
import os
import sqlite3
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from jmapvault.errors import ConfigError
from jmapvault.meta import META_DIR
from jmapvault.store import ensure_private_dir

STATE_DB_NAME = "state.db"
IN_MEMORY = ":memory:"

Clock = Callable[[], datetime]
Migration = Callable[[sqlite3.Connection], None]


def state_db_path(destination: Path) -> Path:
    return destination / META_DIR / STATE_DB_NAME


def utc_now() -> datetime:
    return datetime.now(UTC)


def format_timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _migrate_v1(connection: sqlite3.Connection) -> None:
    for statement in _SCHEMA_V1:
        connection.execute(statement)


_SCHEMA_V1 = (
    """
CREATE TABLE sync_state (
          account_id TEXT NOT NULL,
          data_type TEXT NOT NULL,
          state TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY (account_id, data_type)
        )
    """,
    """
CREATE TABLE items (
          account_id TEXT NOT NULL,
          data_type TEXT NOT NULL,
          item_id TEXT NOT NULL,
          path TEXT NOT NULL,
          sha256 TEXT,
          meta TEXT NOT NULL DEFAULT '{}',
          first_seen TEXT NOT NULL,
          last_seen TEXT NOT NULL,
          deleted_at TEXT,
          PRIMARY KEY (account_id, data_type, item_id)
        )
    """,
    """
CREATE INDEX items_sha256 ON items (sha256)
    """,
    """
CREATE INDEX items_deleted_at ON items (deleted_at) WHERE deleted_at IS NOT NULL
    """,
    """
CREATE TABLE runs (
          id INTEGER PRIMARY KEY,
          started_at TEXT NOT NULL,
          finished_at TEXT,
          dry_run INTEGER NOT NULL,
          exit_code INTEGER,
          stats TEXT,
          errors TEXT
        )
    """,
)


def _migrate_v2(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
CREATE TABLE pending (
          account_id TEXT NOT NULL,
          data_type TEXT NOT NULL,
          item_id TEXT NOT NULL,
          attempts INTEGER NOT NULL,
          last_error TEXT,
          updated_at TEXT NOT NULL,
          PRIMARY KEY (account_id, data_type, item_id)
        )
        """
    )


def _migrate_v3(connection: sqlite3.Connection) -> None:
    connection.execute("CREATE INDEX items_path ON items (path)")


PENDING_SCHEMA_VERSION = 2
MIGRATIONS: list[Migration] = [_migrate_v1, _migrate_v2, _migrate_v3]


@dataclass(frozen=True)
class SyncStateRow:
    account_id: str
    data_type: str
    state: str
    updated_at: str


@dataclass(frozen=True)
class Item:
    account_id: str
    data_type: str
    item_id: str
    path: str
    sha256: str | None
    meta: dict[str, Any]
    first_seen: str
    last_seen: str
    deleted_at: str | None


@dataclass(frozen=True)
class PendingItem:
    account_id: str
    data_type: str
    item_id: str
    attempts: int
    last_error: str | None
    updated_at: str


@dataclass(frozen=True)
class RunRow:
    id: int
    started_at: str
    finished_at: str | None
    dry_run: bool
    exit_code: int | None
    stats: dict[str, Any]
    errors: list[dict[str, Any]]


def _item_from_row(row: sqlite3.Row) -> Item:
    return Item(**{**dict(row), "meta": json.loads(row["meta"])})


def _run_from_row(row: sqlite3.Row) -> RunRow:
    return RunRow(
        id=row["id"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        dry_run=bool(row["dry_run"]),
        exit_code=row["exit_code"],
        stats=json.loads(row["stats"] or "{}"),
        errors=json.loads(row["errors"] or "[]"),
    )


class StateDB:
    def __init__(self, path: Path, *, clock: Clock = utc_now, read_only: bool = False) -> None:
        self._clock = clock
        if read_only:
            # immutable=1 leaves the destination byte-for-byte unchanged, but it
            # ignores the WAL, so it is only safe once the WAL has been checkpointed.
            wal = path.with_name(f"{path.name}-wal")
            has_pending_wal = wal.exists() and wal.stat().st_size > 0
            options = "mode=ro" if has_pending_wal else "mode=ro&immutable=1"
            self._connection = sqlite3.connect(
                f"{path.resolve().as_uri()}?{options}", uri=True, isolation_level=None
            )
            self._connection.row_factory = sqlite3.Row
            try:
                self._refuse_newer_schema()
            except sqlite3.DatabaseError:
                pass  # damaged: left to integrity_check or the first query to report
            except BaseException:
                self._connection.close()
                raise
            return
        if str(path) != IN_MEMORY:
            ensure_private_dir(path.parent)
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
            path.chmod(0o600)
        self._connection = sqlite3.connect(path, isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        try:
            self._connection.execute("PRAGMA journal_mode = WAL")
            self._connection.execute("PRAGMA synchronous = FULL")
            self._migrate()
        except BaseException:
            self._connection.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    @property
    def schema_version(self) -> int:
        return self._connection.execute("PRAGMA user_version").fetchone()[0]

    def _refuse_newer_schema(self) -> None:
        current = self.schema_version
        if current > len(MIGRATIONS):
            raise ConfigError(
                f"state database schema v{current} is newer than this jmapvault "
                f"(supports v{len(MIGRATIONS)}); upgrade jmapvault"
            )

    def _migrate(self) -> None:
        self._refuse_newer_schema()
        current = self.schema_version
        for version, migration in enumerate(MIGRATIONS[current:], start=current + 1):
            with self.transaction():
                migration(self._connection)
                self._connection.execute(f"PRAGMA user_version = {version}")

    def _now(self) -> str:
        return format_timestamp(self._clock())

    @contextmanager
    def transaction(self) -> Generator[None]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        self._connection.execute("COMMIT")

    def get_sync_state(self, account_id: str, data_type: str) -> str | None:
        row = self._connection.execute(
            "SELECT state FROM sync_state WHERE account_id = ? AND data_type = ?",
            (account_id, data_type),
        ).fetchone()
        return row["state"] if row else None

    def set_sync_state(self, account_id: str, data_type: str, state: str) -> None:
        self._connection.execute(
            "INSERT INTO sync_state (account_id, data_type, state, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (account_id, data_type) "
            "DO UPDATE SET state = excluded.state, updated_at = excluded.updated_at",
            (account_id, data_type, state, self._now()),
        )

    def delete_sync_state(self, account_id: str, data_type: str) -> None:
        self._connection.execute(
            "DELETE FROM sync_state WHERE account_id = ? AND data_type = ?",
            (account_id, data_type),
        )

    def list_sync_states(self) -> list[SyncStateRow]:
        """JMAP sync states; bookkeeping rows (data type starting with ``_``) are left out."""
        rows = self._connection.execute(
            "SELECT * FROM sync_state WHERE data_type NOT LIKE '\\_%' ESCAPE '\\' "
            "ORDER BY account_id, data_type"
        ).fetchall()
        return [SyncStateRow(**dict(row)) for row in rows]

    def upsert_item(
        self,
        account_id: str,
        data_type: str,
        item_id: str,
        *,
        path: str,
        sha256: str | None,
        meta: dict[str, Any],
    ) -> None:
        now = self._now()
        self._connection.execute(
            "INSERT INTO items (account_id, data_type, item_id, path, sha256, meta, "
            "first_seen, last_seen, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL) "
            "ON CONFLICT (account_id, data_type, item_id) DO UPDATE SET "
            "path = excluded.path, sha256 = excluded.sha256, meta = excluded.meta, "
            "last_seen = excluded.last_seen, deleted_at = NULL",
            (
                account_id,
                data_type,
                item_id,
                path,
                sha256,
                json.dumps(meta, sort_keys=True),
                now,
                now,
            ),
        )

    def get_item(self, account_id: str, data_type: str, item_id: str) -> Item | None:
        row = self._connection.execute(
            "SELECT * FROM items WHERE account_id = ? AND data_type = ? AND item_id = ?",
            (account_id, data_type, item_id),
        ).fetchone()
        return _item_from_row(row) if row else None

    def is_path_shared(self, account_id: str, data_type: str, item_id: str, path: str) -> bool:
        """Whether another item, live or tombstoned, still points at ``path``."""
        row = self._connection.execute(
            "SELECT 1 FROM items WHERE path = ? "
            "AND NOT (account_id = ? AND data_type = ? AND item_id = ?) LIMIT 1",
            (path, account_id, data_type, item_id),
        ).fetchone()
        return row is not None

    def live_item_ids(self, account_id: str, data_type: str) -> set[str]:
        rows = self._connection.execute(
            "SELECT item_id FROM items "
            "WHERE account_id = ? AND data_type = ? AND deleted_at IS NULL",
            (account_id, data_type),
        )
        return {row["item_id"] for row in rows}

    def accounts_with_items(self, data_type: str) -> set[str]:
        rows = self._connection.execute(
            "SELECT DISTINCT account_id FROM items WHERE data_type = ? AND deleted_at IS NULL",
            (data_type,),
        )
        return {row["account_id"] for row in rows}

    def live_items(self, account_id: str, data_type: str) -> list[Item]:
        rows = self._connection.execute(
            "SELECT * FROM items "
            "WHERE account_id = ? AND data_type = ? AND deleted_at IS NULL ORDER BY item_id",
            (account_id, data_type),
        ).fetchall()
        return [_item_from_row(row) for row in rows]

    def live_items_by_received_at(self, account_id: str, data_type: str) -> Iterator[Item]:
        """Live items oldest first (no ``receivedAt`` first), read lazily from the cursor."""
        rows = self._connection.execute(
            "SELECT * FROM items WHERE account_id = ? AND data_type = ? AND deleted_at IS NULL "
            "ORDER BY COALESCE(json_extract(meta, '$.receivedAt'), ''), item_id",
            (account_id, data_type),
        )
        return (_item_from_row(row) for row in rows)

    def tombstone_items(self, account_id: str, data_type: str, item_ids: list[str]) -> int:
        now = self._now()
        tombstoned = 0
        for item_id in item_ids:
            cursor = self._connection.execute(
                "UPDATE items SET deleted_at = ? WHERE account_id = ? AND data_type = ? "
                "AND item_id = ? AND deleted_at IS NULL",
                (now, account_id, data_type, item_id),
            )
            tombstoned += cursor.rowcount
        return tombstoned

    def tombstones_older_than(
        self, days: int, *, account_id: str | None = None, data_type: str | None = None
    ) -> list[Item]:
        cutoff = format_timestamp(self._clock() - timedelta(days=days))
        rows = self._connection.execute(
            "SELECT * FROM items WHERE deleted_at IS NOT NULL AND deleted_at <= :cutoff "
            "AND (:account IS NULL OR account_id = :account) "
            "AND (:type IS NULL OR data_type = :type) ORDER BY deleted_at",
            {"cutoff": cutoff, "account": account_id, "type": data_type},
        ).fetchall()
        return [_item_from_row(row) for row in rows]

    def purge_item(self, account_id: str, data_type: str, item_id: str) -> None:
        self._connection.execute(
            "DELETE FROM items WHERE account_id = ? AND data_type = ? AND item_id = ?",
            (account_id, data_type, item_id),
        )

    def all_items(self) -> list[Item]:
        rows = self._connection.execute(
            "SELECT * FROM items ORDER BY account_id, data_type, item_id"
        ).fetchall()
        return [_item_from_row(row) for row in rows]

    def integrity_check(self) -> list[str]:
        try:
            rows = self._connection.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.DatabaseError as error:
            return [str(error)]
        messages = [row[0] for row in rows]
        return [] if messages == ["ok"] else messages

    def live_counts(self) -> dict[tuple[str, str], int]:
        return self._counts("deleted_at IS NULL")

    def tombstone_counts(self) -> dict[tuple[str, str], int]:
        return self._counts("deleted_at IS NOT NULL")

    def _counts(self, condition: str) -> dict[tuple[str, str], int]:
        rows = self._connection.execute(
            f"SELECT account_id, data_type, COUNT(*) AS n FROM items WHERE {condition} "
            "GROUP BY account_id, data_type ORDER BY account_id, data_type"
        )
        return {(row["account_id"], row["data_type"]): row["n"] for row in rows}

    def add_pending(self, account_id: str, data_type: str, item_id: str, error: str) -> None:
        self._connection.execute(
            "INSERT INTO pending (account_id, data_type, item_id, attempts, last_error, "
            "updated_at) VALUES (?, ?, ?, 1, ?, ?) "
            "ON CONFLICT (account_id, data_type, item_id) DO UPDATE SET "
            "attempts = attempts + 1, last_error = excluded.last_error, "
            "updated_at = excluded.updated_at",
            (account_id, data_type, item_id, error, self._now()),
        )

    def clear_pending(self, account_id: str, data_type: str, item_ids: Iterable[str]) -> None:
        self._connection.executemany(
            "DELETE FROM pending WHERE account_id = ? AND data_type = ? AND item_id = ?",
            [(account_id, data_type, item_id) for item_id in item_ids],
        )

    def pending_ids(self, account_id: str, data_type: str) -> list[str]:
        return [item.item_id for item in self.pending_items(account_id, data_type)]

    def pending_items(
        self, account_id: str | None = None, data_type: str | None = None
    ) -> list[PendingItem]:
        """Pending items, optionally for one account and type; none before schema v2."""
        if self.schema_version < PENDING_SCHEMA_VERSION:
            return []
        rows = self._connection.execute(
            "SELECT * FROM pending WHERE (:account IS NULL OR account_id = :account) "
            "AND (:type IS NULL OR data_type = :type) "
            "ORDER BY account_id, data_type, item_id",
            {"account": account_id, "type": data_type},
        ).fetchall()
        return [PendingItem(**dict(row)) for row in rows]

    def pending_counts(self) -> dict[tuple[str, str], int]:
        counts: dict[tuple[str, str], int] = {}
        for item in self.pending_items():
            key = (item.account_id, item.data_type)
            counts[key] = counts.get(key, 0) + 1
        return counts

    def begin_run(self, *, dry_run: bool) -> int:
        cursor = self._connection.execute(
            "INSERT INTO runs (started_at, dry_run) VALUES (?, ?)",
            (self._now(), int(dry_run)),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def finish_run(
        self,
        run_id: int,
        *,
        exit_code: int,
        stats: dict[str, Any],
        errors: list[dict[str, Any]],
    ) -> None:
        self._connection.execute(
            "UPDATE runs SET finished_at = ?, exit_code = ?, stats = ?, errors = ? WHERE id = ?",
            (self._now(), exit_code, json.dumps(stats), json.dumps(errors), run_id),
        )

    def prune_runs(self, keep: int) -> None:
        self._connection.execute(
            "DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT ?)",
            (keep,),
        )

    def recent_runs(self, limit: int = 5) -> list[RunRow]:
        rows = self._connection.execute(
            "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [_run_from_row(row) for row in rows]
