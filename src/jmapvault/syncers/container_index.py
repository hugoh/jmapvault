"""The container index files: the server's current list, and what is gone from it."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from jmapvault.engine import SyncContext
from jmapvault.state import format_timestamp, utc_now
from jmapvault.store import json_bytes, write_bytes_if_changed

REMOVED_SUFFIX = "-removed"
REMOVED_AT = "removedAt"


def removed_index_name(name: str) -> str:
    return f"{name}{REMOVED_SUFFIX}"


def read_index(path: Path) -> list[dict[str, Any]]:
    """The rows of an index file, or none when it is absent or damaged."""
    try:
        rows = json.loads(path.read_text())
    except FileNotFoundError, ValueError:
        return []
    return [row for row in rows if isinstance(row, dict) and "id" in row]


def write_container_index(ctx: SyncContext, name: str, rows: list[dict[str, Any]]) -> None:
    """Write the current list, keeping the last known row of every container gone from it.

    Items deleted with their container still refer to it, and only these rows name it.
    The removed rows are written first, so a crash in between loses none.
    """
    store = ctx.store
    index = store.absolute(store.container_index_path(ctx.account_id, ctx.data_type, name))
    removed_index = store.absolute(
        store.container_index_path(ctx.account_id, ctx.data_type, removed_index_name(name))
    )
    now = utc_now()
    current = {row["id"] for row in rows}
    removed = {row["id"]: row for row in read_index(removed_index)}
    for row in read_index(index):
        removed.setdefault(row["id"], {**row, REMOVED_AT: format_timestamp(now)})
    kept = [
        removed[container_id]
        for container_id in sorted(removed.keys() - current)
        if not ctx.profile.allow_delete
        or not _older_than(
            removed[container_id], now - timedelta(days=ctx.profile.delete_grace_days)
        )
    ]
    if kept or removed_index.exists():
        write_bytes_if_changed(removed_index, json_bytes(kept))
    write_bytes_if_changed(index, json_bytes(rows))


def _older_than(row: dict[str, Any], limit: datetime) -> bool:
    try:
        return datetime.fromisoformat(str(row.get(REMOVED_AT))) < limit
    except ValueError, TypeError:
        return False
