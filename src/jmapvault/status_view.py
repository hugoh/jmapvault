from rich.console import Console
from rich.table import Table

from jmapvault.state import StateDB
from jmapvault.tables import add_plain_row

RECENT_RUNS = 5
RECENT_ERRORS = 20
LISTED_PENDING = 20


def render_status(state_db: StateDB, console: Console) -> None:
    _render_runs(state_db, console)
    _render_counts(state_db, console)
    _render_pending(state_db, console)
    _render_errors(state_db, console)


def _render_runs(state_db: StateDB, console: Console) -> None:
    runs = state_db.recent_runs(RECENT_RUNS)
    if not runs:
        console.print("No runs recorded yet.")
        return
    table = Table(title="Recent runs")
    for column in ("Started", "Finished", "Dry run", "Exit", "Errors"):
        table.add_column(column)
    for run in runs:
        add_plain_row(
            table,
            run.started_at,
            run.finished_at or "running/crashed",
            "yes" if run.dry_run else "no",
            "-" if run.exit_code is None else str(run.exit_code),
            str(len(run.errors)),
        )
    console.print(table)


def _render_counts(state_db: StateDB, console: Console) -> None:
    live = state_db.live_counts()
    tombstones = state_db.tombstone_counts()
    pending = state_db.pending_counts()
    states = {(row.account_id, row.data_type): row for row in state_db.list_sync_states()}
    keys = sorted(live.keys() | tombstones.keys() | pending.keys() | states.keys())
    if not keys:
        return
    table = Table(title="Items per account and type")
    for column in (
        "Account",
        "Type",
        "Live",
        "Tombstones",
        "Pending",
        "Sync state",
        "Updated",
    ):
        table.add_column(column)
    for key in keys:
        row = states.get(key)
        add_plain_row(
            table,
            *key,
            str(live.get(key, 0)),
            str(tombstones.get(key, 0)),
            str(pending.get(key, 0)),
            row.state if row else "-",
            row.updated_at if row else "-",
        )
    console.print(table)


def _render_pending(state_db: StateDB, console: Console) -> None:
    pending = state_db.pending_items()
    if not pending:
        return
    table = Table(title="Pending items (retried on the next run)")
    for column in ("Account", "Type", "Item", "Attempts", "Last attempt", "Last error"):
        table.add_column(column)
    for item in pending[:LISTED_PENDING]:
        add_plain_row(
            table,
            item.account_id,
            item.data_type,
            item.item_id,
            str(item.attempts),
            item.updated_at,
            item.last_error or "-",
        )
    console.print(table)
    hidden = len(pending) - LISTED_PENDING
    if hidden > 0:
        console.print(f"... and {hidden} more pending", markup=False, highlight=False)


def _render_errors(state_db: StateDB, console: Console) -> None:
    errors = [
        (run.started_at, error) for run in state_db.recent_runs(RECENT_RUNS) for error in run.errors
    ][:RECENT_ERRORS]
    if not errors:
        return
    table = Table(title="Recent errors")
    for column in ("Run", "Account", "Type", "Item", "Message"):
        table.add_column(column)
    for started_at, error in errors:
        add_plain_row(
            table,
            started_at,
            str(error.get("account") or "-"),
            str(error.get("data_type") or "-"),
            str(error.get("item_id") or "-"),
            str(error.get("message", "")),
        )
    console.print(table)
