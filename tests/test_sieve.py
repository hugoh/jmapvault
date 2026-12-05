import json

import httpx
import pytest
import respx

from jmapvault.state import StateDB, state_db_path
from tests.fake_jmap import DOWNLOAD_RE
from tests.mail_helpers import backup, make_profile, snapshot

pytestmark = pytest.mark.anyio

KEEP = b'require "fileinto";\r\nfileinto "Spam";\r\n'
OTHER = b"keep;\r\n"


def profile_for(destination, **overrides):
    return make_profile(destination, types=["sieve"], **overrides)


def scripts_json(destination):
    return json.loads((destination / "^a1/sieve/scripts.json").read_text())


async def test_scripts_are_written_with_index(pim, destination):
    pim.add_sieve_script("A1", "s1", "main", KEEP, active=True)
    pim.add_sieve_script("A1", "s2", "vacation", OTHER)

    report = await backup(profile_for(destination))

    assert report.exit_code == 0
    assert report.stats["A1/sieve"].new == 2
    assert (destination / "^a1/sieve/s1.sieve").read_bytes() == KEEP
    assert (destination / "^a1/sieve/s2.sieve").read_bytes() == OTHER
    rows = scripts_json(destination)
    assert [row["id"] for row in rows] == ["s1", "s2"]
    assert rows[0]["name"] == "main"
    assert rows[0]["isActive"] is True
    assert rows[0]["blobId"] == pim.sieve_scripts["A1"]["s1"]["blobId"]
    assert rows[0]["sha256"] == pim.sha256_of(KEEP)
    assert rows[1]["isActive"] is False


async def test_unchanged_scripts_are_not_downloaded_again(pim, destination):
    pim.add_sieve_script("A1", "s1", "main", KEEP)
    await backup(profile_for(destination))
    pim.downloads.clear()

    report = await backup(profile_for(destination))

    assert pim.downloads == []
    assert report.stats["A1/sieve"].new == 0
    assert report.stats["A1/sieve"].updated == 0


async def test_changed_content_and_activation_are_picked_up(pim, destination):
    pim.add_sieve_script("A1", "s1", "main", KEEP)
    await backup(profile_for(destination))
    pim.replace_sieve_content("A1", "s1", OTHER)
    pim.sieve_scripts["A1"]["s1"]["isActive"] = True

    report = await backup(profile_for(destination))

    assert report.stats["A1/sieve"].updated == 1
    assert (destination / "^a1/sieve/s1.sieve").read_bytes() == OTHER
    assert scripts_json(destination)[0]["isActive"] is True


async def test_activation_change_without_new_content_updates_index_only(pim, destination):
    pim.add_sieve_script("A1", "s1", "main", KEEP)
    await backup(profile_for(destination))
    pim.downloads.clear()
    pim.sieve_scripts["A1"]["s1"]["isActive"] = True

    await backup(profile_for(destination))

    assert pim.downloads == []
    assert scripts_json(destination)[0]["isActive"] is True


async def test_removed_script_goes_to_trash(pim, destination):
    pim.add_sieve_script("A1", "s1", "main", KEEP)
    pim.add_sieve_script("A1", "s2", "old", OTHER)
    await backup(profile_for(destination))
    pim.remove_sieve_script("A1", "s2")

    report = await backup(profile_for(destination))

    assert report.stats["A1/sieve"].deleted == 1
    assert not (destination / "^a1/sieve/s2.sieve").exists()
    assert (destination / "^a1/.trash/sieve/s2.sieve").read_bytes() == OTHER
    assert [row["id"] for row in scripts_json(destination)] == ["s1"]
    with StateDB(state_db_path(destination)) as db:
        removed = db.get_item("A1", "SieveScript", "s2")
        assert removed is not None
        assert removed.deleted_at is not None


async def test_removed_script_is_deleted_after_grace_when_allowed(pim, destination):
    pim.add_sieve_script("A1", "s2", "old", OTHER)
    await backup(profile_for(destination, allow_delete=True, delete_grace_days=0))
    pim.remove_sieve_script("A1", "s2")

    await backup(profile_for(destination, allow_delete=True, delete_grace_days=0))

    assert not (destination / "^a1/sieve/s2.sieve").exists()
    assert not (destination / "^a1/.trash").exists()
    with StateDB(state_db_path(destination)) as db:
        assert db.get_item("A1", "SieveScript", "s2") is None


async def test_failed_download_is_an_error_and_other_scripts_continue(pim, destination):
    pim.add_sieve_script("A1", "s1", "main", KEEP)
    pim.add_sieve_script("A1", "s2", "other", OTHER)
    pim.failing_blobs.add(pim.sieve_scripts["A1"]["s1"]["blobId"])

    report = await backup(profile_for(destination))

    assert report.exit_code == 1
    assert report.stats["A1/sieve"].errors == 1
    assert not (destination / "^a1/sieve/s1.sieve").exists()
    assert (destination / "^a1/sieve/s2.sieve").exists()
    assert not list((destination / "^a1/sieve").glob(".*.tmp"))


async def test_dry_run_writes_nothing(pim, destination):
    pim.add_sieve_script("A1", "s1", "main", KEEP)

    report = await backup(profile_for(destination), dry_run=True)

    assert report.stats["A1/sieve"].new == 1
    assert not destination.exists() or snapshot(destination) == {}


async def test_skipped_when_capability_not_advertised(pim, destination):
    pim.add_sieve_script("A1", "s1", "main", KEEP)
    del pim.accounts["A1"].capabilities["urn:ietf:params:jmap:sieve"]

    report = await backup(profile_for(destination))

    assert "A1/sieve" not in report.stats
    assert "SieveScript/get" not in pim.methods_called()


async def test_transient_download_failure_is_retried(pim, destination):
    pim.add_sieve_script("A1", "s1", "main", KEEP)
    real = pim._download_response
    calls = []

    def handler(request: httpx.Request, **groups: str) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503)
        return real(request, **groups)

    respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=handler)
    retries = {"max_attempts": 3, "initial_backoff_seconds": 0.001, "max_wait_seconds": 0.01}

    report = await backup(profile_for(destination, retries=retries))

    assert report.exit_code == 0
    assert len(calls) == 2
    assert (destination / "^a1/sieve/s1.sieve").read_bytes() == KEEP
