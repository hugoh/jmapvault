import json
import time
from datetime import timedelta

import anyio
import httpx
import pytest
import respx
import typer

from jmapvault.cli import app, parse_duration
from jmapvault.exit_codes import ExitCode, worst_exit_code
from jmapvault.state import StateDB, state_db_path
from jmapvault.syncers import mail as mail_syncer
from tests.fake_jmap import DOWNLOAD_RE
from tests.mail_helpers import RAW_1, RAW_2, backup, make_profile, object_files
from tests.test_cli import add_second_profile, configure, invoke, runner


@pytest.fixture
def config_path(tmp_path):
    return tmp_path / "cfg" / "config.toml"


def hang_on(server, blob_id):
    async def download(request: httpx.Request, **groups: str) -> httpx.Response:
        match = DOWNLOAD_RE.match(str(request.url))
        assert match
        if match["blob"] == blob_id:
            await anyio.sleep_forever()
        return server._download_response(request, **groups)

    return respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=download)


@pytest.mark.anyio
async def test_a_run_past_its_deadline_keeps_its_progress_and_the_next_one_resumes(
    server, destination
):
    server.add_email("A1", RAW_1)
    slow = server.add_email("A1", RAW_2)
    route = hang_on(server, slow.blob_id)
    profile = make_profile(destination)

    report = await backup(profile, deadline=time.monotonic() + 1)

    assert report.exit_code == ExitCode.INCOMPLETE
    assert report.unfinished == ["A1/mail"]
    assert report.errors == []
    assert report.stats["A1/mail"].new == 1
    assert not list(destination.rglob(".dl-*"))
    with StateDB(state_db_path(destination)) as db:
        assert db.get_sync_state("A1", "Email") is None
    [record] = (destination / ".jmapvault" / "runs").glob("*.json")
    assert json.loads(record.read_text())["exit_code"] == ExitCode.INCOMPLETE

    route.mock(side_effect=server._download_response)
    resumed = await backup(profile, deadline=time.monotonic() + 60)

    assert (resumed.exit_code, resumed.unfinished) == (ExitCode.OK, [])
    assert resumed.stats["A1/mail"].new == 1
    assert len(object_files(destination)) == 2


@pytest.mark.anyio
async def test_types_left_when_time_is_up_are_not_started(server, destination):
    server.add_email("A1", RAW_1)

    report = await backup(make_profile(destination), deadline=time.monotonic())

    assert report.exit_code == ExitCode.INCOMPLETE
    assert report.unfinished == ["A1/mail"]
    assert server.downloads == []


@pytest.mark.anyio
async def test_the_deadline_does_not_lose_a_finished_download(server, destination, monkeypatch):
    server.add_email("A1", RAW_1)
    monkeypatch.setattr(mail_syncer, "COMMIT_EVERY", 1)
    real_download = mail_syncer.MailSyncer._download

    async def download_until_the_deadline_passed(self, *args):
        await real_download(self, *args)
        with anyio.CancelScope(shield=True):
            await anyio.sleep(max(0, deadline - time.monotonic()) + 0.05)

    monkeypatch.setattr(mail_syncer.MailSyncer, "_download", download_until_the_deadline_passed)
    deadline = time.monotonic() + 0.5

    report = await backup(make_profile(destination), deadline=deadline)

    assert report.exit_code == ExitCode.INCOMPLETE
    assert report.stats["A1/mail"].new == 1


def test_the_command_says_what_is_unfinished_and_exits_3(
    config_path, destination, monkeypatch, server
):
    configure(config_path, destination, monkeypatch)
    slow = server.add_email("A1", RAW_1)
    hang_on(server, slow.blob_id)

    result = invoke(config_path, "backup", "--max-duration", "1s", "--progress", "none")

    assert result.exit_code == ExitCode.INCOMPLETE, result.output
    assert "A1/mail" in result.output
    assert "run again" in " ".join(result.output.split())


def test_all_profiles_share_the_time(config_path, destination, tmp_path, monkeypatch, server):
    configure(config_path, destination, monkeypatch)
    add_second_profile(config_path, tmp_path)
    slow = server.add_email("A1", RAW_1)
    hang_on(server, slow.blob_id)
    began = time.monotonic()

    result = invoke(
        config_path, "backup", "--all-profiles", "--max-duration", "1s", "--progress", "none"
    )

    assert result.exit_code == ExitCode.INCOMPLETE, result.output
    assert result.output.count("run again") == 2
    assert time.monotonic() - began < 1.9


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("45s", timedelta(seconds=45)),
        ("90m", timedelta(minutes=90)),
        ("2h", timedelta(hours=2)),
        ("1h30m", timedelta(hours=1, minutes=30)),
        ("1h2m3s", timedelta(hours=1, minutes=2, seconds=3)),
    ],
)
def test_durations(text, expected):
    assert parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "90", "0s", "2 h", "-1h", "30m1h", "1d"])
def test_invalid_durations(text):
    with pytest.raises(typer.BadParameter):
        parse_duration(text)


def test_an_invalid_duration_is_a_usage_error():
    result = runner.invoke(app, ["backup", "--max-duration", "soon"])

    assert result.exit_code == ExitCode.FATAL
    assert "1h30m" in result.output


def test_a_fatal_error_outranks_an_incomplete_run():
    assert worst_exit_code(ExitCode.INCOMPLETE, ExitCode.FATAL) == ExitCode.FATAL
    assert worst_exit_code(ExitCode.INCOMPLETE, ExitCode.PARTIAL) == ExitCode.INCOMPLETE
    assert worst_exit_code(ExitCode.OK, ExitCode.PARTIAL) == ExitCode.PARTIAL
