import json
from datetime import UTC, datetime
from pathlib import Path

from jmapvault.runreport import ErrorEntry, RunReport, TypeStats, write_run_report


def make_report() -> RunReport:
    return RunReport(
        started_at=datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),
        finished_at=datetime(2026, 12, 5, 10, 0, 9, tzinfo=UTC),
        dry_run=False,
        exit_code=1,
        stats={"mail": TypeStats(new=3, updated=1, deleted=0, errors=1, bytes=100, duration=2.5)},
        errors=[ErrorEntry(account="a1", data_type="mail", item_id="e1", message="bad blob")],
    )


def test_writes_timestamped_json(tmp_path: Path):
    path = write_run_report(tmp_path, make_report())
    assert path == tmp_path / ".jmapvault" / "runs" / "2026-12-05T10-00-00Z.json"
    data = json.loads(path.read_text())
    assert data["exit_code"] == 1
    assert data["stats"]["mail"]["new"] == 3
    assert data["errors"][0] == {
        "account": "a1",
        "data_type": "mail",
        "item_id": "e1",
        "message": "bad blob",
    }


def test_db_payloads_match_report():
    report = make_report()
    assert report.stats_payload()["mail"]["bytes"] == 100
    assert report.errors_payload()[0]["message"] == "bad blob"
