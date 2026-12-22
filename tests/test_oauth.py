import json
import time

import httpx
import pytest
import respx
from jmap.auth import OAuth2Auth, OAuth2Token
from typer.testing import CliRunner

from jmapvault.cli import app
from jmapvault.config import ProfileConfig
from jmapvault.credentials import (
    OAUTH_KEYRING_SERVICE,
    KeyringTokenStore,
    build_auth,
)
from jmapvault.engine import run_backup
from jmapvault.errors import CredentialError
from jmapvault.exit_codes import ExitCode
from jmapvault.progress import QuietReporter
from jmapvault.session import connect
from tests.fake_jmap import FakeJMAPServer
from tests.test_cli import SESSION

runner = CliRunner()

USER = "alice@example.com"
SERVER = "https://mail.example.com"
KEY = f"{USER}@mail.example.com"
ISSUER = "https://auth.example.com"
TOKEN_URL = f"{ISSUER}/oauth/token"
DEVICE_URL = f"{ISSUER}/oauth/device"
REGISTER_URL = f"{ISSUER}/oauth/register"

RESOURCE_METADATA = {"resource": SERVER, "authorization_servers": [ISSUER]}
SERVER_METADATA = {
    "issuer": ISSUER,
    "token_endpoint": TOKEN_URL,
    "device_authorization_endpoint": DEVICE_URL,
    "registration_endpoint": REGISTER_URL,
    "authorization_endpoint": f"{ISSUER}/oauth/authorize",
    "grant_types_supported": [
        "authorization_code",
        "refresh_token",
        "urn:ietf:params:oauth:grant-type:device_code",
    ],
}
DEVICE_RESPONSE = {
    "device_code": "dev-code-secret",
    "user_code": "ABCD-1234",
    "verification_uri": f"{ISSUER}/device",
    "expires_in": 600,
    "interval": 1,
}


def make_profile(**oauth) -> ProfileConfig:
    return ProfileConfig.model_validate(
        {
            "user": USER,
            "server": SERVER,
            "destination": "/tmp/x",
            "auth": "oauth2",
            "oauth": oauth,
        }
    )


def token_json(access="access-1", refresh="refresh-1", expires_in=3600):
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_in": expires_in,
    }


def mock_discovery():
    respx.get(f"{SERVER}/.well-known/oauth-protected-resource").mock(
        return_value=httpx.Response(200, json=RESOURCE_METADATA)
    )
    respx.get(f"{ISSUER}/.well-known/oauth-authorization-server").mock(
        return_value=httpx.Response(200, json=SERVER_METADATA)
    )


def stored(fake_keyring) -> dict:
    return json.loads(fake_keyring.get_password(OAUTH_KEYRING_SERVICE, KEY))


def store_record(fake_keyring, *, expires_at, refresh="refresh-1", access="access-1", key=KEY):
    record = {
        "client_id": "cid",
        "issuer": ISSUER,
        "token": {
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": expires_at,
            "scope": None,
        },
    }
    fake_keyring.set_password(OAUTH_KEYRING_SERVICE, key, json.dumps(record))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "cfg" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        f"""
[profiles.p]
user = "{USER}"
server = "{SERVER}"
destination = "{tmp_path / "backup"}"
auth = "oauth2"
"""
    )
    return path


def invoke(config_path, *args, **kwargs):
    return runner.invoke(app, ["--config", str(config_path), *args], **kwargs)


def device_login_routes():
    mock_discovery()
    respx.post(REGISTER_URL).mock(return_value=httpx.Response(201, json={"client_id": "dyn-id"}))
    respx.post(DEVICE_URL).mock(return_value=httpx.Response(200, json=DEVICE_RESPONSE))
    return respx.post(TOKEN_URL).mock(
        side_effect=[
            httpx.Response(400, json={"error": "authorization_pending"}),
            httpx.Response(200, json=token_json()),
        ]
    )


@respx.mock
def test_login_runs_the_device_flow_and_stores_the_token(config_path, fake_keyring):
    token_route = device_login_routes()

    result = invoke(config_path, "auth", "login")

    assert result.exit_code == ExitCode.OK, result.output
    assert "ABCD-1234" in result.output
    assert f"{ISSUER}/device" in result.output
    assert token_route.call_count == 2
    record = stored(fake_keyring)
    assert record["client_id"] == "dyn-id"
    assert record["issuer"] == ISSUER
    assert record["token"]["access_token"] == "access-1"
    assert record["token"]["refresh_token"] == "refresh-1"
    assert record["token"]["expires_at"] > time.time()


@respx.mock
def test_login_never_prints_tokens_or_device_code(config_path):
    device_login_routes()

    result = invoke(config_path, "auth", "login")

    for secret in ("access-1", "refresh-1", "dev-code-secret"):
        assert secret not in result.output


