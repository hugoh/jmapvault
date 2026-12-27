import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import tomli_w
from typer.testing import CliRunner

from jmapvault.cli import app
from jmapvault.meta import ensure_meta
from tests.integration.seed import JmapUser, Seeded, StalwartAdmin, seed_account

URL_ENV = "JMAPVAULT_IT_URL"
ADMIN_USER_ENV = "JMAPVAULT_IT_ADMIN_USER"
ADMIN_PASSWORD_ENV = "JMAPVAULT_IT_ADMIN_PASSWORD"
DOMAIN_ENV = "JMAPVAULT_IT_DOMAIN"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "integration: needs a real Stalwart server (see tests/integration/README.md)"
    )


def _configured() -> bool:
    return all(os.environ.get(name) for name in (URL_ENV, ADMIN_USER_ENV, ADMIN_PASSWORD_ENV))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if _configured():
        return
    skip = pytest.mark.skip(reason=f"{URL_ENV} and admin credentials not set")
    for item in items:
        if "tests/integration" in item.nodeid or "integration" in item.keywords:
            item.add_marker(skip)


@dataclass
class Account:
    url: str
    username: str
    password: str
    user: JmapUser
    seeded: Seeded


@pytest.fixture(scope="module")
def account() -> Iterator[Account]:
    url = os.environ[URL_ENV]
    admin = StalwartAdmin(url, os.environ[ADMIN_USER_ENV], os.environ[ADMIN_PASSWORD_ENV])
    username, password = admin.create_user(
        f"it{uuid.uuid4().hex[:10]}", domain=os.environ.get(DOMAIN_ENV, "itest.local")
    )
    admin.close()
    user = JmapUser(url, username, password)
    yield Account(url, username, password, user, seed_account(user))
    user.close()


@pytest.fixture(scope="module")
def workdir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("it")


@pytest.fixture(scope="module")
def destination(workdir: Path) -> Path:
    return workdir / "backup"


@pytest.fixture(scope="module")
def config_path(workdir: Path, account: Account, destination: Path) -> Path:
    path = workdir / "config.toml"
    profile = {
        "server": account.url,
        "user": account.username,
        "destination": str(destination),
        "concurrency": 4,
    }
    path.write_text(tomli_w.dumps({"profiles": {"it": profile}}))
    ensure_meta(destination, server=account.url, user=account.username)
    return path


Cli = Callable[..., "object"]


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, config_path: Path, account: Account) -> Cli:
    monkeypatch.setenv("JMAPVAULT_PASSWORD", account.password)
    runner = CliRunner()

    def invoke(*args: str):
        return runner.invoke(app, ["--config", str(config_path), "--profile", "it", *args])

    return invoke
