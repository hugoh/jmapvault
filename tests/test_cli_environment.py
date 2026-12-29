import tomllib

import pytest

from jmapvault.config import load_config
from jmapvault.exit_codes import ExitCode
from jmapvault.meta import ensure_meta
from tests.fake_jmap import BASE
from tests.test_cli import RAW_1, add_second_profile, configure, init_args, invoke


@pytest.fixture
def config_path(tmp_path):
    return tmp_path / "cfg" / "config.toml"


def write(config_path, text):
    config_path.parent.mkdir(exist_ok=True)
    config_path.write_text(text)


def set_environment(monkeypatch, destination, *, user="alice@example.com", server=BASE):
    monkeypatch.setenv("JMAPVAULT_USER", user)
    monkeypatch.setenv("JMAPVAULT_DESTINATION", str(destination))
    monkeypatch.setenv("JMAPVAULT_SERVER", server)
    monkeypatch.setenv("JMAPVAULT_PASSWORD", "pw")


def test_the_environment_supplies_what_the_file_leaves_out(
    config_path, destination, monkeypatch, server
):
    write(config_path, '[profiles.p]\ntypes = ["mail"]\n')
    set_environment(monkeypatch, destination)
    ensure_meta(destination, server=BASE, user="alice@example.com")
    server.add_email("A1", RAW_1)

    result = invoke(config_path, "backup", "--progress", "none")

    assert result.exit_code == ExitCode.OK, result.output
    assert len(list((destination / "^a1" / "mail" / "objects").rglob("*.eml"))) == 1


def test_the_environment_wins_over_the_file(config_path, destination, tmp_path, monkeypatch):
    configure(config_path, destination, monkeypatch)
    monkeypatch.setenv("JMAPVAULT_DESTINATION", str(tmp_path / "elsewhere"))

    result = invoke(config_path, "backup")

    assert result.exit_code == ExitCode.FATAL
    assert "elsewhere" in "".join(result.output.split())


def test_an_empty_variable_counts_as_unset(config_path, destination, monkeypatch, server):
    configure(config_path, destination, monkeypatch)
    for name in ("JMAPVAULT_USER", "JMAPVAULT_DESTINATION", "JMAPVAULT_SERVER"):
        monkeypatch.setenv(name, "")

    result = invoke(config_path, "backup", "--progress", "none")

    assert result.exit_code == ExitCode.OK, result.output


def test_the_environment_applies_to_the_chosen_profile_only(
    config_path, destination, tmp_path, monkeypatch, server
):
    configure(config_path, destination, monkeypatch)
    add_second_profile(config_path, tmp_path)
    monkeypatch.setenv("JMAPVAULT_USER", "alice@example.com")
    monkeypatch.setenv("JMAPVAULT_DESTINATION", str(destination))

    result = invoke(config_path, "--profile", "b", "backup", "--progress", "none")

    assert result.exit_code == ExitCode.OK, result.output
    assert (destination / ".jmapvault" / "state.db").exists()


def test_all_profiles_ignores_the_environment_when_there_are_several(
    config_path, destination, tmp_path, monkeypatch, server
):
    configure(config_path, destination, monkeypatch)
    add_second_profile(config_path, tmp_path)
    monkeypatch.setenv("JMAPVAULT_DESTINATION", str(tmp_path / "elsewhere"))

    result = invoke(config_path, "backup", "--all-profiles", "--progress", "none")

    assert "JMAPVAULT_DESTINATION" in result.output
    assert (destination / ".jmapvault" / "state.db").exists()
    assert not (tmp_path / "elsewhere").exists()


def test_init_and_auth_set_do_not_save_the_environment(
    config_path, destination, tmp_path, monkeypatch
):
    invoke(config_path, "--profile", "p", *init_args(destination))
    set_environment(monkeypatch, tmp_path / "elsewhere", user="eve@example.com")

    updated = invoke(config_path, "--profile", "p", "init", "--password-command", "echo pw")
    stored = invoke(config_path, "auth", "set", "--stdin", input="s3cret\n")

    assert (updated.exit_code, stored.exit_code) == (ExitCode.OK, ExitCode.OK)
    saved = tomllib.loads(config_path.read_text())["profiles"]["p"]
    assert saved["user"] == "alice@example.com"
    assert saved["destination"] == str(destination)
    assert not (tmp_path / "elsewhere").exists()


def test_loading_the_file_alone_ignores_the_environment(config_path, destination, monkeypatch):
    invoke(config_path, "--profile", "p", *init_args(destination))
    set_environment(monkeypatch, "/elsewhere")

    assert load_config(config_path).profiles["p"].destination == destination
