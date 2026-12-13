import hashlib
import os
import random
import tempfile
from dataclasses import dataclass
from pathlib import Path

import anyio
import httpx
import stamina
from anyio import to_thread
from jmap import JMAPError
from jmap.aio import AsyncJMAPClient
from jmap.blobs import download_url
from jmap.core.errors import AuthenticationError, RequestError, TransportError
from jmap.core.ids import Id
from jmap.core.retry import RetryPolicy, parse_retry_after

from jmapvault.config import RetriesConfig
from jmapvault.errors import JmapvaultError
from jmapvault.store import require_zstandard

RATE_LIMITED = 429
UNAUTHORIZED = 401
MAX_BLOB_BYTES = 2 * 1024**3
ERROR_BODY_LIMIT = 512
TEMP_PREFIX = ".dl-"
TEMP_SUFFIX = ".tmp"
SERVER_ERROR = 500
STALL_GRACE_SECONDS = 60.0
MIN_BYTES_PER_SECOND = 32 * 1024


def remove_stale_downloads(destination: Path) -> None:
    """Delete temp files an interrupted run left behind; the run lock must be held."""
    for stale in destination.glob(f"*/*/{TEMP_PREFIX}*{TEMP_SUFFIX}"):
        stale.unlink(missing_ok=True)


class JitteredRetryPolicy(RetryPolicy):
    """jmaplib's policy with the exponential delay spread over its upper half.

    A server-supplied ``Retry-After`` is returned untouched.
    """

    def backoff(self, attempt: int, *, retry_after: float | None = None) -> float:
        delay = super().backoff(attempt, retry_after=retry_after)
        if retry_after is not None:
            return delay
        return random.uniform(delay / 2, delay)


def build_retry_policy(config: RetriesConfig) -> RetryPolicy:
    return JitteredRetryPolicy(
        max_attempts=config.max_attempts,
        initial_backoff=config.initial_backoff_seconds,
        max_backoff=config.max_wait_seconds,
        max_retry_after=config.max_wait_seconds,
    )


def is_transient(error: BaseException) -> bool:
    if isinstance(error, TransportError):
        return True
    return (
        isinstance(error, RequestError)
        and error.status is not None
        and (error.status == RATE_LIMITED or error.status >= SERVER_ERROR)
    )


def _download_backoff(max_wait_seconds: float):
    """Stamina hook: the server's ``Retry-After`` when given, refused beyond ``max_wait``."""

    def hook(error: BaseException) -> bool | float:
        if not is_transient(error):
            return False
        if not isinstance(error, RequestError) or error.retry_after is None:
            return True
        return error.retry_after if error.retry_after <= max_wait_seconds else False

    return hook


class BlobTooLargeError(JmapvaultError):
    pass


@dataclass(frozen=True)
class DownloadedBlob:
    path: Path
    sha256: str
    size: int
    compressed: bool

    def discard(self) -> None:
        self.path.unlink(missing_ok=True)


async def download_blob_to(
    client: AsyncJMAPClient,
    retries: RetriesConfig,
    blob_id: str,
    *,
    name: str,
    content_type: str,
    account_id: Id,
    directory: Path,
    compress: bool = False,
    max_bytes: int = MAX_BLOB_BYTES,
    sync: bool = True,
) -> DownloadedBlob:
    """Stream a blob into a temp file in ``directory`` without buffering it in memory.

    The file is fsynced unless ``sync=False``, for callers that sync in bulk later. The
    sha256 is of the uncompressed bytes. Every retry starts over with a new
    temp file; failed attempts leave nothing behind.
    """
    if compress:
        require_zstandard()
    url = download_url(client.session, account_id, blob_id, name=name, content_type=content_type)
    async for attempt in _blob_attempts(retries):
        with attempt:
            return await _stream_to_temp_file(
                client.http, url, directory, compress, max_bytes, sync
            )
    raise JMAPError("download retries exhausted")


def _blob_attempts(retries: RetriesConfig):
    return stamina.retry_context(
        on=_download_backoff(retries.max_wait_seconds),
        attempts=retries.max_attempts,
        timeout=None,
        wait_initial=retries.initial_backoff_seconds,
        wait_max=retries.max_wait_seconds,
        wait_jitter=retries.initial_backoff_seconds,
        name="blob-download",
    )


async def _stream_to_temp_file(
    http: httpx.AsyncClient,
    url: str,
    directory: Path,
    compress: bool,
    max_bytes: int,
    sync: bool,
) -> DownloadedBlob:
    fd, temp_name = tempfile.mkstemp(dir=directory, prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            digest, size = await _copy_response(http, url, handle, compress, max_bytes)
            handle.flush()
            if sync:
                await to_thread.run_sync(os.fsync, handle.fileno())
    except httpx.HTTPError as error:
        temp_path.unlink(missing_ok=True)
        raise TransportError(str(error) or type(error).__name__) from error
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return DownloadedBlob(temp_path, digest, size, compress)


async def _copy_response(
    http: httpx.AsyncClient, url: str, handle, compress: bool, max_bytes: int
) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    sink = handle
    compressor = (
        require_zstandard().ZstdCompressor().stream_writer(handle, closefd=False)
        if compress
        else None
    )
    if compressor is not None:
        sink = compressor
    started = anyio.current_time()
    with anyio.CancelScope(deadline=started + STALL_GRACE_SECONDS) as watchdog:
        async with http.stream("GET", url) as response:
            if response.is_error or response.is_redirect:
                raise await _refusal(response)
            declared = response.headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                raise BlobTooLargeError(f"blob is {declared} bytes, over the {max_bytes} byte cap")
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise BlobTooLargeError(f"blob exceeds the {max_bytes} byte cap")
                digest.update(chunk)
                sink.write(chunk)
                watchdog.deadline = started + STALL_GRACE_SECONDS + size / MIN_BYTES_PER_SECOND
    if watchdog.cancelled_caught:
        raise TransportError("download stalled")
    if compressor is not None:
        compressor.close()
    return digest.hexdigest(), size


async def _refusal(response: httpx.Response) -> JMAPError:
    body = b""
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) >= ERROR_BODY_LIMIT:
            break
    status = response.status_code
    if status == UNAUTHORIZED:
        challenges = tuple(response.headers.get_list("www-authenticate"))
        return AuthenticationError("the server rejected these credentials", challenges=challenges)
    return RequestError(
        "about:blank",
        status=status,
        title=f"HTTP {status}",
        detail=body[:ERROR_BODY_LIMIT].decode("utf-8", "replace") or None,
        retry_after=parse_retry_after(response.headers),
    )
