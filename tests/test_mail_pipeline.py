import errno

import anyio
import httpx
import pytest
import respx

from jmapvault.errors import AuthenticationFailed
from jmapvault.state import StateDB, state_db_path
from jmapvault.store import Store
from jmapvault.syncers.mail import _main_failure
from tests.fake_jmap import DOWNLOAD_RE
from tests.mail_helpers import RAW_1, backup, make_profile, object_files

pytestmark = pytest.mark.anyio


async def test_a_slow_blob_does_not_hold_back_the_next_pages(server, destination):
    server.max_objects_in_get = 2
    for _ in range(6):
        server.add_email("A1", RAW_1 + bytes([len(server.accounts["A1"].emails)]))
    first_blob = server.accounts["A1"].emails[0].blob_id
    last_blob = server.accounts["A1"].emails[-1].blob_id
    last_started = anyio.Event()

    async def download(request: httpx.Request, **groups: str) -> httpx.Response:
        match = DOWNLOAD_RE.match(str(request.url))
        assert match
        blob_id = match["blob"]
        if blob_id == last_blob:
            last_started.set()
        if blob_id == first_blob:
            with anyio.fail_after(5):
                await last_started.wait()
        return server._download_response(request, **groups)

    respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=download)

    report = await backup(make_profile(destination, concurrency=3))

    assert report.exit_code == 0
    assert report.stats["A1/mail"].new == 6
    assert len(object_files(destination)) == 6


async def test_files_are_synced_before_their_items_are_recorded(server, destination, monkeypatch):
    from jmapvault.state import StateDB
    from jmapvault.store import Store

    for index in range(5):
        server.add_email("A1", RAW_1 + bytes([index]))
    synced: set[str] = set()
    real_sync = Store.sync_files
    real_upsert = StateDB.upsert_item

    def sync_files(self, relpaths):
        synced.update(relpaths)
        real_sync(self, relpaths)

    def upsert_item(self, account_id, data_type, item_id, *, path, **rest):
        if data_type == "Email":
            assert path in synced
        return real_upsert(self, account_id, data_type, item_id, path=path, **rest)

    monkeypatch.setattr(Store, "sync_files", sync_files)
    monkeypatch.setattr(StateDB, "upsert_item", upsert_item)

    report = await backup(make_profile(destination))

    assert report.exit_code == 0
    assert len(synced) == 5


async def test_a_full_disk_is_reported_as_such(server, destination, monkeypatch):
    server.add_email("A1", RAW_1)

    def full(self, relpaths):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Store, "sync_files", full)
    monkeypatch.setattr("jmapvault.syncers.mail.COMMIT_EVERY", 1)

    report = await backup(make_profile(destination))

    assert [error.message for error in report.errors] == [
        "OSError: [Errno 28] No space left on device"
    ]


async def test_a_full_disk_stops_the_mail_sync_and_the_next_run_catches_up(
    server, destination, monkeypatch
):
    for n in range(30):
        server.add_email("A1", b"message %d\r\n" % n)
    attempts = []

    async def full(*args, **kwargs):
        attempts.append(1)
        raise OSError(errno.ENOSPC, "No space left on device")

    profile = make_profile(destination, concurrency=2)
    with monkeypatch.context() as patched:
        patched.setattr("jmapvault.syncers.mail.download_blob_to", full)
        report = await backup(profile)

    assert len(report.errors) == 1
    assert "No space left" in report.errors[0].message
    assert len(attempts) <= 2
    with StateDB(state_db_path(destination)) as db:
        assert db.pending_items() == []
        assert db.get_sync_state("A1", "Email") is None

    assert (await backup(profile)).stats["A1/mail"].new == 30


def test_a_refused_credential_outranks_other_failures():
    refused = AuthenticationFailed("refused")
    group = ExceptionGroup("", [OSError("disk"), ExceptionGroup("", [refused])])

    assert _main_failure(group) is refused
