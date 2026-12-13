import httpx
import pytest
import respx

from jmapvault.config import ProfileConfig, RetriesConfig
from jmapvault.retry import build_retry_policy
from tests.fake_jmap import API_URL, DOWNLOAD_RE
from tests.mail_helpers import RAW_1, RAW_2, backup, make_profile

pytestmark = pytest.mark.anyio

FAST = {"retries": {"max_attempts": 3, "initial_backoff_seconds": 0.001, "max_wait_seconds": 0.01}}


def flaky(inner, failures: list[httpx.Response]):
    remaining = list(failures)
    calls = []

    def handler(request: httpx.Request, **groups: str) -> httpx.Response:
        calls.append(request)
        if remaining:
            return remaining.pop(0)
        return inner(request, **groups) if groups else inner(request)

    return handler, calls


@pytest.fixture
def sleeps(monkeypatch):
    recorded: list[float] = []

    async def record(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr("jmap.aio.anyio.sleep", record)
    return recorded


def test_retries_config_defaults_and_validation():
    profile = ProfileConfig.model_validate({"user": "a@b", "destination": "/x"})

    assert profile.retries == RetriesConfig(
        max_attempts=5, initial_backoff_seconds=1.0, max_wait_seconds=60.0
    )
    with pytest.raises(ValueError, match="max_attempts"):
        RetriesConfig(max_attempts=0)


def test_policy_maps_config_and_adds_jitter_but_not_to_retry_after():
    policy = build_retry_policy(
        RetriesConfig(max_attempts=4, initial_backoff_seconds=2.0, max_wait_seconds=10.0)
    )

    assert policy.max_attempts == 4
    assert policy.max_retry_after == 10.0
    delays = {policy.backoff(3) for _ in range(20)}
    assert len(delays) > 1
    assert all(4.0 <= delay <= 8.0 for delay in delays)
    assert policy.backoff(2, retry_after=7.0) == 7.0


async def test_api_503_then_200_succeeds(server, destination, sleeps):
    server.add_email("A1", RAW_1)
    handler, _ = flaky(server._api_response, [httpx.Response(503)])
    respx.post(API_URL).mock(side_effect=handler)

    report = await backup(make_profile(destination, **FAST))

    assert report.exit_code == 0
    assert report.stats["A1/mail"].new == 1
    assert len(sleeps) == 1


async def test_api_429_honors_retry_after(server, destination, sleeps):
    server.add_email("A1", RAW_1)
    handler, _ = flaky(server._api_response, [httpx.Response(429, headers={"Retry-After": "3"})])
    respx.post(API_URL).mock(side_effect=handler)

    report = await backup(
        make_profile(destination, retries={**FAST["retries"], "max_wait_seconds": 30})
    )

    assert report.exit_code == 0
    assert sleeps == [3.0]


async def test_permanent_api_failure_is_a_type_error_not_a_crash(server, destination, sleeps):
    server.add_email("A1", RAW_1)
    respx.post(API_URL).mock(return_value=httpx.Response(503))

    report = await backup(make_profile(destination, **FAST))

    assert report.exit_code == 1
    assert report.stats["A1/mail"].errors == 1
    assert len(sleeps) == 2


async def test_download_503_then_200_is_retried(server, destination):
    server.add_email("A1", RAW_1)
    handler, calls = flaky(server._download_response, [httpx.Response(503)])
    respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=handler)

    report = await backup(make_profile(destination, **FAST))

    assert report.exit_code == 0
    assert report.errors == []
    assert len(calls) == 2


async def test_download_transport_error_is_retried(server, destination):
    server.add_email("A1", RAW_1)
    calls = []
    real = server._download_response

    def handler(request: httpx.Request, **groups: str) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("boom")
        return real(request, **groups)

    respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=handler)

    report = await backup(make_profile(destination, **FAST))

    assert report.exit_code == 0
    assert len(calls) == 2


async def test_permanent_download_failure_is_an_item_error(server, destination):
    good = server.add_email("A1", RAW_1)
    bad = server.add_email("A1", RAW_2)
    real = server._download_response

    def handler(request: httpx.Request, **groups: str) -> httpx.Response:
        if bad.blob_id in str(request.url):
            return httpx.Response(503)
        return real(request, **groups)

    respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=handler)

    report = await backup(make_profile(destination, **FAST))

    assert report.exit_code == 1
    assert [error.item_id for error in report.errors] == [bad.id]
    assert report.stats["A1/mail"].new == 1
    assert good.id != bad.id


async def test_download_404_is_not_retried(server, destination):
    bad = server.add_email("A1", RAW_1)
    server.failing_blobs = {bad.blob_id}

    report = await backup(make_profile(destination, **FAST))

    assert report.exit_code == 1
    assert server.downloads == [bad.blob_id]


@pytest.fixture
def download_sleeps(monkeypatch):
    recorded: list[float] = []

    async def record(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr("stamina._core._smart_sleep", record)
    return recorded


async def test_download_429_honors_retry_after(server, destination, download_sleeps):
    server.add_email("A1", RAW_1)
    throttled = httpx.Response(429, headers={"Retry-After": "3"})
    handler, calls = flaky(server._download_response, [throttled])
    respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=handler)

    report = await backup(
        make_profile(destination, retries={**FAST["retries"], "max_wait_seconds": 30})
    )

    assert report.exit_code == 0
    assert len(calls) == 2
    assert download_sleeps == [3.0]


async def test_download_retry_after_beyond_max_wait_is_an_item_error(
    server, destination, download_sleeps
):
    email = server.add_email("A1", RAW_1)
    throttled = httpx.Response(429, headers={"Retry-After": "300"})
    handler, calls = flaky(server._download_response, [throttled])
    respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=handler)

    report = await backup(make_profile(destination, **FAST))

    assert report.exit_code == 1
    assert [error.item_id for error in report.errors] == [email.id]
    assert len(calls) == 1
    assert download_sleeps == []
