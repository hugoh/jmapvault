import io
from datetime import UTC, datetime
from pathlib import Path

from rich.console import Console

from jmapvault.runreport import ErrorEntry, RunReport, TypeStats
from jmapvault.runreport_view import human_bytes, render_run_report


def report(errors=(), **stats) -> RunReport:
    return RunReport(
        started_at=datetime(2026, 12, 5, tzinfo=UTC),
        finished_at=datetime(2026, 12, 5, tzinfo=UTC),
        dry_run=False,
        exit_code=1 if errors else 0,
        stats={"A1/mail": TypeStats(new=3, updated=1, deleted=2, errors=len(errors), **stats)},
        errors=list(errors),
    )


def render(run: RunReport, path: Path | None = None) -> str:
    out = io.StringIO()
    render_run_report(run, Console(file=out, width=160, color_system=None), path)
    return out.getvalue()


def test_human_bytes():
    assert human_bytes(0) == "0 B"
    assert human_bytes(1023) == "1023 B"
    assert human_bytes(1536) == "1.5 KiB"
    assert human_bytes(5 * 1024**3) == "5.0 GiB"


def test_summary_table_shows_all_columns_and_report_path():
    path = Path("/b/.jmapvault/runs/x.json")
    text = render(report(bytes=2048, duration=3.25), path)

    for expected in ("A1/mail", "2.0 KiB", "3.2", "New", "Updated", "Deleted", "Errors", "Bytes"):
        assert expected in text
    assert "Duration" in text
    assert str(path) in text


def test_errors_are_capped_at_fifty_with_pointer():
    errors = [
        ErrorEntry(account="A1", data_type="mail", item_id=f"e{i}", message="x") for i in range(53)
    ]

    text = render(report(errors), Path("/b/.jmapvault/runs/2026.json"))

    assert "e49" in text
    assert "e50" not in text
    assert "and 3 more; see .jmapvault/runs/2026.json" in text.replace("\n", "")


def test_dry_run_prints_the_plan_lines():
    run = report().model_copy(update={"dry_run": True, "plan": ["A1 mail: 2 new, 0 deleted"]})

    assert "A1 mail: 2 new, 0 deleted" in render(run)
