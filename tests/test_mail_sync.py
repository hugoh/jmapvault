import json
from pathlib import Path

import httpx
import pytest
import respx

from jmapvault.config import ProfileConfig
from jmapvault.engine import NullReporter, run_backup
from jmapvault.lock import LockHeldError, run_lock
from jmapvault.session import connect
from jmapvault.state import StateDB, state_db_path
from tests.fake_jmap import BASE, CONTACTS, FakeJMAPServer

pytestmark = pytest.mark.anyio

RAW_1 = b"From: bob@example.com\r\nSubject: one\r\n\r\nfirst\r\n"
RAW_2 = b"From: bob@example.com\r\nSubject: two\r\n\r\nsecond\r\n"
RAW_3 = b"From: bob@example.com\r\nSubject: three\r\n\r\nthird\r\n"


class RecordingReporter:
    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.messages: list[str] = []

    def start(self, data_type: str, total: int | None) -> None:
        self.events.append(("start", data_type, total))

    def advance(self, data_type: str, n: int = 1, bytes: int = 0) -> None:
        self.events.append(("advance", data_type, n, bytes))

    def finish(self, data_type: str) -> None:
        self.events.append(("finish", data_type))

    def log(self, message: str) -> None:
        self.messages.append(message)


@pytest.fixture
def server():
    fake = FakeJMAPServer()
    with respx.mock:
        fake.install()
        yield fake


@pytest.fixture
def destination(tmp_path) -> Path:
    return tmp_path / "backup"


def make_profile(destination: Path, **overrides) -> ProfileConfig:
    values = {
        "user": "alice@example.com",
        "server": BASE,
        "destination": str(destination),
        "types": ["mail"],
        **overrides,
    }
    return ProfileConfig.model_validate(values)


async def backup(profile: ProfileConfig, *, only=None, dry_run=False, reporter=None):
    client = await connect(profile, httpx.BasicAuth("alice@example.com", "pw"))
    async with client:
        return await run_backup(
            profile, client, only=only, dry_run=dry_run, reporter=reporter or NullReporter()
        )


def snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def object_files(destination: Path, account: str = "A1") -> list[Path]:
    return sorted((destination / account / "mail" / "objects").rglob("*.eml*"))


async def test_full_sync_writes_blobs_index_mailboxes_items_and_state(server, destination):
    first = server.add_email("A1", RAW_1, mailboxes=["inbox", "archive"], keywords=["$seen"])
    server.add_email("A1", RAW_2, subject="Second")

    report = await backup(make_profile(destination))

    assert report.exit_code == 0
    assert report.errors == []
    stats = report.stats["A1/mail"]
    assert (stats.new, stats.errors, stats.bytes) == (2, 0, len(RAW_1) + len(RAW_2))
    assert len(object_files(destination)) == 2

    mailboxes = json.loads((destination / "A1/mail/mailboxes.json").read_text())
    assert {m["id"] for m in mailboxes} == {"inbox", "archive"}
    assert set(mailboxes[0]) == {"id", "name", "parentId", "role", "sortOrder"}

    index = [
        json.loads(line) for line in (destination / "A1/mail/index.jsonl").read_text().splitlines()
    ]
    assert [row["id"] for row in index] == [first.id, "e2"]
    assert index[0]["sha256"] == server.sha256_of(RAW_1)
    assert index[0]["mailboxIds"] == {"archive": True, "inbox": True}
    assert index[0]["keywords"] == {"$seen": True}
    assert index[0]["subject"] == first.subject

    with StateDB(state_db_path(destination)) as db:
        item = db.get_item("A1", "Email", first.id)
        assert item is not None
        assert item.sha256 == server.sha256_of(RAW_1)
        assert (destination / item.path).read_bytes() == RAW_1
        assert item.meta["blobId"] == first.blob_id
        assert item.meta["threadId"] == first.thread_id
        assert item.meta["from"] == [{"name": None, "email": "bob@example.com"}]
        assert db.get_sync_state("A1", "Email") == server.accounts["A1"].email_state
        assert db.get_sync_state("A1", "Mailbox") == "ms1"
        run = db.recent_runs(1)[0]
        assert run.exit_code == 0
        assert not run.dry_run
    assert list((destination / ".jmapvault" / "runs").glob("*.json"))


async def test_identical_content_is_stored_once(server, destination):
    server.add_email("A1", RAW_1, mailboxes=["inbox"])
    server.add_email("A1", RAW_1, mailboxes=["archive"])

    report = await backup(make_profile(destination))

    assert report.exit_code == 0
    assert len(object_files(destination)) == 1
    with StateDB(state_db_path(destination)) as db:
        assert db.live_item_ids("A1", "Email") == {"e1", "e2"}
        paths = {item.path for item in db.live_items("A1", "Email")}
        assert len(paths) == 1


async def test_failed_download_blocks_state_and_next_run_fetches_only_the_missing(
    server, destination
):
    server.add_email("A1", RAW_1)
    bad = server.add_email("A1", RAW_2)
    server.add_email("A1", RAW_3)
    server.failing_blobs = {bad.blob_id}
    profile = make_profile(destination)

    first = await backup(profile)

    assert first.exit_code == 1
    assert [(e.account, e.data_type, e.item_id) for e in first.errors] == [("A1", "mail", bad.id)]
    assert first.stats["A1/mail"].new == 2
    assert first.stats["A1/mail"].errors == 1
    with StateDB(state_db_path(destination)) as db:
        assert db.get_sync_state("A1", "Email") is None
        assert db.live_item_ids("A1", "Email") == {"e1", "e3"}
        assert db.recent_runs(1)[0].exit_code == 1
    index = (destination / "A1/mail/index.jsonl").read_text().splitlines()
    assert len(index) == 2

    server.failing_blobs = set()
    server.downloads.clear()
    second = await backup(profile)

    assert second.exit_code == 0
    assert server.downloads == [bad.blob_id]
    assert second.stats["A1/mail"].new == 1
    with StateDB(state_db_path(destination)) as db:
        assert db.get_sync_state("A1", "Email") == server.accounts["A1"].email_state
        assert len(db.live_item_ids("A1", "Email")) == 3
    assert len((destination / "A1/mail/index.jsonl").read_text().splitlines()) == 3


