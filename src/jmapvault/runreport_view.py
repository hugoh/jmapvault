from rich.console import Console
from rich.table import Table

from jmapvault.runreport import RunReport


class EchoReporter:
    """Prints log lines; progress rendering arrives with the reporting milestone."""

    def __init__(self, console: Console) -> None:
        self._console = console

    def start(self, data_type: str, total: int | None) -> None:
        pass

    def advance(self, data_type: str, n: int = 1, bytes: int = 0) -> None:
        pass

    def finish(self, data_type: str) -> None:
        pass

    def log(self, message: str) -> None:
        self._console.print(message, markup=False, highlight=False)


def render_run_report(report: RunReport, console: Console) -> None:
    if report.stats and not report.dry_run:
        table = Table(title="Backup summary")
        for column in ("Account/type", "New", "Updated", "Deleted", "Errors", "Bytes", "Seconds"):
            table.add_column(column)
        for name, stats in report.stats.items():
            table.add_row(
                name,
                str(stats.new),
                str(stats.updated),
                str(stats.deleted),
                str(stats.errors),
                str(stats.bytes),
                f"{stats.duration:.1f}",
            )
        console.print(table)
    if report.errors:
        table = Table(title="Errors")
        for column in ("Account", "Type", "Item", "Message"):
            table.add_column(column)
        for error in report.errors:
            table.add_row(
                error.account or "-", error.data_type or "-", error.item_id or "-", error.message
            )
        console.print(table)
