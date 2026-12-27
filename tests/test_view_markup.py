"""Names and messages from the server are shown as they are, never read as rich markup."""

import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
from rich.console import Console

from jmapvault.container_report import (
    AccountContainers,
    ContainerReport,
    ContainerRow,
    TypeContainers,
)
from jmapvault.container_view import render_container_report
from jmapvault.discovery import AccountReport, DiscoveryReport, LimitsReport
from jmapvault.discovery_view import render_report
from jmapvault.runreport import ErrorEntry, RunReport
from jmapvault.runreport_view import render_run_report
from jmapvault.state import StateDB
from jmapvault.status_view import render_status
from jmapvault.tables import styled
from jmapvault.verify import Problem, VerifyReport
from jmapvault.verify_view import render_verify_report

TEXTS = ["[work] stuff", "a [/b]", ":smile: hi"]


def containers(text, console):
    row = ContainerRow(
        id="m1", path=text, role=None, total=1, backed_up=False, excluded_by=f"pattern {text!r}"
    )
    account = AccountContainers(account_id="A1", containers=[row], unused_rules=[])
    section = TypeContainers(data_type="mail", patterns=[], roles=[], accounts=[account])
    render_container_report(ContainerReport(types=[section]), console)


def discovery(text, console):
    account = AccountReport(
        id="A1", name=text, is_personal=True, is_read_only=False, capabilities=[]
    )
    limits = LimitsReport(
        max_objects_in_get=1,
        max_concurrent_requests=1,
        max_calls_in_request=1,
        max_size_upload=1,
        max_size_download=None,
    )
    report = DiscoveryReport(username="a", capabilities=[], accounts=[account], limits=limits)
    render_report(report, console)


def run_report(text, console):
    now = datetime.now(UTC)
    report = RunReport(
        started_at=now,
        finished_at=now,
        dry_run=False,
        exit_code=1,
        errors=[ErrorEntry(message=text)],
    )
    render_run_report(report, console)


def status(text, console):
    with StateDB(Path(":memory:")) as db:
        db.add_pending("A1", "Email", "e1", text)
        run_id = db.begin_run(dry_run=False)
        db.finish_run(run_id, exit_code=1, stats={}, errors=[{"message": text}])
        render_status(db, console)


def verify(text, console):
    problem = Problem(kind="corrupt", severity="error", account_id="A1", message=text)
    render_verify_report(VerifyReport(deep=True, problems=[problem]), console)


def verify_integrity(text, console):
    render_verify_report(VerifyReport(deep=True, integrity_errors=[text]), console)


@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize(
    "render", [containers, discovery, run_report, status, verify, verify_integrity]
)
def test_text_is_shown_literally(render, text):

    output = io.StringIO()

    render(text, Console(file=output, width=200))

    assert text in output.getvalue()


@pytest.mark.parametrize("value", [*TEXTS, "back\\", "[/]"])
def test_styled_applies_only_the_tags_of_the_template(value):
    text = styled(t"[red]error {value}[/] {3:02d} {value!r}")

    assert text.plain == f"error {value} 03 {value!r}"
    assert [(s.start, s.end, s.style) for s in text.spans] == [(0, 6 + len(value), "red")]