async def test_rerun_after_success_downloads_nothing(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    server.downloads.clear()
    server.add_email("A1", RAW_2)

    report = await backup(profile)

    assert report.exit_code == 0
    assert server.downloads == ["b2"]
    assert len(object_files(destination)) == 2


async def test_live_item_with_missing_file_is_downloaded_again(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    object_files(destination)[0].unlink()
    server.downloads.clear()

    report = await backup(profile)

    assert report.exit_code == 0
    assert server.downloads == ["b1"]
    assert len(object_files(destination)) == 1


async def test_query_is_paged(server, destination):
    server.max_objects_in_get = 2
    for number in range(5):
        server.add_email("A1", f"Subject: {number}\r\n\r\nbody {number}\r\n".encode())

    report = await backup(make_profile(destination))

    assert report.exit_code == 0
    assert report.stats["A1/mail"].new == 5
    assert server.methods_called().count("Email/query") >= 3
    assert len(object_files(destination)) == 5
    assert len((destination / "A1/mail/index.jsonl").read_text().splitlines()) == 5


async def test_email_state_is_read_before_the_query(server, destination):
    server.add_email("A1", RAW_1)

    await backup(make_profile(destination))

    methods = [m for m in server.methods_called() if m.startswith("Email/")]
    assert methods.index("Email/get") < methods.index("Email/query")


async def test_dry_run_writes_nothing_and_reports_the_plan(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_2)
    reporter = RecordingReporter()

    report = await backup(make_profile(destination), dry_run=True, reporter=reporter)

    assert report.exit_code == 0
    assert report.dry_run
    assert not destination.exists()
    assert server.downloads == []
    assert any("mail: 2 to download" in message for message in reporter.messages)
    assert report.stats["A1/mail"].new == 2


async def test_dry_run_leaves_an_existing_backup_untouched(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    server.add_email("A1", RAW_2)
    before = snapshot(destination)
    reporter = RecordingReporter()

    await backup(profile, dry_run=True, reporter=reporter)

    assert snapshot(destination) == before
    assert any("mail: 1 to download" in message for message in reporter.messages)
    with StateDB(state_db_path(destination)) as db:
        assert len(db.recent_runs(5)) == 1


async def test_lock_held_raises(server, destination):
    server.add_email("A1", RAW_1)
    with run_lock(destination), pytest.raises(LockHeldError):
        await backup(make_profile(destination))


async def test_primary_account_is_the_default(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A2", RAW_2)

    report = await backup(make_profile(destination))

    assert set(report.stats) == {"A1/mail"}
    assert not (destination / "A2").exists()


async def test_all_accounts(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A2", RAW_2)

    report = await backup(make_profile(destination, accounts="all"))

    assert report.exit_code == 0
    assert set(report.stats) == {"A1/mail", "A2/mail"}
    assert len(object_files(destination, "A2")) == 1


async def test_explicit_account_list_with_unknown_id(server, destination):
    server.add_email("A2", RAW_2)

    report = await backup(make_profile(destination, accounts=["A2", "A9"]))

    assert report.exit_code == 1
    assert set(report.stats) == {"A2/mail"}
    assert [(e.account, "A9" in e.message) for e in report.errors] == [("A9", True)]


async def test_account_without_mail_capability_is_skipped(server, destination):
    server.add_account("A3", "contacts@example.com", {CONTACTS: {}})
    server.add_email("A1", RAW_1)

    report = await backup(make_profile(destination, accounts="all"))

    assert report.exit_code == 0
    assert report.errors == []
    assert set(report.stats) == {"A1/mail", "A2/mail"}
    assert not (destination / "A3").exists()


async def test_types_without_a_syncer_or_not_requested_do_nothing(server, destination):
    server.add_email("A1", RAW_1)

    contacts_only = await backup(make_profile(destination, types=["contacts"]))
    filtered_out = await backup(make_profile(destination), only={"contacts"})

    assert contacts_only.stats == {}
    assert filtered_out.stats == {}
    assert server.api_calls == []


async def test_zstd_compression_writes_eml_zst(server, destination):
    server.add_email("A1", RAW_1)

    report = await backup(make_profile(destination, mail={"compress": "zstd"}))

    assert report.exit_code == 0
    files = object_files(destination)
    assert [path.name.endswith(".eml.zst") for path in files] == [True]


async def test_method_error_is_recorded_and_other_accounts_continue(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A2", RAW_2)
    server.api_failures = {"Email/query": "serverFail"}

    report = await backup(make_profile(destination, accounts="all"))

    assert report.exit_code == 1
    assert {(e.account, e.data_type) for e in report.errors} == {("A1", "mail"), ("A2", "mail")}
    assert "serverFail" in report.errors[0].message
    with StateDB(state_db_path(destination)) as db:
        assert db.get_sync_state("A1", "Email") is None


async def test_reporter_sees_progress(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_2)
    reporter = RecordingReporter()

    await backup(make_profile(destination), reporter=reporter)

    assert reporter.events[0] == ("start", "mail", 2)
    assert reporter.events[-1] == ("finish", "mail")
    advanced = [event for event in reporter.events if event[0] == "advance"]
    assert sum(event[2] for event in advanced) == 2
    assert sum(event[3] for event in advanced) == len(RAW_1) + len(RAW_2)