@respx.mock
def test_login_uses_the_configured_client_id_without_registering(config_path, fake_keyring):
    config_path.write_text(
        config_path.read_text() + '\n[profiles.p.oauth]\nclient_id = "given"\nscopes = ["a", "b"]\n'
    )
    mock_discovery()
    device = respx.post(DEVICE_URL).mock(return_value=httpx.Response(200, json=DEVICE_RESPONSE))
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=token_json()))
    register = respx.post(REGISTER_URL)

    result = invoke(config_path, "auth", "login")

    assert result.exit_code == ExitCode.OK, result.output
    assert not register.called
    assert b"client_id=given" in device.calls.last.request.content
    assert b"scope=a+b" in device.calls.last.request.content
    assert stored(fake_keyring)["client_id"] == "given"


@respx.mock
def test_login_uses_a_configured_issuer_without_resource_discovery(config_path, fake_keyring):
    config_path.write_text(
        config_path.read_text()
        + f'\n[profiles.p.oauth]\nclient_id = "given"\nissuer = "{ISSUER}"\n'
    )
    respx.get(f"{ISSUER}/.well-known/oauth-authorization-server").mock(
        return_value=httpx.Response(200, json=SERVER_METADATA)
    )
    respx.post(DEVICE_URL).mock(return_value=httpx.Response(200, json=DEVICE_RESPONSE))
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=token_json()))

    result = invoke(config_path, "auth", "login")

    assert result.exit_code == ExitCode.OK, result.output
    assert stored(fake_keyring)["issuer"] == ISSUER


@respx.mock
def test_login_without_client_id_or_registration_endpoint_fails_clearly(config_path):
    mock_discovery()
    respx.get(f"{ISSUER}/.well-known/oauth-authorization-server").mock(
        return_value=httpx.Response(
            200, json={k: v for k, v in SERVER_METADATA.items() if k != "registration_endpoint"}
        )
    )

    result = invoke(config_path, "auth", "login")

    assert result.exit_code == ExitCode.FATAL
    assert "client_id" in result.output


@respx.mock
def test_login_denied_by_the_user_fails_and_stores_nothing(config_path, fake_keyring):
    mock_discovery()
    respx.post(REGISTER_URL).mock(return_value=httpx.Response(201, json={"client_id": "x"}))
    respx.post(DEVICE_URL).mock(return_value=httpx.Response(200, json=DEVICE_RESPONSE))
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "access_denied"}))

    result = invoke(config_path, "auth", "login")

    assert result.exit_code == ExitCode.FATAL
    assert "access_denied" in result.output
    assert fake_keyring.get_password(OAUTH_KEYRING_SERVICE, KEY) is None


def test_login_on_a_basic_profile_is_refused(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(f'[profiles.p]\nuser = "{USER}"\ndestination = "{tmp_path}"\n')

    result = invoke(path, "auth", "login")

    assert result.exit_code == ExitCode.FATAL
    assert "oauth2" in result.output


def test_auth_set_on_an_oauth2_profile_points_to_login(config_path, fake_keyring):
    result = invoke(config_path, "auth", "set", input="x\nx\n")

    assert result.exit_code == ExitCode.FATAL
    assert "jmapvault auth login" in result.output
    assert fake_keyring.get_password("jmapvault", KEY) is None


def test_logout_deletes_the_stored_token(config_path, fake_keyring):
    store_record(fake_keyring, expires_at=time.time() + 3600)

    result = invoke(config_path, "auth", "logout")

    assert result.exit_code == ExitCode.OK, result.output
    assert fake_keyring.get_password(OAUTH_KEYRING_SERVICE, KEY) is None


def test_logout_without_a_token_is_not_an_error(config_path):
    result = invoke(config_path, "auth", "logout")

    assert result.exit_code == ExitCode.OK, result.output
    assert "no stored token" in result.output.lower()


def test_build_auth_without_a_token_says_to_log_in():
    with pytest.raises(CredentialError, match="jmapvault auth login"):
        build_auth(make_profile())


def test_build_auth_returns_oauth2_auth_with_the_stored_token(fake_keyring):
    store_record(fake_keyring, expires_at=time.time() + 3600)

    auth = build_auth(make_profile())

    assert isinstance(auth, OAuth2Auth)
    request = httpx.Request("GET", SERVER)
    next(auth.auth_flow(request))
    assert request.headers["Authorization"] == "Bearer access-1"


def test_malformed_stored_token_says_to_log_in(fake_keyring):
    fake_keyring.set_password(OAUTH_KEYRING_SERVICE, KEY, "not json")

    with pytest.raises(CredentialError, match="jmapvault auth login"):
        build_auth(make_profile())


@respx.mock
def test_expired_token_is_refreshed_and_persisted(fake_keyring):
    store_record(fake_keyring, expires_at=time.time() - 10)
    mock_discovery()
    refresh = respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(200, json=token_json("access-2", "refresh-2"))
    )
    auth = build_auth(make_profile())

    request = httpx.Request("GET", SERVER)
    next(auth.sync_auth_flow(request))

    assert request.headers["Authorization"] == "Bearer access-2"
    assert b"grant_type=refresh_token" in refresh.calls.last.request.content
    assert b"refresh_token=refresh-1" in refresh.calls.last.request.content
    assert b"client_id=cid" in refresh.calls.last.request.content
    record = stored(fake_keyring)
    assert record["token"]["access_token"] == "access-2"
    assert record["token"]["refresh_token"] == "refresh-2"
    assert record["client_id"] == "cid"
    assert record["issuer"] == ISSUER


