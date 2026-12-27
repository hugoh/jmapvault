from collections import defaultdict

from rich.console import Console
from rich.table import Table
from rich.text import Text

from jmapvault.tables import add_plain_row, styled
from jmapvault.verify import Problem, VerifyReport

EXAMPLES_PER_KIND = 5


def render_verify_report(report: VerifyReport, console: Console) -> None:
    if report.lock_held:
        console.print(
            "[yellow]warning:[/] a backup run holds the lock; results may be inconsistent"
        )
    for message in report.integrity_errors:
        console.print(styled(t"[red]state.db integrity error:[/] {message}"))
    if report.checked:
        console.print(_checked_table(report))
    for kind, problems in _grouped(report.problems).items():
        console.print(_problem_table(kind, problems))
    if any(problem.kind == "missing" for problem in report.problems):
        console.print("Run `jmapvault backup --repair` to fetch the missing files again.")
    console.print(_summary_line(report))


def _checked_table(report: VerifyReport) -> Table:
    table = Table(title="Checked items" + (" (deep)" if report.deep else ""))
    for column in ("Account", "Type", "Live items"):
        table.add_column(column)
    for key, count in report.checked.items():
        account_id, data_type = key.split("/", 1)
        add_plain_row(table, account_id, data_type, str(count))
    return table


def _grouped(problems: list[Problem]) -> dict[str, list[Problem]]:
    groups: dict[str, list[Problem]] = defaultdict(list)
    for problem in problems:
        groups[problem.kind].append(problem)
    return dict(sorted(groups.items()))


def _problem_table(kind: str, problems: list[Problem]) -> Table:
    severity = problems[0].severity
    table = Table(title=f"{kind} ({severity}): {len(problems)}")
    for column in ("Account", "Item", "Path", "Detail"):
        table.add_column(column, overflow="fold")
    for problem in problems[:EXAMPLES_PER_KIND]:
        add_plain_row(
            table, problem.account_id, problem.item_id or "-", problem.path or "-", problem.message
        )
    hidden = len(problems) - EXAMPLES_PER_KIND
    if hidden > 0:
        table.caption = f"... and {hidden} more (use --json for all)"
    return table


def _summary_line(report: VerifyReport) -> Text:
    errors = sum(1 for p in report.problems if p.severity == "error") + len(report.integrity_errors)
    warnings = len(report.problems) - sum(1 for p in report.problems if p.severity == "error")
    if errors:
        return styled(t"[red]Verification failed:[/] {errors} error(s), {warnings} warning(s)")
    return styled(t"[green]Verification passed[/] with {warnings} warning(s)")
