import httpx
import pytest
from jmap.auth import BasicAuth, BearerAuth
from keyring.errors import KeyringLocked

from jmapvault.config import ProfileConfig
from jmapvault.credentials import build_auth, resolve_secret, store_secret
from jmapvault.errors import CredentialError


def make_profile(**overrides) -> ProfileConfig:
    values = {"user": "alice@example.com", "destination": "/tmp/x", **overrides}
    return ProfileConfig.model_validate(values)


def header_of(auth: httpx.Auth) -> str:
    request = httpx.Request("GET", "https://example.com")
    next(auth.auth_flow(request))
    return request.headers["Authorization"]


def test_env_var_wins_over_everything(monkeypatch, fake_keyring):
    monkeypatch.setenv("JMAPVAULT_PASSWORD", "from-env")
    fake_keyring.set_password("jmapvault", "alice@example.com", "from-keyring")
    profile = make_profile(password_command="echo from-command")

    assert resolve_secret(profile) == "from-env"


def test_bearer_profiles_read_the_token_variable(monkeypatch):
    monkeypatch.setenv("JMAPVAULT_PASSWORD", "wrong")
    monkeypatch.setenv("JMAPVAULT_TOKEN", "tok")

    assert resolve_secret(make_profile(auth="bearer")) == "tok"


def test_password_command_beats_keyring(fake_keyring):
    fake_keyring.set_password("jmapvault", "alice@example.com", "from-keyring")

    assert resolve_secret(make_profile(password_command="echo secret")) == "secret"


def test_password_command_is_split_without_a_shell():
    profile = make_profile(password_command="echo 'two words' $HOME")

    assert resolve_secret(profile) == "two words $HOME"


def test_password_command_failure_is_a_clear_error():
    profile = make_profile(password_command="false")

    with pytest.raises(CredentialError, match="password_command"):
        resolve_secret(profile)


def test_missing_password_command_executable_is_a_clear_error():
    profile = make_profile(password_command="definitely-not-a-real-binary")

    with pytest.raises(CredentialError, match="password_command"):
        resolve_secret(profile)


def test_empty_password_command_output_is_an_error():
    with pytest.raises(CredentialError, match="empty"):
        resolve_secret(make_profile(password_command="true"))


def test_keyring_is_the_last_resort(fake_keyring):
    store_secret(make_profile(), "stored")

    assert fake_keyring.get_password("jmapvault", "alice@example.com") == "stored"
    assert resolve_secret(make_profile()) == "stored"


def test_nothing_configured_explains_the_options():
    with pytest.raises(CredentialError, match="JMAPVAULT_PASSWORD"):
        resolve_secret(make_profile())


def test_error_messages_never_contain_the_secret(monkeypatch):
    profile = make_profile(password_command="sh -c 'echo hunter2; exit 3'")

    with pytest.raises(CredentialError) as error:
        resolve_secret(profile)

    assert "hunter2" not in str(error.value)


def test_basic_profiles_build_basic_auth(monkeypatch):
    monkeypatch.setenv("JMAPVAULT_PASSWORD", "pw")

    auth = build_auth(make_profile())

    assert isinstance(auth, BasicAuth)
    assert header_of(auth).startswith("Basic ")


def test_bearer_profiles_build_bearer_auth(monkeypatch):
    monkeypatch.setenv("JMAPVAULT_TOKEN", "tok")

    auth = build_auth(make_profile(auth="bearer"))

    assert isinstance(auth, BearerAuth)
    assert header_of(auth) == "Bearer tok"


def test_the_same_login_on_two_servers_keeps_two_secrets(fake_keyring):
    first = make_profile(server="https://mail.example.com")
    second = make_profile(server="https://jmap.example.org/jmap/session")
    store_secret(first, "one")
    store_secret(second, "two")

    assert (resolve_secret(first), resolve_secret(second)) == ("one", "two")
    assert fake_keyring.get_password("jmapvault", "alice@example.com@mail.example.com") == "one"


def test_a_secret_of_a_profile_without_server_is_not_sent_to_another_server(fake_keyring):
    store_secret(make_profile(), "one")

    with pytest.raises(CredentialError, match="no credential found"):
        resolve_secret(make_profile(server="https://jmap.example.org"))


def test_an_unreadable_keyring_is_reported_as_such(fake_keyring, monkeypatch):
    def locked(*_args):
        raise KeyringLocked("the keychain is locked")

    monkeypatch.setattr(fake_keyring, "get_password", locked)

    with pytest.raises(CredentialError, match="cannot read the keyring: the keychain is locked"):
        resolve_secret(make_profile())
