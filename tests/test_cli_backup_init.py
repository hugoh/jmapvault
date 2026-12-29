import shutil

import pytest

from jmapvault.exit_codes import ExitCode
from tests.test_cli import RAW_1, configure, invoke


@pytest.fixture
def config_path(tmp_path):
    return tmp_path / "cfg" / "config.toml"


@pytest.fixture
def configured(config_path, destination, monkeypatch):
    configure(config_path, destination, monkeypatch)
    shutil.rmtree(destination)
    return config_path


def backup(config_path, *args):
    return invoke(config_path, "backup", "--progress", "none", *args)


@pytest.mark.parametrize("exists", [True, False])
def test_init_starts_a_backup_in_an_empty_or_absent_directory(
    configured, destination, server, exists
):
    if exists:
        destination.mkdir()
    server.add_email("A1", RAW_1)

    result = backup(configured, "--init")

    assert result.exit_code == ExitCode.OK, result.output
    assert (destination / ".jmapvault" / "meta.toml").exists()
    assert len(list((destination / "^a1" / "mail" / "objects").rglob("*.eml"))) == 1


def test_init_carries_on_with_an_existing_backup(configured, destination, server):
    backup(configured, "--init")
    meta = (destination / ".jmapvault" / "meta.toml").read_text()

    result = backup(configured, "--init")

    assert result.exit_code == ExitCode.OK, result.output
    assert (destination / ".jmapvault" / "meta.toml").read_text() == meta


def test_init_refuses_a_directory_that_holds_something_else(configured, destination, server):
    destination.mkdir()
    (destination / "photo.jpg").touch()

    result = backup(configured, "--init")

    assert result.exit_code == ExitCode.FATAL
    assert "not empty" in " ".join(result.output.split())
    assert [path.name for path in destination.iterdir()] == ["photo.jpg"]


def test_init_with_a_dry_run_writes_nothing(configured, destination, server):
    result = backup(configured, "--init", "--dry-run")

    assert result.exit_code == ExitCode.OK, result.output
    assert not destination.exists()


def test_the_refusal_without_init_mentions_it(configured, server):
    result = backup(configured)

    assert result.exit_code == ExitCode.FATAL
    assert "backup --init" in " ".join(result.output.split())
