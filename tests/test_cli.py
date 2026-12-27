import base64
import json
import shutil
import sqlite3
import tomllib

import httpx
import keyring
import pytest
import respx
from typer.testing import CliRunner

from jmapvault.cli import app
from jmapvault.config import load_config, save_config
from jmapvault.exit_codes import ExitCode
from jmapvault.lock import run_lock
from jmapvault.state import MIGRATIONS, StateDB, state_db_path
from tests.fake_jmap import FakeJMAPServer

runner = CliRunner()

SESSION = {
    "capabilities": {"urn:ietf:params:jmap:core": {}, "urn:ietf:params:jmap:mail": {}},
    "accounts": {
        "A1": {
            "name": "alice@example.com",
            "isPersonal": True,
            "isReadOnly": False,
            "accountCapabilities": {"urn:ietf:params:jmap:mail": {}},
        },
        "A2": {
            "name": "shared@example.com",
            "isPersonal": False,
            "isReadOnly": True,
            "accountCapabilities": {"urn:ietf:params:jmap:mail": {}},
        },
    },
    "primaryAccounts": {"urn:ietf:params:jmap:mail": "A1"},
    "username": "alice@example.com",
    "apiUrl": "https://mail.example.com/jmap/api",
    "downloadUrl": "https://mail.example.com/jmap/download/{accountId}/{blobId}/{name}",
    "uploadUrl": "https://mail.example.com/jmap/upload/{accountId}",
    "eventSourceUrl": "https://mail.example.com/jmap/events",
    "state": "s1",
}


def invoke(config_path, *args, **kwargs):
    return runner.invoke(app, ["--config", str(config_path), *args], **kwargs)


@pytest.fixture
def config_path(tmp_path):
    return tmp_path / "cfg" / "config.toml"


@pytest.fixture
def destination(tmp_path):
    return tmp_path / "backup"


def init_args(destination, *extra):
    return [
        "init",
        "--server",
        "https://mail.example.com",
        "--user",
        "alice@example.com",
        "--destination",
        str(destination),
        *extra,
    ]


def test_init_writes_config_and_meta(config_path, destination):
    result = invoke(config_path, "--profile", "personal", *init_args(destination))

    assert result.exit_code == ExitCode.OK, result.output
    profile = tomllib.loads(config_path.read_text())["profiles"]["personal"]
    assert profile["user"] == "alice@example.com"
    assert profile["server"] == "https://mail.example.com"
    assert profile["destination"] == str(destination)
    meta = tomllib.loads((destination / ".jmapvault" / "meta.toml").read_text())
    assert meta["user"] == "alice@example.com"
    assert meta["format_version"] == 1


def test_init_uses_config_env_var(monkeypatch, config_path, destination):
    monkeypatch.setenv("JMAPVAULT_CONFIG", str(config_path))

    result = runner.invoke(app, ["--profile", "p", *init_args(destination)])

    assert result.exit_code == ExitCode.OK, result.output
    assert config_path.exists()


def test_init_updates_an_existing_profile_and_keeps_other_fields(config_path, destination):
    invoke(
        config_path,
        "--profile",
        "p",
        *init_args(destination, "--password-command", "echo one"),
    )

    result = invoke(config_path, "--profile", "p", "init", "--password-command", "echo two")

    assert result.exit_code == ExitCode.OK, result.output
    profile = tomllib.loads(config_path.read_text())["profiles"]["p"]
    assert profile["password_command"] == "echo two"
    assert profile["user"] == "alice@example.com"


def test_init_keeps_other_profiles(config_path, tmp_path, destination):
    invoke(config_path, "--profile", "a", *init_args(destination))
    other = tmp_path / "other"

    invoke(
        config_path,
        "--profile",
        "b",
        "init",
        "--user",
        "bob@example.com",
        "--destination",
        str(other),
    )

    assert set(tomllib.loads(config_path.read_text())["profiles"]) == {"a", "b"}


