import httpx
import pytest
import respx

from jmapvault.config import ProfileConfig
from jmapvault.session import connect, session_url_for
from tests.fake_jmap import BASE
from tests.test_cli import SESSION

pytestmark = pytest.mark.anyio


def test_bare_origin_gets_the_well_known_path():
    assert (
        session_url_for("https://mail.example.com") == "https://mail.example.com/.well-known/jmap"
    )
    assert (
        session_url_for("https://mail.example.com/") == "https://mail.example.com/.well-known/jmap"
    )


def test_explicit_session_path_is_kept():
    url = "https://mail.example.com/jmap/session"

    assert session_url_for(url) == url


@respx.mock
async def test_connect_discovers_server_from_user_when_server_is_omitted():
    route = respx.get("https://example.com/.well-known/jmap").mock(
        return_value=httpx.Response(200, json=SESSION)
    )
    profile = ProfileConfig.model_validate({"user": "alice@example.com", "destination": "/tmp/x"})

    client = await connect(profile, httpx.BasicAuth("alice@example.com", "pw"))

    assert route.called
    assert client.session.username == "alice@example.com"
    await client.aclose()


@pytest.mark.parametrize(
    ("types", "experimental"),
    [(["mail", "contacts"], False), (["mail", "calendars"], True), (["calendars"], True)],
)
async def test_connect_is_experimental_only_when_calendars_are_backed_up(
    server, destination, types, experimental
):
    profile = ProfileConfig.model_validate(
        {
            "server": BASE,
            "user": "alice@example.com",
            "destination": str(destination),
            "types": types,
        }
    )

    client = await connect(profile, httpx.BasicAuth("alice@example.com", "pw"))

    assert client.experimental is experimental
    await client.aclose()
