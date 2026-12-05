import io
from pathlib import Path

from rich.console import Console

from jmapvault.state import StateDB
from jmapvault.status_view import render_status


def render(db: StateDB) -> str:
    buffer = io.StringIO()
    render_status(db, Console(file=buffer, width=160, force_terminal=False))
    return buffer.getvalue()


def test_empty_state(tmp_path: Path):
    with StateDB(tmp_path / "state.db") as db:
        assert "No runs" in render(db)


def test_populated_state(tmp_path: Path):
    with StateDB(tmp_path / "state.db") as db:
        db.upsert_item("acct1", "Email", "e1", path="p", sha256="h", meta={})
        db.upsert_item("acct1", "Email", "e2", path="q", sha256="i", meta={})
        db.tombstone_items("acct1", "Email", ["e2"])
        db.set_sync_state("acct1", "Email", "state-xyz")
        run = db.begin_run(dry_run=False)
        db.finish_run(
            run,
            exit_code=1,
            stats={"mail": {"new": 1}},
            errors=[{"account": "acct1", "data_type": "mail", "item_id": "e9", "message": "oops"}],
        )
        output = render(db)
    for needle in ("acct1", "Email", "state-xyz", "oops", "e9"):
        assert needle in output


def test_pending_items_are_shown(tmp_path: Path):
    with StateDB(tmp_path / "state.db") as db:
        db.set_sync_state("acct1", "Email", "s1")
        db.add_pending("acct1", "Email", "e7", "download failed: 404")
        run = db.begin_run(dry_run=False)
        db.finish_run(run, exit_code=1, stats={}, errors=[])
        output = render(db)
    assert "Pending" in output
    assert "e7" in output
    assert "download failed: 404" in output
