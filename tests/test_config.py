from pathlib import Path

import pytest
from pydantic import ValidationError

from jmapvault.config import (
    Config,
    ProfileConfig,
    default_config_path,
    load_config,
    save_config,
    select_profile,
)
from jmapvault.errors import ConfigError

MINIMAL = """
[profiles.personal]
user = "alice@example.com"
destination = "/srv/backup/alice"
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_minimal_profile_gets_design_defaults(tmp_path):
    profile = load_config(write(tmp_path, MINIMAL)).profiles["personal"]

    assert profile.server is None
    assert profile.auth == "basic"
    assert profile.password_command is None
    assert profile.destination == Path("/srv/backup/alice")
    assert profile.types == ["mail", "contacts", "calendars", "sieve", "settings"]
    assert profile.accounts == "primary"
    assert profile.allow_delete is False
    assert profile.delete_grace_days == 30
    assert profile.concurrency == 8
    assert profile.mail.compress == "none"
    assert profile.mail.exports == []
    assert profile.contacts.exports == ["vcard"]
    assert profile.calendars.exports == ["ics"]


def test_full_profile_is_parsed(tmp_path):
    text = """
[profiles.work]
server = "https://mail.example.com"
user = "bob@example.com"
auth = "bearer"
credential = "keyring"
destination = "/data/work"
types = ["mail"]
accounts = ["a1", "a2"]
allow_delete = true
delete_grace_days = 7
concurrency = 2

[profiles.work.mail]
compress = "zstd"
"""
    profile = load_config(write(tmp_path, text)).profiles["work"]

    assert profile.auth == "bearer"
    assert profile.credential == "keyring"
    assert profile.types == ["mail"]
    assert profile.accounts == ["a1", "a2"]
    assert profile.allow_delete is True
    assert profile.mail.compress == "zstd"
    assert profile.mail.exports == []


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ('auth = "kerberos"', "auth"),
        ("concurrency = 0", "concurrency"),
        ('types = ["mail", "fax"]', "types"),
        ("surprise = 1", "surprise"),
        ('[profiles.personal.oauth]\nflow = "carrier-pigeon"', "flow"),
        ('[profiles.personal.oauth]\nclient_id = "x"', "oauth"),
        ('[profiles.personal.mail]\nexports = ["maildir"]', "not supported yet"),
    ],
)
def test_validation_errors_name_the_profile_and_field(tmp_path, snippet, expected):
    text = MINIMAL + snippet + "\n"

    with pytest.raises(ConfigError) as error:
        load_config(write(tmp_path, text))

    assert "personal" in str(error.value)
    assert expected in str(error.value)


def test_missing_required_field_is_reported(tmp_path):
    with pytest.raises(ConfigError, match="destination"):
        load_config(write(tmp_path, '[profiles.p]\nuser = "a@b.c"\n'))


def test_invalid_toml_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_config(write(tmp_path, "[profiles"))


def test_missing_file_suggests_init(tmp_path):
    with pytest.raises(ConfigError, match="init"):
        load_config(tmp_path / "nope.toml")


def test_default_path_honours_env_var(monkeypatch, tmp_path):
    monkeypatch.setenv("JMAPVAULT_CONFIG", str(tmp_path / "custom.toml"))

    assert default_config_path() == tmp_path / "custom.toml"


def test_default_path_without_env_var_ends_with_app_file():
    assert default_config_path().parts[-2:] == ("jmapvault", "config.toml")


def two_profiles(tmp_path) -> Config:
    return load_config(
        write(
            tmp_path,
            MINIMAL + '\n[profiles.other]\nuser = "c@d.e"\ndestination = "/x"\n',
        )
    )


def test_single_profile_is_selected_by_default(tmp_path):
    config = load_config(write(tmp_path, MINIMAL))

    name, profile = select_profile(config, None)

    assert name == "personal"
    assert profile.user == "alice@example.com"


def test_several_profiles_require_a_choice(tmp_path):
    with pytest.raises(ConfigError, match="--profile") as error:
        select_profile(two_profiles(tmp_path), None)

    assert "personal" in str(error.value)
    assert "other" in str(error.value)


def test_named_profile_is_selected(tmp_path):
    name, profile = select_profile(two_profiles(tmp_path), "other")

    assert (name, profile.user) == ("other", "c@d.e")


def test_unknown_profile_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="nope"):
        select_profile(two_profiles(tmp_path), "nope")


def test_empty_config_has_no_profile_to_select():
    with pytest.raises(ConfigError, match="no profiles"):
        select_profile(Config(), None)


def test_save_config_creates_private_file_atomically(tmp_path: Path):
    path = tmp_path / "sub" / "config.toml"
    save_config(load_config(write(tmp_path, MINIMAL)), path)

    assert path.stat().st_mode & 0o777 == 0o600
    assert load_config(path).profiles["personal"].user == "alice@example.com"
    assert [p.name for p in path.parent.iterdir()] == ["config.toml"]


def test_save_config_preserves_existing_mode(tmp_path: Path):
    path = write(tmp_path, MINIMAL)
    path.chmod(0o640)

    save_config(load_config(path), path)

    assert path.stat().st_mode & 0o777 == 0o640


def test_oauth2_profile_defaults(tmp_path):
    text = MINIMAL + 'auth = "oauth2"\n'

    profile = load_config(write(tmp_path, text)).profiles["personal"]

    assert profile.auth == "oauth2"
    assert profile.oauth.client_id is None
    assert profile.oauth.issuer is None
    assert profile.oauth.scopes == []
    assert profile.oauth.flow == "device"


def test_oauth2_profile_reads_oauth_section(tmp_path):
    text = (
        MINIMAL
        + 'auth = "oauth2"\n[profiles.personal.oauth]\n'
        + 'client_id = "cid"\nissuer = "https://auth.example.com"\n'
        + 'scopes = ["a", "b"]\nflow = "browser"\n'
    )

    oauth = load_config(write(tmp_path, text)).profiles["personal"].oauth

    assert (oauth.client_id, oauth.issuer) == ("cid", "https://auth.example.com")
    assert oauth.scopes == ["a", "b"]
    assert oauth.flow == "browser"


def test_destination_expands_the_home_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    profile = ProfileConfig.model_validate({"user": "a@b.c", "destination": "~/backup"})

    assert profile.destination == tmp_path / "backup"


def test_destination_with_an_unknown_home_is_rejected():
    with pytest.raises(ValidationError, match="cannot expand"):
        ProfileConfig.model_validate({"user": "a@b.c", "destination": "~no-such-user-x/backup"})


COMMENTED = """\
# my backups
[profiles.home]
user = "a@b.c"  # login
destination = "~/backup"

