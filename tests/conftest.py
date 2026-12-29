from pathlib import Path

import keyring
import pytest
import respx
from keyring.backend import KeyringBackend

from tests.fake_jmap import FakeJMAPServer


class InMemoryKeyring(KeyringBackend):
    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.entries[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.entries.pop((service, username), None)


@pytest.fixture(autouse=True)
def fake_keyring():
    previous = keyring.get_keyring()
    backend = InMemoryKeyring()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(previous)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in (
        "JMAPVAULT_PASSWORD",
        "JMAPVAULT_TOKEN",
        "JMAPVAULT_CONFIG",
        "JMAPVAULT_USER",
        "JMAPVAULT_DESTINATION",
        "JMAPVAULT_SERVER",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / ".config"))


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def server():
    fake = FakeJMAPServer()
    with respx.mock:
        fake.install()
        yield fake


@pytest.fixture
def destination(tmp_path) -> Path:
    return tmp_path / "backup"


@pytest.fixture
def pim():
    from tests.fake_jmap_pim import FakePimServer

    fake = FakePimServer()
    with respx.mock:
        fake.install()
        yield fake


@pytest.fixture
def writable():
    from tests.fake_jmap_writable import FakeWritableServer

    fake = FakeWritableServer()
    with respx.mock:
        fake.install()
        yield fake
