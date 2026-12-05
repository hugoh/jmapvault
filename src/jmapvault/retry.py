import random

import stamina
from jmap import JMAPError
from jmap.aio import AsyncJMAPClient
from jmap.core.errors import RequestError, TransportError
from jmap.core.ids import Id
from jmap.core.retry import RetryPolicy

from jmapvault.config import RetriesConfig

RATE_LIMITED = 429
SERVER_ERROR = 500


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


async def download_blob(
    client: AsyncJMAPClient,
    retries: RetriesConfig,
    blob_id: str,
    *,
    name: str,
    content_type: str,
    account_id: Id,
) -> bytes:
    """Blob downloads bypass jmaplib's retry loop, so they get the same policy here."""
    async for attempt in stamina.retry_context(
        on=is_transient,
        attempts=retries.max_attempts,
        timeout=None,
        wait_initial=retries.initial_backoff_seconds,
        wait_max=retries.max_wait_seconds,
        wait_jitter=retries.initial_backoff_seconds,
        name="blob-download",
    ):
        with attempt:
            return await client.download(
                blob_id, name=name, content_type=content_type, account_id=account_id
            )
    raise JMAPError("download retries exhausted")