# keep this small
[profiles.home.mail]
exclude_mailboxes = ["Archive"]  # old stuff

[profiles.work]
user = "w@b.c"
destination = "/srv/work"
"""


def test_save_config_keeps_comments_and_untouched_values(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(COMMENTED)
    config = load_config(path)

    save_config(config, path)
    assert path.read_text() == COMMENTED

    config.profiles["home"] = config.profiles["home"].model_copy(update={"credential": "keyring"})
    config.profiles["work"].concurrency = 2
    config.profiles["new"] = ProfileConfig.model_validate(
        {"user": "n@b.c", "destination": "/srv/new", "mail": {"compress": "zstd"}}
    )
    save_config(config, path)

    text = path.read_text()
    for line in COMMENTED.splitlines():
        assert line in text
    saved = load_config(path)
    assert saved.model_dump(exclude_unset=True) == config.model_dump(exclude_unset=True)


@pytest.mark.parametrize("text", ["", "# nothing yet\n", "[profiles]\n"])
def test_save_config_adds_a_profile_to_a_file_without_any(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    profile = ProfileConfig.model_validate({"user": "n@b.c", "destination": "/srv/new"})

    save_config(Config(profiles={"new": profile}), path)

    assert path.read_text().startswith(text)
    assert load_config(path).profiles["new"].user == "n@b.c"


@pytest.mark.parametrize(
    "text",
    [
        'profiles.home = {user = "a@b.c", destination = "/x"}\n',
        '[profiles]\nhome.user = "a@b.c"\nhome.destination = "/x"\n',
        '[profiles.home.mail]\ncompress = "none"\n[profiles.home]\nuser = "a@b.c"\n'
        'destination = "/x"\n',
    ],
)
def test_save_config_handles_other_toml_layouts(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    config = load_config(path)
    config.profiles["home"].concurrency = 3

    save_config(config, path)

    assert load_config(path) == config
