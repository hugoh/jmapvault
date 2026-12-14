import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jmapvault.errors import ConfigError
from jmapvault.state import MIGRATIONS, StateDB


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db(tmp_path: Path, clock: FakeClock):
    with StateDB(tmp_path / ".jmapvault" / "state.db", clock=clock) as state:
        yield state


def test_creates_wal_database_with_user_version(tmp_path: Path):
    path = tmp_path / ".jmapvault" / "state.db"
    with StateDB(path):
        pass
    connection = sqlite3.connect(path)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_migrations_run_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "state.db"
    calls: list[int] = []

    def extra(connection: sqlite3.Connection) -> None:
        calls.append(1)
        connection.execute("CREATE TABLE extra (x)")

    with StateDB(path):
        pass
    monkeypatch.setattr("jmapvault.state.MIGRATIONS", [*MIGRATIONS, extra])
    with StateDB(path):
        pass
    with StateDB(path) as state:
        version = state.schema_version
    assert calls == [1]
    assert version == len(MIGRATIONS) + 1


def test_refuses_newer_schema(tmp_path: Path):
    path = tmp_path / "state.db"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 99")
    connection.close()
    with pytest.raises(ConfigError, match="newer"):
        StateDB(path)


def test_sync_state_roundtrip(db: StateDB, clock: FakeClock):
    assert db.get_sync_state("a1", "Email") is None
    db.set_sync_state("a1", "Email", "s1")
    db.set_sync_state("a1", "Email", "s2")
    assert db.get_sync_state("a1", "Email") == "s2"
    assert db.get_sync_state("a2", "Email") is None
    [row] = db.list_sync_states()
    assert (row.account_id, row.data_type, row.state) == ("a1", "Email", "s2")
    assert row.updated_at == "2026-12-05T10:00:00Z"


def test_upsert_item_keeps_first_seen_and_revives(db: StateDB, clock: FakeClock):
    db.upsert_item("a1", "Email", "e1", path="p1", sha256="h1", meta={"k": ["$seen"]})
    clock.advance(hours=1)
    db.tombstone_items("a1", "Email", ["e1"])
    clock.advance(hours=1)
    db.upsert_item("a1", "Email", "e1", path="p1", sha256="h1", meta={"k": []})
    item = db.get_item("a1", "Email", "e1")
    assert item is not None
    assert item.first_seen == "2026-12-05T10:00:00Z"
    assert item.last_seen == "2026-12-05T12:00:00Z"
    assert item.deleted_at is None
    assert item.meta == {"k": []}


def test_state_files_are_private_even_under_a_permissive_umask(tmp_path: Path):
    meta_dir = tmp_path / ".jmapvault"
    meta_dir.mkdir()
    meta_dir.chmod(0o755)
    (meta_dir / "state.db").touch(mode=0o644)
    old = os.umask(0o022)
    try:
        with StateDB(meta_dir / "state.db") as state:
            state.upsert_item("a1", "Email", "e1", path="p", sha256="h", meta={})
            modes = {f.name: stat.S_IMODE(f.stat().st_mode) for f in meta_dir.iterdir()}
    finally:
        os.umask(old)
    assert stat.S_IMODE(meta_dir.stat().st_mode) == 0o700
    assert modes
    assert all(mode == 0o600 for mode in modes.values()), modes


def test_new_meta_dir_is_private(tmp_path: Path):
    old = os.umask(0o022)
    try:
        with StateDB(tmp_path / ".jmapvault" / "state.db"):
            pass
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / ".jmapvault").stat().st_mode) == 0o700


def test_live_ids_and_tombstones(db: StateDB, clock: FakeClock):
    for item_id in ("e1", "e2", "e3"):
        db.upsert_item("a1", "Email", item_id, path=item_id, sha256=item_id, meta={})
    assert db.tombstone_items("a1", "Email", ["e1", "e2", "nope"]) == 2
    assert db.tombstone_items("a1", "Email", ["e1"]) == 0
    assert db.live_item_ids("a1", "Email") == {"e3"}
    assert db.tombstone_counts() == {("a1", "Email"): 2}
    assert db.live_counts() == {("a1", "Email"): 1}
    assert db.tombstones_older_than(30) == []
    clock.advance(days=31)
    assert {i.item_id for i in db.tombstones_older_than(30)} == {"e1", "e2"}
    db.purge_item("a1", "Email", "e1")
    assert db.get_item("a1", "Email", "e1") is None