def test_init_stores_secret_in_keyring(config_path, destination, fake_keyring):
    result = invoke(
        config_path,
        "--profile",
        "p",
        *init_args(destination, "--store-in-keyring"),
        input="s3cret\ns3cret\n",
    )

    assert result.exit_code == ExitCode.OK, result.output
    assert fake_keyring.get_password("jmapvault", "alice@example.com@mail.example.com") == "s3cret"
    assert "s3cret" not in result.output
    assert "s3cret" not in config_path.read_text()
    profile = tomllib.loads(config_path.read_text())["profiles"]["p"]
    assert profile["credential"] == "keyring"


def test_init_refuses_meta_of_a_different_user(config_path, destination):
    invoke(config_path, "--profile", "p", *init_args(destination))
    other_config = config_path.parent / "other.toml"

    result = invoke(
        other_config,
        "--profile",
        "q",
        "init",
        "--server",
        "https://mail.example.com",
        "--user",
        "mallory@example.com",
        "--destination",
        str(destination),
    )

    assert result.exit_code == ExitCode.FATAL
    assert "different" in result.output
    assert not other_config.exists()


def test_init_rejects_invalid_values(config_path, destination):
    result = invoke(config_path, "--profile", "p", *init_args(destination, "--auth", "kerberos"))

    assert result.exit_code != ExitCode.OK


@respx.mock
def test_auth_test_prints_username_and_accounts(config_path, destination, monkeypatch):
    invoke(config_path, "--profile", "p", *init_args(destination))
    monkeypatch.setenv("JMAPVAULT_PASSWORD", "pw")
    route = respx.get("https://mail.example.com/.well-known/jmap").mock(
        return_value=httpx.Response(200, json=SESSION)
    )

    result = invoke(config_path, "auth", "test")

    assert result.exit_code == ExitCode.OK, result.output
    assert "alice@example.com" in result.output
    assert "A1" in result.output
    assert "A2" in result.output
    assert "shared@example.com" in result.output
    assert route.calls.last.request.headers["Authorization"].startswith("Basic ")
    assert "pw" not in result.output


@respx.mock
def test_auth_test_with_bad_credentials_exits_2(config_path, destination, monkeypatch):
    invoke(config_path, "--profile", "p", *init_args(destination))
    monkeypatch.setenv("JMAPVAULT_PASSWORD", "wrong")
    respx.get("https://mail.example.com/.well-known/jmap").mock(
        return_value=httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="x"'})
    )

    result = invoke(config_path, "auth", "test")

    assert result.exit_code == ExitCode.FATAL
    assert "wrong" not in result.output


@respx.mock
def test_auth_test_connection_failure_exits_2(config_path, destination, monkeypatch):
    invoke(config_path, "--profile", "p", *init_args(destination))
    monkeypatch.setenv("JMAPVAULT_PASSWORD", "pw")
    respx.get("https://mail.example.com/.well-known/jmap").mock(
        side_effect=httpx.ConnectError("boom")
    )

    result = invoke(config_path, "auth", "test")

    assert result.exit_code == ExitCode.FATAL


def test_auth_test_without_credentials_exits_2(config_path, destination):
    invoke(config_path, "--profile", "p", *init_args(destination))

    result = invoke(config_path, "auth", "test")

    assert result.exit_code == ExitCode.FATAL
    assert "JMAPVAULT_PASSWORD" in result.output


def test_auth_test_without_config_exits_2(config_path):
    result = invoke(config_path, "auth", "test")

    assert result.exit_code == ExitCode.FATAL
    assert "init" in result.output


def test_auth_test_with_ambiguous_profiles_exits_2(config_path, tmp_path, destination):
    invoke(config_path, "--profile", "a", *init_args(destination))
    invoke(
        config_path,
        "--profile",
        "b",
        "init",
        "--user",
        "b@example.com",
        "--destination",
        str(tmp_path / "b"),
    )

    result = invoke(config_path, "auth", "test")

    assert result.exit_code == ExitCode.FATAL
    assert "--profile" in result.output


def configure(config_path, destination, monkeypatch):
    invoke(config_path, "--profile", "p", *init_args(destination))
    monkeypatch.setenv("JMAPVAULT_PASSWORD", "pw")


