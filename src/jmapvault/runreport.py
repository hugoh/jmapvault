import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from jmapvault.meta import META_DIR
from jmapvault.store import atomic_write_json

RUNS_DIR = "runs"
KEPT_RUNS = 1000
_REPORT_NAME = re.compile(r"\d{4}-\d\d-\d\dT\d\d-\d\d-\d\dZ\.json")


class TypeStats(BaseModel):
    new: int = 0
    updated: int = 0
    deleted: int = 0
    excluded: int = 0
    errors: int = 0
    pending: int = 0
    bytes: int = 0
    duration: float = 0.0


class ErrorEntry(BaseModel):
    account: str | None = None
    data_type: str | None = None
    item_id: str | None = None
    message: str


class RunReport(BaseModel):
    started_at: datetime
    finished_at: datetime
    dry_run: bool
    exit_code: int
    stats: dict[str, TypeStats] = {}
    errors: list[ErrorEntry] = []
    plan: list[str] = []
    unfinished: list[str] = []

    def stats_payload(self) -> dict[str, Any]:
        return {name: stats.model_dump() for name, stats in self.stats.items()}

    def errors_payload(self) -> list[dict[str, Any]]:
        return [error.model_dump() for error in self.errors]


def run_report_path(destination: Path, started_at: datetime) -> Path:
    stamp = started_at.astimezone(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")
    return destination / META_DIR / RUNS_DIR / f"{stamp}.json"


def write_run_report(destination: Path, report: RunReport) -> Path:
    path = run_report_path(destination, report.started_at)
    atomic_write_json(path, report.model_dump(mode="json"))
    return path


def prune_run_reports(destination: Path, keep: int) -> None:
    """Delete all but the newest ``keep`` reports; their names sort by date."""
    directory = destination / META_DIR / RUNS_DIR
    reports = sorted(path for path in directory.iterdir() if _REPORT_NAME.fullmatch(path.name))
    for old in reports[: max(len(reports) - keep, 0)]:
        old.unlink(missing_ok=True)