def test_transaction_rolls_back_items_and_state(db: StateDB):
    db.set_sync_state("a1", "Email", "old")
    with pytest.raises(ValueError, match="boom"), db.transaction():
        db.upsert_item("a1", "Email", "e1", path="p", sha256="h", meta={})
        db.set_sync_state("a1", "Email", "new")
        raise ValueError("boom")
    assert db.get_item("a1", "Email", "e1") is None
    assert db.get_sync_state("a1", "Email") == "old"


def test_transaction_commits(db: StateDB):
    with db.transaction():
        db.upsert_item("a1", "Email", "e1", path="p", sha256="h", meta={})
        db.set_sync_state("a1", "Email", "new")
    assert db.get_item("a1", "Email", "e1") is not None
    assert db.get_sync_state("a1", "Email") == "new"


def test_runs(db: StateDB, clock: FakeClock):
    first = db.begin_run(dry_run=False)
    clock.advance(seconds=5)
    db.finish_run(first, exit_code=1, stats={"mail": {"new": 2}}, errors=[{"message": "x"}])
    second = db.begin_run(dry_run=True)
    runs = db.recent_runs(limit=5)
    assert [r.id for r in runs] == [second, first]
    assert runs[0].finished_at is None
    assert runs[0].dry_run is True
    assert runs[1].exit_code == 1
    assert runs[1].stats == {"mail": {"new": 2}}
    assert runs[1].errors == [{"message": "x"}]
    assert runs[1].finished_at == "2026-12-05T10:00:05Z"
    assert len(db.recent_runs(limit=1)) == 1


def test_live_items_excludes_tombstones(db: StateDB):
    for item_id in ("e1", "e2"):
        db.upsert_item("a1", "Email", item_id, path=item_id, sha256=item_id, meta={"k": 1})
    db.upsert_item("a2", "Email", "other", path="o", sha256="o", meta={})
    db.tombstone_items("a1", "Email", ["e2"])

    assert [(i.item_id, i.meta) for i in db.live_items("a1", "Email")] == [("e1", {"k": 1})]


def test_read_only_open_reads_without_writing(tmp_path: Path):
    path = tmp_path / ".jmapvault" / "state.db"
    with StateDB(path) as writable:
        writable.set_sync_state("a1", "Email", "s1")
    before = sorted(p.name for p in path.parent.iterdir())

    with StateDB(path, read_only=True) as readonly:
        assert readonly.get_sync_state("a1", "Email") == "s1"
        with pytest.raises(sqlite3.OperationalError):
            readonly.set_sync_state("a1", "Email", "s2")

    assert sorted(p.name for p in path.parent.iterdir()) == before


def test_path_is_shared_while_any_other_item_keeps_it_even_a_tombstone(tmp_path: Path):
    with StateDB(tmp_path / "state.db") as db:
        db.upsert_item("a1", "Email", "e1", path="a1/mail/x.eml", sha256="x", meta={})
        assert not db.is_path_shared("a1", "Email", "e1", "a1/mail/x.eml")
        db.upsert_item("a1", "Email", "e2", path="a1/mail/x.eml", sha256="x", meta={})
        db.tombstone_items("a1", "Email", ["e2"])
        assert db.is_path_shared("a1", "Email", "e1", "a1/mail/x.eml")
        db.purge_item("a1", "Email", "e2")
        assert not db.is_path_shared("a1", "Email", "e1", "a1/mail/x.eml")


def test_shared_path_lookup_uses_an_index_not_a_table_scan(tmp_path: Path):
    path = tmp_path / "state.db"
    with StateDB(path):
        pass
    connection = sqlite3.connect(path)
    plan = connection.execute(
        "EXPLAIN QUERY PLAN SELECT 1 FROM items WHERE path = ? "
        "AND NOT (account_id = ? AND data_type = ? AND item_id = ?) LIMIT 1",
        ("p", "a", "t", "i"),
    ).fetchall()
    connection.close()

    assert any("items_path" in row[-1] for row in plan)