@respx.mock
def test_discover_prints_capabilities_accounts_and_limits(config_path, destination, monkeypatch):
    configure(config_path, destination, monkeypatch)
    respx.get("https://mail.example.com/.well-known/jmap").mock(
        return_value=httpx.Response(
            200,
            json={
                **SESSION,
                "capabilities": {
                    "urn:ietf:params:jmap:core": {},
                    "urn:ietf:params:jmap:mail": {},
                    "urn:ietf:params:jmap:calendars": {},
                    "urn:example:mystery": {},
                },
            },
        )
    )

    result = invoke(config_path, "discover")

    assert result.exit_code == ExitCode.OK, result.output
    assert "urn:ietf:params:jmap:mail" in result.output
    assert "supported-beta" in result.output
    assert "urn:example:mystery" in result.output
    assert "not-supported" in result.output
    assert "shared@example.com" in result.output
    assert "maxObjectsInGet" in result.output


@respx.mock
def test_discover_json(config_path, destination, monkeypatch):
    configure(config_path, destination, monkeypatch)
    respx.get("https://mail.example.com/.well-known/jmap").mock(
        return_value=httpx.Response(200, json=SESSION)
    )

    result = invoke(config_path, "discover", "--json")

    assert result.exit_code == ExitCode.OK, result.output
    report = json.loads(result.stdout)
    assert {c["urn"] for c in report["capabilities"]} >= {"urn:ietf:params:jmap:mail"}
    assert [a["id"] for a in report["accounts"]] == ["A1", "A2"]
    assert report["limits"]["max_objects_in_get"] == 500


@respx.mock
def test_discover_with_bad_credentials_exits_2(config_path, destination, monkeypatch):
    configure(config_path, destination, monkeypatch)
    respx.get("https://mail.example.com/.well-known/jmap").mock(
        return_value=httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="x"'})
    )

    result = invoke(config_path, "discover")

    assert result.exit_code == ExitCode.FATAL


@respx.mock
def test_discover_connection_failure_exits_2(config_path, destination, monkeypatch):
    configure(config_path, destination, monkeypatch)
    respx.get("https://mail.example.com/.well-known/jmap").mock(
        side_effect=httpx.ConnectError("boom")
    )

    result = invoke(config_path, "discover", "--json")

    assert result.exit_code == ExitCode.FATAL


def test_status_without_backup_reports_no_runs(config_path, destination):
    invoke(config_path, *init_args(destination))

    result = invoke(config_path, "status")

    assert result.exit_code == ExitCode.OK, result.output
    assert "No runs recorded yet." in result.output
    assert not state_db_path(destination).exists()


def test_status_shows_recorded_runs(config_path, destination):
    invoke(config_path, *init_args(destination))
    with StateDB(state_db_path(destination)) as db:
        run_id = db.begin_run(dry_run=False)
        db.finish_run(run_id, exit_code=0, stats={}, errors=[])

    result = invoke(config_path, "status")

    assert result.exit_code == ExitCode.OK, result.output
    assert "No runs recorded yet." not in result.output


RAW_1 = b"Subject: one\r\n\r\nfirst\r\n"
RAW_2 = b"Subject: two\r\n\r\nsecond\r\n"


@pytest.fixture
def server():
    fake = FakeJMAPServer()
    with respx.mock:
        fake.install()
        yield fake


@pytest.fixture
def configured(config_path, destination, monkeypatch):
    configure(config_path, destination, monkeypatch)
    return config_path


def test_backup_downloads_mail_and_prints_a_summary(configured, destination, server):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_2)

    result = invoke(configured, "backup")

    assert result.exit_code == ExitCode.OK, result.output
    assert "A1" in result.output
    assert "mail" in result.output
    assert len(list((destination / "^a1" / "mail" / "objects").rglob("*.eml"))) == 2
    with StateDB(state_db_path(destination)) as db:
        assert db.get_sync_state("A1", "Email") is not None


