import hashlib
from pathlib import Path

import anyio
import httpx
import pytest
import respx
import zstandard
from jmap.core.ids import Id

from jmapvault.config import RetriesConfig
from jmapvault.retry import BlobTooLargeError, download_blob_to
from jmapvault.session import connect
from tests.fake_jmap import DOWNLOAD_RE

pytestmark = pytest.mark.anyio

FAST = RetriesConfig(max_attempts=3, initial_backoff_seconds=0.001, max_wait_seconds=0.01)
CHUNKS = [b"From: a@b\r\n\r\n", b"x" * 5000, b"y" * 7000, b"end\r\n"]
BODY = b"".join(CHUNKS)


def streamed(chunks: list[bytes], consumed: list[int] | None = None):
    async def body():
        for chunk in chunks:
            if consumed is not None:
                consumed.append(len(chunk))
            yield chunk

    return httpx.Response(200, content=body())


@pytest.fixture
async def client(server):
    client = await connect_client()
    async with client:
        yield client


async def connect_client():
    from tests.mail_helpers import make_profile

    return await connect(make_profile(Path("/unused")), httpx.BasicAuth("alice@example.com", "pw"))


def leftovers(directory: Path) -> list[str]:
    return [p.name for p in directory.iterdir()]


async def fetch(client, directory: Path, blob: str = "b1", **options):
    return await download_blob_to(
        client,
        options.pop("retries", FAST),
        blob,
        name="m.eml",
        content_type="message/rfc822",
        account_id=Id("A1"),
        directory=directory,
        **options,
    )


async def test_streams_chunks_to_a_file_with_correct_sha256(client, tmp_path):
    consumed: list[int] = []
    respx.get(url__regex=DOWNLOAD_RE).mock(return_value=streamed(CHUNKS, consumed))

    blob = await fetch(client, tmp_path)

    assert blob.path.read_bytes() == BODY
    assert blob.sha256 == hashlib.sha256(BODY).hexdigest()
    assert blob.size == len(BODY)
    assert blob.compressed is False
    assert consumed == [len(c) for c in CHUNKS]
    assert blob.path.parent == tmp_path


async def test_zstd_stream_decompresses_to_the_original(client, tmp_path):
    respx.get(url__regex=DOWNLOAD_RE).mock(return_value=streamed(CHUNKS))

    blob = await fetch(client, tmp_path, compress=True)

    assert blob.compressed is True
    assert blob.sha256 == hashlib.sha256(BODY).hexdigest()
    assert blob.size == len(BODY)
    with blob.path.open("rb") as handle:
        assert zstandard.ZstdDecompressor().stream_reader(handle).read() == BODY


async def test_response_body_is_never_read_whole(client, tmp_path, monkeypatch):
    respx.get(url__regex=DOWNLOAD_RE).mock(return_value=streamed(CHUNKS))

    async def forbidden(self):
        raise AssertionError("the download must be streamed, not read")

    monkeypatch.setattr(httpx.Response, "aread", forbidden)

    blob = await fetch(client, tmp_path)

    assert blob.path.read_bytes() == BODY


async def test_url_uses_the_session_template_with_encoded_parts(client, tmp_path):
    route = respx.get(url__regex=DOWNLOAD_RE).mock(return_value=streamed(CHUNKS))

    await download_blob_to(
        client,
        FAST,
        "b 1",
        name="a b.eml",
        content_type="message/rfc822",
        account_id=Id("A1"),
        directory=tmp_path,
    )

    url = str(route.calls.last.request.url)
    assert "/A1/b%201/a%20b.eml" in url


async def test_mid_stream_failure_is_retried_from_scratch_without_leftovers(client, tmp_path):
    attempts = []

    def handler(request, **_groups):
        attempts.append(request)
        if len(attempts) == 1:

            async def broken():
                yield CHUNKS[0]
                yield CHUNKS[1]
                raise httpx.ReadError("connection reset")

            return httpx.Response(200, content=broken())
        return streamed(CHUNKS)

    respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=handler)

    blob = await fetch(client, tmp_path)

    assert len(attempts) == 2
    assert blob.path.read_bytes() == BODY
    assert leftovers(tmp_path) == [blob.path.name]


