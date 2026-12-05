import json

import pytest
from typer.testing import CliRunner

from jmapvault.cli import app
from jmapvault.exit_codes import ExitCode
from jmapvault.state import StateDB, state_db_path
from jmapvault.store import Store, atomic_write_jsonl
from tests.mail_helpers import put_bytes

runner = CliRunner()


def invoke(config_path, *args):
    return runner.invoke(app, ["--config", str(config_path), *args])


@pytest.fixture
def destination(tmp_path):
    return tmp_path / "backup"


@pytest.fixture
def config_path(tmp_path, destination):
    path = tmp_path / "cfg" / "config.toml"
    result = invoke(
        path,
        "init",
        "--server",
        "https://mail.example.com",
        "--user",
        "alice@example.com",
        "--destination",
        str(destination),
    )
    assert result.exit_code == 0, result.output
    return path


def seed(destination, *, break_file=False):
    store = Store(destination)
    with StateDB(state_db_path(destination)) as db:
        digest, relpath = put_bytes(store, "A1", b"hello")
        db.upsert_item("A1", "Email", "e1", path=relpath, sha256=digest, meta={})
        atomic_write_jsonl(
            destination / store.mail_index_path("A1"),
            [{"id": "e1", "sha256": digest, "path": relpath}],
        )
    if break_file:
        (destination / relpath).write_bytes(b"tampered")


def test_verify_without_state_db_is_fatal(config_path):
    result = invoke(config_path, "verify")

    assert result.exit_code == ExitCode.FATAL
    assert "state.db" in result.output


def test_verify_with_unknown_profile_is_fatal(tmp_path):
    result = invoke(tmp_path / "missing.toml", "verify")

    assert result.exit_code == ExitCode.FATAL


def test_verify_clean_exits_zero(config_path, destination):
    seed(destination)

    result = invoke(config_path, "verify", "--deep")

    assert result.exit_code == ExitCode.OK, result.output
    assert "Email" in result.output


def test_verify_deep_finds_corruption(config_path, destination):
    seed(destination, break_file=True)

    assert invoke(config_path, "verify").exit_code == ExitCode.OK
    result = invoke(config_path, "verify", "--deep")

    assert result.exit_code == ExitCode.PARTIAL
    assert "corrupt" in result.output


def test_verify_json_output(config_path, destination):
    seed(destination, break_file=True)

    result = runner.invoke(
        app, ["--config", str(config_path), "verify", "--deep", "--json"], catch_exceptions=False
    )

    assert result.exit_code == ExitCode.PARTIAL
    payload = json.loads(result.stdout)
    assert payload["exit_code"] == 1
    assert payload["problems"][0]["kind"] == "corrupt"


def test_verify_warnings_only_exit_zero(config_path, destination):
    seed(destination)
    stray = destination / "^a1" / "sieve" / "ghost.sieve"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"")

    result = invoke(config_path, "verify")

    assert result.exit_code == ExitCode.OK
    assert "orphan" in result.output


def test_verify_os_error_exits_2_without_traceback(tmp_path, monkeypatch):
    config_path = tmp_path / "config.toml"
    config_path.write_text(f'[profiles.p]\nuser = "a@b.c"\ndestination = "{tmp_path / "backup"}"\n')

    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("jmapvault.cli.verify_backup", refuse)

    result = runner.invoke(app, ["--config", str(config_path), "verify"])

    assert result.exit_code == ExitCode.FATAL
    assert "Permission denied" in result.output
    assert "Traceback" not in result.output