def test_backup_dry_run_prints_the_plan_and_writes_nothing(configured, destination, server):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_2)
    before = sorted(p.relative_to(destination) for p in destination.rglob("*"))

    result = invoke(configured, "backup", "--dry-run")

    assert result.exit_code == ExitCode.OK, result.output
    assert "A1 mail: 2 new" in result.stdout
    assert "A1 mail: 2 new" not in result.stderr
    assert sorted(p.relative_to(destination) for p in destination.rglob("*")) == before
    assert server.downloads == []


@pytest.mark.parametrize("prompted", [True, False])
def test_init_saves_a_relative_destination_as_absolute(
    config_path, tmp_path, monkeypatch, prompted
):
    monkeypatch.chdir(tmp_path)
    option, answer = ([], "rel\n") if prompted else (["--destination", "rel"], None)

    result = invoke(config_path, "init", "--user", "a@b.c", *option, input=answer)

    assert result.exit_code == ExitCode.OK, result.output
    saved = tomllib.loads(config_path.read_text())["profiles"]["default"]
    assert saved["destination"] == str(tmp_path / "rel")


def test_backup_reports_item_errors_with_exit_1(configured, server):
    server.add_email("A1", RAW_1)
    bad = server.add_email("A1", RAW_2)
    server.failing_blobs = {bad.blob_id}

    result = invoke(configured, "backup")

    assert result.exit_code == ExitCode.PARTIAL, result.output
    assert bad.id in result.output


def test_backup_only_filters_types(configured, server):
    server.add_email("A1", RAW_1)

    result = invoke(configured, "backup", "--only", "contacts")

    assert result.exit_code == ExitCode.OK, result.output
    assert server.downloads == []


def test_backup_only_rejects_unknown_types(configured, server):
    result = invoke(configured, "backup", "--only", "mail,bogus")

    assert result.exit_code == ExitCode.FATAL
    assert "bogus" in result.output


@pytest.mark.parametrize("value", ["", " , "])
def test_backup_only_rejects_an_empty_selection(configured, server, value):
    result = invoke(configured, "backup", "--only", value)

    assert result.exit_code == ExitCode.FATAL
    assert "no data type" in result.output


@pytest.mark.parametrize("extra", [[], ["--all-profiles"]])
def test_backup_only_rejects_types_no_profile_has(configured, server, extra):
    config = load_config(configured)
    config.profiles["p"].types = ["mail"]
    save_config(config, configured)

    result = invoke(configured, "backup", "--only", "mail,contacts", *extra)

    assert result.exit_code == ExitCode.FATAL
    assert "contacts not in the configured types" in result.output
    assert server.downloads == []


def test_backup_repair_restores_a_file_verify_reports(configured, destination, server):
    server.add_email("A1", RAW_1)
    invoke(configured, "backup")
    lost = next((destination / "^a1" / "mail" / "objects").rglob("*.eml"))
    lost.unlink()

    assert "backup --repair" in invoke(configured, "verify").output
    assert invoke(configured, "backup").exit_code == ExitCode.OK
    assert not lost.exists()
    assert invoke(configured, "backup", "--repair").exit_code == ExitCode.OK
    assert lost.exists()


def test_backup_concurrency_override(configured, server):
    server.add_email("A1", RAW_1)

    result = invoke(configured, "backup", "--concurrency", "1")

    assert result.exit_code == ExitCode.OK, result.output
    assert server.downloads == ["b1"]


def test_backup_with_lock_held_exits_2(configured, destination, server):
    with run_lock(destination):
        result = invoke(configured, "backup")

    assert result.exit_code == ExitCode.FATAL
    assert "lock" in result.output


def test_backup_with_bad_credentials_exits_2(configured):
    with respx.mock:
        respx.get("https://mail.example.com/.well-known/jmap").mock(
            return_value=httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="x"'})
        )

        result = invoke(configured, "backup")

    assert result.exit_code == ExitCode.FATAL


def test_backup_connection_failure_exits_2(configured):
    with respx.mock:
        respx.get("https://mail.example.com/.well-known/jmap").mock(
            side_effect=httpx.ConnectError("boom")
        )

        result = invoke(configured, "backup")

    assert result.exit_code == ExitCode.FATAL