@respx.mock
def test_revoked_refresh_token_raises_a_credential_error_with_the_hint(fake_keyring):
    store_record(fake_keyring, expires_at=time.time() - 10)
    mock_discovery()
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    auth = build_auth(make_profile())

    with pytest.raises(CredentialError, match="jmapvault auth login"):
        next(auth.sync_auth_flow(httpx.Request("GET", SERVER)))


@respx.mock
def test_scheduled_backup_with_a_revoked_token_exits_2_with_the_hint(config_path, fake_keyring):
    store_record(fake_keyring, expires_at=time.time() - 10)
    mock_discovery()
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    respx.get(f"{SERVER}/.well-known/jmap").mock(return_value=httpx.Response(200, json=SESSION))

    result = invoke(config_path, "auth", "test")

    assert result.exit_code == ExitCode.FATAL
    assert "jmapvault auth login" in result.output


@respx.mock
def test_auth_test_uses_the_refreshed_bearer_token(config_path, fake_keyring):
    store_record(fake_keyring, expires_at=time.time() + 3600)
    session = respx.get(f"{SERVER}/.well-known/jmap").mock(
        return_value=httpx.Response(200, json=SESSION)
    )

    result = invoke(config_path, "auth", "test")

    assert result.exit_code == ExitCode.OK, result.output
    assert session.calls.last.request.headers["Authorization"] == "Bearer access-1"


def test_token_store_save_keeps_client_and_issuer(fake_keyring):
    store_record(fake_keyring, expires_at=1.0)
    store = KeyringTokenStore(make_profile())

    store.save(OAuth2Token("new", refresh_token="r", expires_at=5.0))

    record = stored(fake_keyring)
    assert record["token"]["access_token"] == "new"
    assert (record["client_id"], record["issuer"]) == ("cid", ISSUER)


def test_a_token_stored_under_the_bare_user_is_still_used(fake_keyring):
    store_record(fake_keyring, expires_at=time.time() + 3600, key=USER)

    auth = build_auth(make_profile())

    request = httpx.Request("GET", SERVER)
    next(auth.auth_flow(request))
    assert request.headers["Authorization"] == "Bearer access-1"


def test_logout_also_deletes_a_token_stored_under_the_bare_user(config_path, fake_keyring):
    store_record(fake_keyring, expires_at=time.time() + 3600, key=USER)

    result = invoke(config_path, "auth", "logout")

    assert result.exit_code == ExitCode.OK, result.output
    assert fake_keyring.get_password(OAUTH_KEYRING_SERVICE, USER) is None


def temporarily_down():
    return [
        httpx.ConnectError("connection reset"),
        httpx.Response(503, text="<html>down</html>"),
        httpx.Response(400, json={"error": "temporarily_unavailable"}),
        httpx.Response(200, json=token_json("access-2", "refresh-2")),
    ]


@pytest.mark.anyio
@respx.mock
async def test_unreachable_token_endpoint_is_retried_not_fatal(fake_keyring, tmp_path):
    server = FakeJMAPServer()
    server.install()
    server.add_email("A1", b"Subject: one\r\n\r\nhi\r\n")
    mock_discovery()
    refresh = respx.post(TOKEN_URL).mock(side_effect=temporarily_down())
    store_record(fake_keyring, expires_at=time.time() + 3600)
    profile = ProfileConfig.model_validate(
        {
            "user": USER,
            "server": SERVER,
            "destination": str(tmp_path / "backup"),
            "auth": "oauth2",
            "types": ["mail"],
            "retries": {"max_attempts": 5, "initial_backoff_seconds": 0},
        }
    )
    auth = build_auth(profile)
    assert isinstance(auth, OAuth2Auth)
    async with await connect(profile, auth) as client:
        auth._token = OAuth2Token("access-1", refresh_token="refresh-1", expires_at=1.0)

        report = await run_backup(
            profile, client, only=None, dry_run=False, reporter=QuietReporter()
        )

    assert report.errors == []
    assert report.exit_code == ExitCode.OK
    assert refresh.call_count == 4
    assert stored(fake_keyring)["token"]["access_token"] == "access-2"
