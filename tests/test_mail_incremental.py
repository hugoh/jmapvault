import json

import pytest

from jmapvault.state import StateDB, state_db_path
from jmapvault.store import encode_component
from jmapvault.syncers.mail import REFRESH_PROPERTIES, MailSyncer
from tests.mail_helpers import (
    RAW_1,
    RAW_2,
    RAW_3,
    RecordingReporter,
    backup,
    make_profile,
    object_files,
    snapshot,
)

pytestmark = pytest.mark.anyio


def index_rows(destination, account="A1"):
    text = (destination / encode_component(account) / "mail" / "index.jsonl").read_text()
    return [json.loads(line) for line in text.splitlines()]


def item(destination, email_id, account="A1"):
    with StateDB(state_db_path(destination)) as db:
        return db.get_item(account, "Email", email_id)


def email_state(destination, account="A1"):
    with StateDB(state_db_path(destination)) as db:
        return db.get_sync_state(account, "Email")


async def test_second_run_without_changes_fetches_nothing_and_keeps_state(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    server.downloads.clear()
    server.api_calls.clear()

    report = await backup(profile)

    assert report.exit_code == 0
    assert server.downloads == []
    methods = server.methods_called()
    assert "Email/changes" in methods
    assert "Email/query" not in methods
    assert "Email/get" not in methods
    assert email_state(destination) == server.accounts["A1"].email_state
    stats = report.stats["A1/mail"]
    assert (stats.new, stats.updated, stats.deleted) == (0, 0, 0)


async def test_a_lost_mailboxes_file_is_written_again(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    mailboxes = destination / encode_component("A1") / "mail" / "mailboxes.json"
    mailboxes.unlink()

    report = await backup(profile)

    assert report.exit_code == 0
    assert {m["id"] for m in json.loads(mailboxes.read_text())} == {"inbox", "archive"}


async def test_an_index_left_stale_by_an_interrupted_run_is_rewritten_next_run(
    server, destination, monkeypatch
):
    first = server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    second = server.add_email("A1", RAW_2)
    write_index = MailSyncer._write_index

    def interrupted(self, ctx):
        raise KeyboardInterrupt

    monkeypatch.setattr(MailSyncer, "_write_index", interrupted)
    with pytest.raises(KeyboardInterrupt):
        await backup(profile)
    monkeypatch.setattr(MailSyncer, "_write_index", write_index)

    report = await backup(profile)

    assert report.exit_code == 0
    assert [row["id"] for row in index_rows(destination)] == [first.id, second.id]


async def test_new_mail_is_downloaded_incrementally(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    server.downloads.clear()
    server.api_calls.clear()
    second = server.add_email("A1", RAW_2)

    report = await backup(profile)

    assert report.stats["A1/mail"].new == 1
    assert server.downloads == [second.blob_id]
    assert "Email/query" not in server.methods_called()
    assert [row["id"] for row in index_rows(destination)] == ["e1", second.id]
    assert email_state(destination) == server.accounts["A1"].email_state


async def test_keyword_change_updates_meta_without_download(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    server.downloads.clear()
    server.api_calls.clear()
    server.set_keywords("A1", "e1", ["$seen", "$flagged"])

    report = await backup(profile)

    assert server.downloads == []
    assert report.stats["A1/mail"].updated == 1
    assert item(destination, "e1").meta["keywords"] == {"$seen": True, "$flagged": True}
    assert index_rows(destination)[0]["keywords"] == {"$seen": True, "$flagged": True}
    get_calls = [args for name, args in server.api_calls if name == "Email/get"]
    assert get_calls
    assert all(args["properties"] == REFRESH_PROPERTIES for args in get_calls)


async def test_move_between_mailboxes_updates_mailbox_ids(server, destination):
    server.add_email("A1", RAW_1, mailboxes=["inbox"])
    profile = make_profile(destination)
    await backup(profile)
    server.move_email("A1", "e1", ["archive"])

    await backup(profile)

    assert item(destination, "e1").meta["mailboxIds"] == {"archive": True}
    assert index_rows(destination)[0]["mailboxIds"] == {"archive": True}
    assert item(destination, "e1").meta["subject"] == "Subject 1"


async def test_destroyed_email_is_tombstoned_and_leaves_the_index(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_2)
    profile = make_profile(destination)
    await backup(profile)
    server.destroy_email("A1", "e1")

    report = await backup(profile)

    assert report.stats["A1/mail"].deleted == 1
    assert item(destination, "e1").deleted_at is not None
    assert [row["id"] for row in index_rows(destination)] == ["e2"]
    assert len(object_files(destination)) == 2


async def test_allow_delete_with_zero_grace_removes_the_file(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_2)
    profile = make_profile(destination, allow_delete=True, delete_grace_days=0)
    await backup(profile)
    server.destroy_email("A1", "e1")

    await backup(profile)

    assert item(destination, "e1") is None
    assert len(object_files(destination)) == 1
    assert object_files(destination)[0].read_bytes() == RAW_2


async def test_allow_delete_keeps_a_blob_shared_with_a_live_item(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_1)
    profile = make_profile(destination, allow_delete=True, delete_grace_days=0)
    await backup(profile)
    server.destroy_email("A1", "e1")

    await backup(profile)

    assert item(destination, "e1") is None
    assert item(destination, "e2") is not None
    assert len(object_files(destination)) == 1


async def test_allow_delete_respects_the_grace_period(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination, allow_delete=True, delete_grace_days=30)
    await backup(profile)
    server.destroy_email("A1", "e1")

    await backup(profile)

    assert item(destination, "e1").deleted_at is not None
    assert len(object_files(destination)) == 1


async def test_allow_delete_false_keeps_files_and_tombstones(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination, allow_delete=False, delete_grace_days=0)
    await backup(profile)
    server.destroy_email("A1", "e1")

    await backup(profile)

    assert item(destination, "e1").deleted_at is not None
    assert len(object_files(destination)) == 1
    assert index_rows(destination) == []


async def test_changes_are_paged_until_no_more(server, destination):
    server.max_objects_in_get = 2
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    server.api_calls.clear()
    for number in range(5):
        server.add_email("A1", f"Subject: {number}\r\n\r\nbody {number}\r\n".encode())

    report = await backup(profile)

    assert report.stats["A1/mail"].new == 5
    changes = [args for name, args in server.api_calls if name == "Email/changes"]
    assert len(changes) == 3
    assert all(args["maxChanges"] == 2 for args in changes)
    assert len(object_files(destination)) == 6
    assert email_state(destination) == server.accounts["A1"].email_state


async def test_created_and_destroyed_in_the_same_window_is_ignored(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    server.downloads.clear()
    transient = server.add_email("A1", RAW_2)
    server.destroy_email("A1", transient.id)

    report = await backup(profile)

    assert server.downloads == []
    stats = report.stats["A1/mail"]
    assert (stats.new, stats.updated, stats.deleted) == (0, 0, 0)
    assert item(destination, transient.id) is None


async def test_created_and_updated_is_just_created(server, destination):
    profile = make_profile(destination)
    server.add_email("A1", RAW_1)
    await backup(profile)
    fresh = server.add_email("A1", RAW_2)
    server.set_keywords("A1", fresh.id, ["$seen"])

    report = await backup(profile)

    stats = report.stats["A1/mail"]
    assert (stats.new, stats.updated) == (1, 0)
    assert item(destination, fresh.id).meta["keywords"] == {"$seen": True}


async def test_new_mailbox_rewrites_mailboxes_json(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    server.add_mailbox("A1", "work", "Work")

    await backup(profile)

    mailboxes = json.loads((destination / "^a1/mail/mailboxes.json").read_text())
    assert "work" in {m["id"] for m in mailboxes}
    with StateDB(state_db_path(destination)) as db:
        assert db.get_sync_state("A1", "Mailbox") == server.accounts["A1"].mailbox_state


async def test_cannot_calculate_changes_triggers_resync(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_2)
    server.add_email("A1", RAW_3)
    profile = make_profile(destination)
    await backup(profile)
    stale = email_state(destination)
    server.destroy_email("A1", "e1")
    server.set_keywords("A1", "e2", ["$seen"])
    fresh = server.add_email("A1", b"Subject: new\r\n\r\nnew\r\n")
    server.expire_changes_before("A1", server.accounts["A1"].email_state)
    assert stale != server.accounts["A1"].email_state
    server.downloads.clear()
    reporter = RecordingReporter()

    report = await backup(profile, reporter=reporter)

    assert report.exit_code == 0
    assert server.downloads == [fresh.blob_id]
    assert item(destination, "e1").deleted_at is not None
    assert item(destination, "e2").meta["keywords"] == {"$seen": True}
    assert [row["id"] for row in index_rows(destination)] == ["e2", "e3", fresh.id]
    assert any("resync" in message for message in reporter.messages)
    assert email_state(destination) == server.accounts["A1"].email_state


async def test_dry_run_on_incremental_reports_counts_and_writes_nothing(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_2)
    profile = make_profile(destination)
    await backup(profile)
    server.add_email("A1", RAW_3)
    server.set_keywords("A1", "e1", ["$seen"])
    server.destroy_email("A1", "e2")
    before = snapshot(destination)
    server.downloads.clear()
    reporter = RecordingReporter()

    report = await backup(profile, dry_run=True, reporter=reporter)

    assert snapshot(destination) == before
    assert server.downloads == []
    assert any("1 new, 1 updated, 1 deleted" in line for line in report.plan)
    assert report.stats["A1/mail"].new == 1


async def test_dry_run_reports_tombstones_that_would_be_purged(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination, allow_delete=True, delete_grace_days=0)
    await backup(profile)
    server.destroy_email("A1", "e1")
    profile_keep = make_profile(destination, allow_delete=False)
    await backup(profile_keep)
    reporter = RecordingReporter()

    report = await backup(profile, dry_run=True, reporter=reporter)

    assert any("1 to purge" in line for line in report.plan)
    assert item(destination, "e1") is not None


async def test_error_during_incremental_apply_advances_state_and_next_run_retries(
    server, destination
):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    good = server.add_email("A1", RAW_2)
    bad = server.add_email("A1", RAW_3)
    server.failing_blobs = {bad.blob_id}

    first = await backup(profile)

    assert first.exit_code == 1
    assert email_state(destination) == server.accounts["A1"].email_state
    assert item(destination, good.id) is not None
    assert first.stats["A1/mail"].pending == 1

    server.failing_blobs = set()
    server.downloads.clear()
    second = await backup(profile)

    assert second.exit_code == 0
    assert server.downloads == [bad.blob_id]
    assert email_state(destination) == server.accounts["A1"].email_state
    assert len(object_files(destination)) == 3


async def test_failed_meta_refresh_is_pending_and_retried(server, destination):
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    server.set_keywords("A1", "e1", ["$seen"])
    server.api_failures = {"Email/get": "serverFail"}

    report = await backup(profile)

    assert report.exit_code == 1
    assert email_state(destination) == server.accounts["A1"].email_state
    assert item(destination, "e1").meta["keywords"] == {}
    server.api_failures = {}
    await backup(profile)
    assert item(destination, "e1").meta["keywords"] == {"$seen": True}


async def test_purging_an_expired_tombstone_keeps_a_file_a_tombstone_in_grace_still_uses(
    server, destination
):
    server.add_email("A1", RAW_1, mailboxes=["inbox"])
    server.add_email("A1", RAW_1, mailboxes=["archive"])
    keep = make_profile(destination)
    await backup(keep)
    server.destroy_email("A1", "e1")
    server.destroy_email("A1", "e2")
    await backup(keep)
    with StateDB(state_db_path(destination)) as db:
        db._connection.execute(
            "UPDATE items SET deleted_at = '2000-01-01T00:00:00Z' WHERE item_id = 'e1'"
        )

    await backup(make_profile(destination, allow_delete=True, delete_grace_days=30))

    assert item(destination, "e1") is None
    assert item(destination, "e2") is not None
    assert len(object_files(destination)) == 1


@pytest.mark.parametrize(
    ("raw", "received_at"),
    [(RAW_3, "2026-01-01T10:00:00Z"), (RAW_1, "2026-06-01T10:00:00Z")],
    ids=["other size", "other date"],
)
async def test_an_id_now_naming_another_email_stops_mail_and_keeps_the_backup(
    server, destination, raw, received_at
):
    """A rebuilt server hands out the same short ids again."""
    server.add_email("A1", RAW_1)
    profile = make_profile(destination)
    await backup(profile)
    before = (index_rows(destination), email_state(destination), item(destination, "e1"))
    mailboxes = (destination / "^a1" / "mail" / "mailboxes.json").read_bytes()
    account = server.accounts["A1"]
    account.emails.clear()
    server._counter = 0
    server.add_email("A1", raw, received_at=received_at)
    server.add_email("A1", RAW_2)
    server.rename_mailbox("A1", "inbox", "Other")
    server.expire_changes_before("A1", account.email_state)
    server.downloads.clear()

    report = await backup(profile)

    assert report.exit_code == 1
    assert "e1" in report.errors[0].message
    assert "new backup directory" in report.errors[0].message
    assert server.downloads == []
    after = (index_rows(destination), email_state(destination), item(destination, "e1"))
    assert after == before
    assert (destination / "^a1" / "mail" / "mailboxes.json").read_bytes() == mailboxes


async def test_a_date_written_another_way_is_still_the_same_email(server, destination):
    email = server.add_email("A1", RAW_1, received_at="2026-01-01T10:00:00Z")
    profile = make_profile(destination)
    await backup(profile)
    email.received_at = "2026-01-01T10:00:00.000Z"
    server.set_keywords("A1", email.id, ["$seen"])

    report = await backup(profile)

    assert report.errors == []
    assert item(destination, "e1").meta["keywords"] == {"$seen": True}