def test_backup_json_logs_record_item_errors_on_stderr(configured, server):
    server.add_email("A1", RAW_1)
    bad = server.add_email("A1", RAW_2)
    server.failing_blobs = {bad.blob_id}

    result = invoke(configured, "--log-format", "json", "backup", "--progress", "log")

    assert result.exit_code == ExitCode.PARTIAL, result.output
    records = [
        json.loads(line) for line in result.output.splitlines() if line.startswith('{"timestamp"')
    ]
    warning = next(record for record in records if record["level"] == "WARNING")
    assert (warning["account"], warning["data_type"], warning["item_id"]) == (
        "A1",
        "mail",
        bad.id,
    )


def test_backup_prints_run_report_path_and_human_bytes(configured, server):
    server.add_email("A1", RAW_1)

    result = invoke(configured, "backup", "--progress", "none")

    assert result.exit_code == ExitCode.OK, result.output
    assert "Run report:" in result.output
    assert "runs" in result.output
    assert " B" in result.output


def test_backup_rejects_unknown_progress_mode(configured, server):
    result = invoke(configured, "backup", "--progress", "fancy")

    assert result.exit_code == 2


def test_auth_set_stores_prompted_secret_in_keyring(config_path, destination, fake_keyring):
    invoke(config_path, "--profile", "p", *init_args(destination))

    result = invoke(config_path, "--profile", "p", "auth", "set", input="s3cret\ns3cret\n")

    assert result.exit_code == ExitCode.OK, result.output
    assert fake_keyring.get_password("jmapvault", "alice@example.com@mail.example.com") == "s3cret"
    assert "s3cret" not in result.output
    profile = tomllib.loads(config_path.read_text())["profiles"]["p"]
    assert profile["credential"] == "keyring"


def test_auth_set_rejects_mismatched_confirmation(config_path, destination, fake_keyring):
    invoke(config_path, "--profile", "p", *init_args(destination))

    result = invoke(config_path, "--profile", "p", "auth", "set", input="a\nb\na\nb\na\nb\n")

    assert result.exit_code != ExitCode.OK
    assert fake_keyring.get_password("jmapvault", "alice@example.com@mail.example.com") is None


def test_auth_set_stdin_reads_the_secret_without_prompting(config_path, destination, fake_keyring):
    invoke(config_path, "--profile", "p", *init_args(destination))

    result = invoke(config_path, "--profile", "p", "auth", "set", "--stdin", input="piped\n")

    assert result.exit_code == ExitCode.OK, result.output
    assert fake_keyring.get_password("jmapvault", "alice@example.com@mail.example.com") == "piped"
    assert "piped" not in result.output
    assert "Secret:" not in result.output


def test_auth_set_stdin_rejects_empty_input(config_path, destination, fake_keyring):
    invoke(config_path, "--profile", "p", *init_args(destination))

    result = invoke(config_path, "--profile", "p", "auth", "set", "--stdin", input="\n")

    assert result.exit_code == ExitCode.FATAL
    assert fake_keyring.get_password("jmapvault", "alice@example.com@mail.example.com") is None


def test_auth_set_keeps_other_profile_fields(config_path, destination):
    invoke(config_path, "--profile", "p", *init_args(destination, "--password-command", "echo x"))

    invoke(config_path, "--profile", "p", "auth", "set", "--stdin", input="pw\n")

    profile = tomllib.loads(config_path.read_text())["profiles"]["p"]
    assert profile["password_command"] == "echo x"
    assert profile["credential"] == "keyring"


def test_auth_set_reports_an_unwritable_config(config_path, destination, monkeypatch):
    invoke(config_path, "--profile", "p", *init_args(destination))

    def refuse(*args):
        raise PermissionError(13, "Permission denied", str(config_path))

    monkeypatch.setattr("jmapvault.cli.save_config", refuse)
    result = invoke(config_path, "--profile", "p", "auth", "set", "--stdin", input="pw\n")

    assert result.exit_code == ExitCode.FATAL
    assert "Permission denied" in result.output


def test_auth_set_unknown_profile_exits_2(config_path, destination):
    invoke(config_path, "--profile", "p", *init_args(destination))

    result = invoke(config_path, "--profile", "nope", "auth", "set", "--stdin", input="pw\n")

    assert result.exit_code == ExitCode.FATAL


