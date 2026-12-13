import time

import httpx
import pytest
import respx

from jmapvault.credentials import build_auth
from jmapvault.engine import run_backup
from jmapvault.exit_codes import ExitCode
from jmapvault.lock import run_lock
from jmapvault.progress import QuietReporter
from jmapvault.session import connect
from jmapvault.state import StateDB, state_db_path
from tests.mail_helpers import RAW_1, RAW_2, RAW_3, backup, make_profile
from tests.test_oauth import ISSUER, TOKEN_URL, USER, store_record

pytestmark = pytest.mark.anyio


def assert_run_ended_fatally(report, destination, *, expected_message):
    assert report.exit_code == ExitCode.FATAL
    auth_errors = [e for e in report.errors if expected_message in e.message]
    assert len(auth_errors) == 1
    assert len(report.errors) == 1
    with StateDB(state_db_path(destination)) as db:
        assert db.get_sync_state("A1", "Email") is None
        assert db.pending_ids("A1", "Email") == []
        assert db.recent_runs(1)[0].exit_code == ExitCode.FATAL
    assert list((destination / ".jmapvault" / "runs").glob("*.json"))
    with run_lock(destination):
        pass
    assert list(destination.rglob(".dl-*")) == []


async def test_401_on_a_blob_download_ends_the_run_fatally(server, destination):
    server.add_email("A1", RAW_1)
    bad = server.add_email("A1", RAW_2)
    server.add_email("A1", RAW_3)
    server.unauthorized_blobs = {bad.blob_id}

    report = await backup(make_profile(destination))

    assert_run_ended_fatally(report, destination, expected_message="jmapvault auth")


async def test_401_on_a_blob_download_does_not_retry_the_remaining_emails(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_2)
    server.add_email("A1", RAW_3)
    server.unauthorized_blobs = {"b1", "b2", "b3"}
    profile = make_profile(destination, concurrency=1)

    report = await backup(profile)

    assert report.exit_code == ExitCode.FATAL
    assert server.downloads == ["b1"]
    assert report.stats["A1/mail"].errors == 1


async def test_401_on_email_get_mid_run_ends_the_run_fatally(server, destination):
    server.max_objects_in_get = 1
    for raw in (RAW_1, RAW_2, RAW_3):
        server.add_email("A1", raw)
    server.reject_after = {"Email/get": 1}

    report = await backup(make_profile(destination))

    assert_run_ended_fatally(report, destination, expected_message="jmapvault auth")
    assert server.rejected == ["Email/get"]


async def test_401_on_email_query_leaves_state_untouched(server, destination):
    server.add_email("A1", RAW_1)
    server.reject_after = {"Email/query": 0}

    report = await backup(make_profile(destination))

    assert_run_ended_fatally(report, destination, expected_message="jmapvault auth")


async def test_auth_failure_stops_the_remaining_data_types(server, destination):
    server.add_email("A1", RAW_1)
    server.reject_after = {"Email/query": 0}

    report = await backup(make_profile(destination, types=["mail", "settings"]))

    assert report.exit_code == ExitCode.FATAL
    assert "A1/settings" not in report.stats or report.stats["A1/settings"].errors == 0


async def test_a_dry_run_hitting_a_401_exits_fatally(server, destination):
    server.add_email("A1", RAW_1)
    server.reject_after = {"Email/query": 0}

    report = await backup(make_profile(destination), dry_run=True)

    assert report.exit_code == ExitCode.FATAL


async def test_refused_oauth_refresh_mid_run_ends_the_run_fatally(
    server, destination, fake_keyring
):
    for raw in (RAW_1, RAW_2, RAW_3):
        server.add_email("A1", raw)
    server.www_authenticate = 'Bearer realm="jmap"'
    server.unauthorized_blobs = {"b2"}
    store_record(fake_keyring, expires_at=time.time() + 3600)
    mock_discovery_for_refresh()
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    profile = make_profile(destination, auth="oauth2", user=USER)

    client = await connect(profile, build_auth(profile))
    async with client:
        report = await run_backup(
            profile, client, only=None, dry_run=False, reporter=QuietReporter()
        )

    assert_run_ended_fatally(report, destination, expected_message="the OAuth token was refused")


def mock_discovery_for_refresh():
    respx.get(f"{ISSUER}/.well-known/oauth-authorization-server").mock(
        return_value=httpx.Response(200, json={"issuer": ISSUER, "token_endpoint": TOKEN_URL})
    )