def test_read_only_sees_committed_data_still_in_the_wal(tmp_path):
    path = tmp_path / "state.db"
    writer = StateDB(path)
    writer.set_sync_state("A1", "Email", "s42")

    with StateDB(path, read_only=True) as reader:
        assert reader.get_sync_state("A1", "Email") == "s42"
    writer.close()


def test_pending_items_count_attempts_and_clear(db: StateDB, clock: FakeClock):
    db.add_pending("a1", "Email", "e1", "boom")
    clock.advance(minutes=1)
    db.add_pending("a1", "Email", "e1", "boom again")
    db.add_pending("a1", "Email", "e2", "nope")
    db.add_pending("a1", "ContactCard", "c1", "bad")

    assert db.pending_ids("a1", "Email") == ["e1", "e2"]
    [first, _] = db.pending_items("a1", "Email")
    assert (first.item_id, first.attempts, first.last_error) == ("e1", 2, "boom again")
    assert first.updated_at == "2026-12-05T10:01:00Z"
    assert db.pending_counts() == {("a1", "ContactCard"): 1, ("a1", "Email"): 2}

    db.clear_pending("a1", "Email", ["e1", "unknown"])

    assert db.pending_ids("a1", "Email") == ["e2"]


def test_v1_database_is_migrated_with_a_pending_table(tmp_path: Path):
    path = tmp_path / "state.db"
    connection = sqlite3.connect(path)
    MIGRATIONS[0](connection)
    connection.execute("PRAGMA user_version = 1")
    connection.commit()
    connection.close()

    with StateDB(path) as state:
        assert state.schema_version == len(MIGRATIONS) >= 2
        state.add_pending("a1", "Email", "e1", "x")
        assert state.pending_ids("a1", "Email") == ["e1"]


def test_read_only_v1_database_reports_no_pending(tmp_path: Path):
    path = tmp_path / "state.db"
    connection = sqlite3.connect(path)
    MIGRATIONS[0](connection)
    connection.execute("PRAGMA user_version = 1")
    connection.commit()
    connection.close()

    with StateDB(path, read_only=True) as state:
        assert state.pending_ids("a1", "Email") == []
        assert state.pending_counts() == {}


def test_live_items_by_received_at_streams_in_order_and_skips_tombstones(db: StateDB):
    db.upsert_item("a1", "Email", "e2", path="p2", sha256="h", meta={"receivedAt": "2026-01-02"})
    db.upsert_item("a1", "Email", "e1", path="p1", sha256="h", meta={"receivedAt": "2026-01-02"})
    db.upsert_item("a1", "Email", "e3", path="p3", sha256="h", meta={"receivedAt": "2026-01-01"})
    db.upsert_item("a1", "Email", "e4", path="p4", sha256="h", meta={})
    db.upsert_item("a1", "Email", "e5", path="p5", sha256="h", meta={"receivedAt": "2027-01-01"})
    db.tombstone_items("a1", "Email", ["e5"])
    db.upsert_item("a2", "Email", "e6", path="p6", sha256="h", meta={})

    rows = db.live_items_by_received_at("a1", "Email")

    assert not isinstance(rows, list)
    assert [item.item_id for item in rows] == ["e4", "e3", "e1", "e2"]


def test_tombstones_older_than_can_be_limited_to_one_account_and_type(
    db: StateDB, clock: FakeClock
):
    db.upsert_item("a1", "Email", "e1", path="p1", sha256="h", meta={})
    db.upsert_item("a2", "Email", "e2", path="p2", sha256="h", meta={})
    db.upsert_item("a1", "ContactCard", "c1", path="p3", sha256="h", meta={})
    for account, data_type, item_id in (
        ("a1", "Email", "e1"),
        ("a2", "Email", "e2"),
        ("a1", "ContactCard", "c1"),
    ):
        db.tombstone_items(account, data_type, [item_id])
    clock.advance(days=31)

    found = db.tombstones_older_than(30, account_id="a1", data_type="Email")

    assert [i.item_id for i in found] == ["e1"]


def test_in_memory_database_touches_nothing_on_disk(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    before = stat.S_IMODE(tmp_path.stat().st_mode)

    with StateDB(Path(":memory:")) as state:
        state.set_sync_state("a1", "Email", "s1")

    assert list(tmp_path.iterdir()) == []
    assert stat.S_IMODE(tmp_path.stat().st_mode) == before