def add_second_profile(config_path, tmp_path, name="b", user="bob@example.com"):
    # --all-profiles ignores JMAPVAULT_PASSWORD, so both logins need a stored secret.
    for login in ("alice@example.com", user):
        keyring.set_password("jmapvault", f"{login}@mail.example.com", f"pw-{login}")
    return invoke(
        config_path,
        "--profile",
        name,
        "init",
        "--server",
        "https://mail.example.com",
        "--user",
        user,
        "--destination",
        str(tmp_path / f"backup-{name}"),
    )


def test_backup_all_profiles_runs_each_in_name_order(configured, tmp_path, destination, server):
    add_second_profile(configured, tmp_path)
    server.add_email("A1", RAW_1)

    result = invoke(configured, "backup", "--all-profiles", "--progress", "none")

    assert result.exit_code == ExitCode.OK, result.output
    assert "Profile b" in result.output
    assert "Profile p" in result.output
    assert len(list((destination / "^a1" / "mail" / "objects").rglob("*.eml"))) == 1
    assert len(list((tmp_path / "backup-b" / "^a1" / "mail" / "objects").rglob("*.eml"))) == 1
    assert state_db_path(destination).exists()
    assert state_db_path(tmp_path / "backup-b").exists()


def test_backup_all_profiles_sends_each_server_only_its_own_secret(
    configured, tmp_path, server, monkeypatch
):
    add_second_profile(configured, tmp_path)
    monkeypatch.setenv("JMAPVAULT_PASSWORD", "from-env")

    result = invoke(configured, "backup", "--all-profiles", "--progress", "none")

    assert result.exit_code == ExitCode.OK, result.output
    sent = {
        base64.b64decode(call.request.headers["Authorization"].split()[1]).decode()
        for call in respx.calls
    }
    assert sent == {
        "alice@example.com:pw-alice@example.com",
        "bob@example.com:pw-bob@example.com",
    }
    assert "JMAPVAULT_PASSWORD and JMAPVAULT_TOKEN are ignored" in " ".join(result.output.split())


def test_backup_all_profiles_uses_the_environment_for_a_single_profile(configured, server):
    result = invoke(configured, "backup", "--all-profiles", "--progress", "none")

    assert result.exit_code == ExitCode.OK, result.output


def test_backup_all_profiles_is_sorted_by_name(configured, tmp_path, server):
    add_second_profile(configured, tmp_path, name="a")

    result = invoke(configured, "backup", "--all-profiles", "--progress", "none")

    assert result.output.index("Profile a") < result.output.index("Profile p")


def test_backup_all_profiles_fatal_in_one_does_not_stop_others(
    configured, tmp_path, destination, server
):
    add_second_profile(configured, tmp_path, name="a")
    server.add_email("A1", RAW_1)
    with run_lock(tmp_path / "backup-a"):
        result = invoke(configured, "backup", "--all-profiles", "--progress", "none")

    assert result.exit_code == ExitCode.FATAL
    assert "lock" in result.output
    assert len(list((destination / "^a1" / "mail" / "objects").rglob("*.eml"))) == 1


def test_backup_all_profiles_newer_state_db_does_not_stop_others(
    configured, tmp_path, destination, server
):
    add_second_profile(configured, tmp_path, name="a")
    server.add_email("A1", RAW_1)
    newer = state_db_path(tmp_path / "backup-a")
    newer.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(newer)
    connection.execute("PRAGMA user_version = 99")
    connection.close()

    result = invoke(configured, "backup", "--all-profiles", "--progress", "none")

    assert result.exit_code == ExitCode.FATAL
    assert "upgrade jmapvault" in result.output
    assert len(list((destination / "^a1" / "mail" / "objects").rglob("*.eml"))) == 1