async def test_exhausted_retries_leave_no_temp_files(client, tmp_path):
    def broken_response(request, **_groups):
        async def broken():
            yield CHUNKS[0]
            raise httpx.ReadError("connection reset")

        return httpx.Response(200, content=broken())

    route = respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=broken_response)

    with pytest.raises(Exception, match="connection reset"):
        await fetch(client, tmp_path)

    assert route.call_count == FAST.max_attempts
    assert leftovers(tmp_path) == []


async def test_http_error_status_is_not_streamed_into_a_file(client, tmp_path):
    respx.get(url__regex=DOWNLOAD_RE).mock(return_value=httpx.Response(404, text="gone"))

    with pytest.raises(Exception, match="404"):
        await fetch(client, tmp_path)

    assert leftovers(tmp_path) == []


async def test_transient_status_is_retried(client, tmp_path):
    responses = [httpx.Response(503), streamed(CHUNKS)]
    route = respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=responses)

    blob = await fetch(client, tmp_path)

    assert route.call_count == 2
    assert blob.path.read_bytes() == BODY


async def test_stream_over_the_cap_aborts_without_retry_and_cleans_up(client, tmp_path):
    route = respx.get(url__regex=DOWNLOAD_RE).mock(return_value=streamed(CHUNKS))

    with pytest.raises(BlobTooLargeError):
        await fetch(client, tmp_path, max_bytes=100)

    assert route.call_count == 1
    assert leftovers(tmp_path) == []


async def test_declared_content_length_over_the_cap_aborts_early(client, tmp_path):
    consumed: list[int] = []
    response = streamed(CHUNKS, consumed)
    response.headers["Content-Length"] = str(len(BODY))
    respx.get(url__regex=DOWNLOAD_RE).mock(return_value=response)

    with pytest.raises(BlobTooLargeError):
        await fetch(client, tmp_path, max_bytes=100)

    assert consumed == []
    assert leftovers(tmp_path) == []


async def test_zstd_unavailable_fails_before_requesting(client, tmp_path, monkeypatch):
    from jmapvault import store

    monkeypatch.setattr(store, "_zstandard", lambda: None)
    route = respx.get(url__regex=DOWNLOAD_RE).mock(return_value=streamed(CHUNKS))

    with pytest.raises(store.CompressionUnavailableError):
        await fetch(client, tmp_path, compress=True)

    assert route.call_count == 0
    assert leftovers(tmp_path) == []


async def test_stalled_stream_is_abandoned_and_retried(client, tmp_path, monkeypatch):
    monkeypatch.setattr("jmapvault.retry.STALL_GRACE_SECONDS", 0.2)
    attempts = []

    def handler(request, **_groups):
        attempts.append(request)
        if len(attempts) == 1:

            async def stalled():
                yield CHUNKS[0]
                await anyio.sleep(30)
                yield CHUNKS[1]

            return httpx.Response(200, content=stalled())
        return streamed(CHUNKS)

    respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=handler)

    with anyio.fail_after(5):
        blob = await fetch(client, tmp_path)

    assert len(attempts) == 2
    assert blob.path.read_bytes() == BODY
    assert leftovers(tmp_path) == [blob.path.name]


async def test_sync_false_skips_the_file_fsync(client, tmp_path, monkeypatch):
    respx.get(url__regex=DOWNLOAD_RE).mock(return_value=streamed(CHUNKS))
    monkeypatch.setattr("jmapvault.retry.os.fsync", lambda fd: pytest.fail("fsync called"))

    blob = await fetch(client, tmp_path, sync=False)

    assert blob.path.read_bytes() == BODY
