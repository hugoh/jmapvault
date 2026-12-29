from pathlib import Path

from rich.console import Console
from rich.table import Table

from jmapvault.meta import META_DIR
from jmapvault.runreport import RUNS_DIR, RunReport
from jmapvault.tables import add_plain_row

MAX_LISTED_ERRORS = 50
BYTE_UNITS = ("KiB", "MiB", "GiB", "TiB")
BYTES_PER_UNIT = 1024


def human_bytes(count: int) -> str:
    if count < BYTES_PER_UNIT:
        return f"{count} B"
    value = float(count)
    for unit in BYTE_UNITS:
        value /= BYTES_PER_UNIT
        if value < BYTES_PER_UNIT or unit == BYTE_UNITS[-1]:
            return f"{value:.1f} {unit}"
    raise AssertionError("unreachable")


def render_run_report(report: RunReport, console: Console, report_path: Path | None = None) -> None:
    for line in report.plan:
        console.print(line, markup=False, highlight=False)
    if report.stats and not report.dry_run:
        console.print(_summary_table(report))
    if report.errors:
        console.print(_errors_table(report))
        hidden = len(report.errors) - MAX_LISTED_ERRORS
        if hidden > 0:
            location = f"{META_DIR}/{RUNS_DIR}/{report_path.name}" if report_path else RUNS_DIR
            console.print(f"... and {hidden} more; see {location}", markup=False, highlight=False)
    if report.unfinished:
        console.print(
            f"Time is up; not finished: {', '.join(report.unfinished)}. "
            "What was fetched is kept: run again to continue.",
            markup=False,
            highlight=False,
        )
    if report_path is not None:
        console.print(f"Run report: {report_path}", markup=False, highlight=False, soft_wrap=True)


def _summary_table(report: RunReport) -> Table:
    table = Table(title="Backup summary")
    table.add_column("Account/type")
    columns = ("New", "Updated", "Deleted", "Excluded", "Errors", "Pending", "Bytes", "Duration")
    for column in columns:
        table.add_column(column, justify="right")
    for name, stats in report.stats.items():
        add_plain_row(
            table,
            name,
            str(stats.new),
            str(stats.updated),
            str(stats.deleted),
            str(stats.excluded),
            str(stats.errors),
            str(stats.pending),
            human_bytes(stats.bytes),
            f"{stats.duration:.1f}s",
        )
    return table


def _errors_table(report: RunReport) -> Table:
    table = Table(title="Errors")
    for column in ("Account", "Type", "Item", "Message"):
        table.add_column(column)
    for error in report.errors[:MAX_LISTED_ERRORS]:
        add_plain_row(
            table, error.account or "-", error.data_type or "-", error.item_id or "-", error.message
        )
    return table