@pytest.mark.parametrize(
    "command",
    [
        ["status"],
        ["verify"],
        ["backup", "--dry-run"],
        ["export", "contacts", "--output", "unused"],
    ],
)
def test_newer_state_db_is_refused(configured, destination, server, command):
    with StateDB(state_db_path(destination)):
        pass
    connection = sqlite3.connect(state_db_path(destination))
    connection.execute("PRAGMA user_version = 99")
    connection.close()

    result = invoke(configured, *command)

    assert result.exit_code == ExitCode.FATAL
    assert isinstance(result.exception, SystemExit)
    assert "upgrade jmapvault" in result.output


def test_backup_all_profiles_exit_code_is_the_maximum(configured, tmp_path, server):
    add_second_profile(configured, tmp_path, name="a")
    bad = server.add_email("A1", RAW_1)
    server.failing_blobs = {bad.blob_id}

    result = invoke(configured, "backup", "--all-profiles", "--progress", "none")

    assert result.exit_code == ExitCode.PARTIAL, result.output


def test_backup_all_profiles_conflicts_with_profile(configured, server):
    result = invoke(configured, "--profile", "p", "backup", "--all-profiles")

    assert result.exit_code == ExitCode.FATAL
    assert "--profile" in result.output


def test_backup_all_profiles_without_profiles_exits_2(config_path):
    result = invoke(config_path, "backup", "--all-profiles")

    assert result.exit_code == ExitCode.FATAL


def test_unwritable_destination_exits_2_without_traceback(configured, server, monkeypatch):
    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied", "/backup")

    monkeypatch.setattr("jmapvault.cli.check_meta", refuse)

    result = invoke(configured, "backup", "--progress", "none")

    assert result.exit_code == ExitCode.FATAL
    assert "error:" in result.output
    assert "Permission denied" in result.output
    assert "Traceback" not in result.output


def test_sqlite_error_exits_2_without_traceback(configured, server, monkeypatch):
    async def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr("jmapvault.cli.run_backup", broken)

    result = invoke(configured, "backup", "--progress", "none")

    assert result.exit_code == ExitCode.FATAL
    assert "database or disk is full" in result.output
    assert "Traceback" not in result.output


def test_all_profiles_continues_after_an_os_error(configured, tmp_path, destination, server):
    add_second_profile(configured, tmp_path, name="a")
    server.add_email("A1", RAW_1)
    shutil.rmtree(tmp_path / "backup-a" / ".jmapvault")
    (tmp_path / "backup-a" / ".jmapvault").write_text("not a directory")

    result = invoke(configured, "backup", "--all-profiles", "--progress", "none")

    assert result.exit_code == ExitCode.FATAL
    assert "error:" in result.output
    assert len(list((destination / "^a1" / "mail" / "objects").rglob("*.eml"))) == 1


def test_backup_with_a_rejected_credential_exits_2_with_the_hint(configured, destination, server):
    server.add_email("A1", RAW_1)
    server.unauthorized_blobs = {"b1"}

    result = invoke(configured, "backup", "--progress", "none")

    assert result.exit_code == ExitCode.FATAL
    assert "jmapvault auth" in result.output
    assert not list(destination.rglob(".dl-*"))


def test_mailboxes_lists_what_is_backed_up(config_path, destination, monkeypatch, server):
    configure(config_path, destination, monkeypatch)
    text = config_path.read_text()
    config_path.write_text(
        text + '\n[profiles.p.mail]\nexclude_mailboxes = ["Archive", "Nope"]\n'
        'exclude_roles = ["junk"]\n'
    )
    server.add_mailbox("A1", "spam", "Spam", role="junk")
    server.add_email("A1", b"x", mailboxes=["inbox", "archive"])

    result = invoke(config_path, "mailboxes", "--json")

    assert result.exit_code == ExitCode.OK, result.output
    report = json.loads(result.stdout)
    [section] = report["types"]
    assert section["data_type"] == "mail"
    [account] = section["accounts"]
    rows = {row["path"]: row for row in account["containers"]}
    assert rows["Inbox"]["backed_up"] is True
    assert rows["Inbox"]["total"] == 1
    assert rows["Archive"]["excluded_by"] == "pattern 'Archive'"
    assert rows["Spam"]["excluded_by"] == "role junk"
    assert account["unused_rules"] == ["pattern 'Nope'"]

    text_result = invoke(config_path, "mailboxes")

    assert text_result.exit_code == ExitCode.OK, text_result.output
    assert "pattern 'Nope' matches nothing" in text_result.output
    assert "still backed up" in text_result.output


