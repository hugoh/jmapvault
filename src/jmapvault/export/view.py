from rich.console import Console

from jmapvault.export.common import ExportResult
from jmapvault.runreport_view import MAX_LISTED_ERRORS, human_bytes


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def render_export_result(
    result: ExportResult, console: Console, *, item_noun: str, container_noun: str
) -> None:
    line = f"Exported {_count(result.items, item_noun)}"
    if result.copies != result.items:
        line += f" ({result.copies} copies)"
    line += f" in {_count(result.containers, container_noun)}, {human_bytes(result.bytes)}"
    console.print(line, markup=False, highlight=False)
    if not result.problems:
        return
    console.print(f"{_count(len(result.problems), 'problem')}:", markup=False, highlight=False)
    for problem in result.problems[:MAX_LISTED_ERRORS]:
        console.print(f"  {problem.item_id}: {problem.message}", markup=False, highlight=False)
    hidden = len(result.problems) - MAX_LISTED_ERRORS
    if hidden > 0:
        console.print(f"  ... and {hidden} more", markup=False, highlight=False)