def test_containers_lists_every_excludable_type(config_path, destination, monkeypatch, pim):
    configure(config_path, destination, monkeypatch)
    config_path.write_text(
        config_path.read_text()
        + '\n[profiles.p.contacts]\nexclude_address_books = ["Work"]\n'
        + '\n[profiles.p.calendars]\nexclude_calendars = ["cal2"]\n'
    )
    pim.add_address_book("A1", "ab1", "Personal")
    pim.add_address_book("A1", "ab2", "Work")
    pim.add_calendar("A1", "cal1", "Home")
    pim.add_calendar("A1", "cal2", "Holidays")

    result = invoke(config_path, "containers", "--json")

    assert result.exit_code == ExitCode.OK, result.output
    sections = {s["data_type"]: s for s in json.loads(result.stdout)["types"]}
    assert list(sections) == ["mail", "contacts", "calendars"]

    def excluded(data_type):
        [account] = sections[data_type]["accounts"]
        return {row["path"] for row in account["containers"] if not row["backed_up"]}

    assert excluded("mail") == set()
    assert excluded("contacts") == {"Work"}
    assert excluded("calendars") == {"Holidays"}

    text = invoke(config_path, "containers", "--type", "contacts")
    assert text.exit_code == ExitCode.OK, text.output
    assert "Address books" in text.output
    assert "Mailboxes" not in text.output


def test_containers_refuses_a_type_the_profile_does_not_back_up(
    config_path, destination, monkeypatch, pim
):
    configure(config_path, destination, monkeypatch)
    config_path.write_text(
        config_path.read_text().replace("[profiles.p]", '[profiles.p]\ntypes = ["mail"]')
    )

    result = invoke(config_path, "containers", "--type", "calendars")

    assert result.exit_code == ExitCode.FATAL
    assert "calendars not in the profile's types" in result.output


@pytest.mark.parametrize("command", [["auth", "set"], ["init", "--store-in-keyring"]])
@pytest.mark.parametrize("shadowed", [True, False])
def test_storing_a_secret_warns_when_password_command_wins(
    config_path, destination, command, shadowed
):
    extra = ["--password-command", "echo x"] if shadowed else []
    invoke(config_path, "--profile", "p", *init_args(destination, *extra))

    result = invoke(config_path, "--profile", "p", *command, input="pw\npw\n")

    assert result.exit_code == ExitCode.OK, result.output
    assert ("password_command takes precedence" in result.stderr) is shadowed


def test_status_does_not_change_the_state_database(config_path, destination):
    invoke(config_path, *init_args(destination))
    path = state_db_path(destination)
    connection = sqlite3.connect(path)
    MIGRATIONS[0](connection)
    connection.execute("PRAGMA user_version = 1")
    connection.commit()
    connection.close()
    before = path.read_bytes()

    result = invoke(config_path, "status")

    assert result.exit_code == ExitCode.OK, result.output
    assert path.read_bytes() == before


def test_status_during_a_run_sees_uncheckpointed_writes(config_path, destination):
    invoke(config_path, *init_args(destination))
    with StateDB(state_db_path(destination)) as db:
        db.set_sync_state("acct1", "Email", "state-xyz")

        result = invoke(config_path, "status")

    assert result.exit_code == ExitCode.OK, result.output
    assert "state-xyz" in result.output


def test_backup_refuses_a_destination_that_is_not_there_until_init(configured, destination, server):
    shutil.rmtree(destination)
    destination.mkdir()  # an empty mount point
    config = configured.read_text()

    result = invoke(configured, "backup", "--progress", "none")

    assert result.exit_code == ExitCode.FATAL
    assert "mounted" in " ".join(result.output.split())
    assert list(destination.iterdir()) == []

    assert invoke(configured, "--profile", "p", "init").exit_code == ExitCode.OK
    assert configured.read_text() == config
    assert invoke(configured, "backup", "--progress", "none").exit_code == ExitCode.OK
