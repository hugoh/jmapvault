"""Keeping a backup consistent while the server changes under it.

Listings page ``/query`` by position, so a deletion of an earlier item between two
pages shifts later items past the next page boundary. ``list_ids`` therefore
restarts when the ``queryState`` changes between pages, and ids absent from a
listing are only tombstoned once ``/get`` reports them in ``notFound``.

Items that fail are recorded in the ``pending`` table instead of holding back the
type's sync state; every run retries them first.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from jmap.core.errors import JMAPError
from jmap.core.ijson import IJSONError, MalformedJSONError

from jmapvault.engine import SyncContext, describe_error
from jmapvault.errors import reraise_if_authentication_failure

MAX_LISTING_ATTEMPTS = 3


@dataclass
class Listing:
    ids: list[str]
    settled: bool


@dataclass
class ListedIds:
    """A full listing checked against local state.

    ``state`` was read before listing and is ``None`` when the listing never
    settled. ``ids`` holds the listed ids plus local or pending ids the listing
    missed but ``/get`` still finds; ``gone`` holds those it reports ``notFound``.
    """

    state: str | None
    ids: list[str]
    gone: list[str]


async def list_everything(
    ctx: SyncContext,
    object_type: str,
    page_size: int,
    query: dict[str, Any],
    pending_ids: Iterable[str],
) -> ListedIds:
    # The state must be read before listing so changes made while listing are
    # picked up by the next incremental run.
    snapshot = await ctx.client.call(
        f"{object_type}/get", {"ids": [], "properties": ["id"]}, account_id=ctx.account_id
    )
    listing = await list_ids(ctx, object_type, page_size, query)
    if not listing.settled:
        ctx.record_error(
            f"{object_type} listing kept changing over {MAX_LISTING_ATTEMPTS} attempts; "
            "items were saved but the sync state was not advanced"
        )
    live = ctx.state.live_item_ids(ctx.account_id, object_type)
    unlisted = sorted((live | set(pending_ids)) - set(listing.ids))
    gone = await confirm_gone(ctx, object_type, unlisted, page_size)
    return ListedIds(
        state=snapshot.state if listing.settled else None,
        ids=[*listing.ids, *(item_id for item_id in unlisted if item_id not in gone)],
        gone=sorted(gone),
    )


async def list_ids(
    ctx: SyncContext, object_type: str, page_size: int, query: dict[str, Any]
) -> Listing:
    """Every id ``<object_type>/query`` returns, from one listing whose state held still.

    A listing whose pages carry different ``queryState`` values is repeated. After
    ``MAX_LISTING_ATTEMPTS`` unsettled listings it returns the union of all ids
    seen with ``settled=False``; ids may then be missing, so callers must not store
    the state read before listing.
    """
    seen: dict[str, None] = {}
    for _ in range(MAX_LISTING_ATTEMPTS):
        ids, settled = await _list_once(ctx, object_type, page_size, query)
        if settled:
            return Listing(ids, settled=True)
        seen.update(dict.fromkeys(ids))
    return Listing(list(seen), settled=False)


async def _list_once(
    ctx: SyncContext, object_type: str, page_size: int, query: dict[str, Any]
) -> tuple[list[str], bool]:
    ids: list[str] = []
    total: int | None = None
    query_states: set[str | None] = set()
    while True:
        page = await ctx.client.call(
            f"{object_type}/query",
            {**query, "position": len(ids), "limit": page_size, "calculateTotal": True},
            account_id=ctx.account_id,
        )
        query_states.add(page.query_state)
        ids.extend(page.ids)
        total = page.total if page.total is not None else total
        if not page.ids or (total is not None and len(ids) >= total):
            return list(dict.fromkeys(ids)), len(query_states) == 1


async def confirm_gone(
    ctx: SyncContext, object_type: str, item_ids: list[str], page_size: int
) -> set[str]:
    """The subset of ``item_ids`` that ``/get`` reports as ``notFound``."""
    gone: set[str] = set()
    for start in range(0, len(item_ids), page_size):
        response = await ctx.client.call(
            f"{object_type}/get",
            {"ids": item_ids[start : start + page_size], "properties": ["id"]},
            account_id=ctx.account_id,
        )
        gone.update(response.not_found or [])
    return gone


@dataclass
class Fetched:
    """One ``/get`` batch: every requested id is in ``items``, ``not_found`` or ``failed``."""

    items: list[Any] = field(default_factory=list)
    not_found: list[str] = field(default_factory=list)
    failed: int = 0


async def fetch_objects(
    ctx: SyncContext,
    object_type: str,
    item_ids: list[str],
    outcome: "ItemOutcome",
    properties: list[str] | None = None,
) -> Fetched:
    """``/get`` a batch, recording ``notFound`` ids and failures in ``outcome``.

    jmaplib refuses a whole response when one object holds invalid JSON text (an
    unpaired surrogate in a subject, say), so such a batch is split in halves until
    the bad object is alone: only that one fails. Other errors fail the batch, since
    repeating it in pieces would only multiply the requests.
    """
    arguments: dict[str, Any] = {"ids": item_ids}
    if properties is not None:
        arguments["properties"] = properties
    try:
        response = await ctx.client.call(f"{object_type}/get", arguments, account_id=ctx.account_id)
    except JMAPError as error:
        reraise_if_authentication_failure(error)
        if not isinstance(error, IJSONError) or isinstance(error, MalformedJSONError):
            outcome.fail_batch(ctx, item_ids, describe_error(error))
            return Fetched(failed=len(item_ids))
        if len(item_ids) == 1:
            outcome.fail_item(ctx, item_ids[0], describe_error(error))
            return Fetched(failed=1)
        middle = len(item_ids) // 2
        first = await fetch_objects(ctx, object_type, item_ids[:middle], outcome, properties)
        second = await fetch_objects(ctx, object_type, item_ids[middle:], outcome, properties)
        return Fetched(
            [*first.items, *second.items],
            [*first.not_found, *second.not_found],
            first.failed + second.failed,
        )
    not_found = list(response.not_found or [])
    outcome.gone.update(not_found)
    items = list(response.items)
    answered = {*not_found, *(item.id for item in items)}
    ignored = [item_id for item_id in item_ids if item_id not in answered]
    if ignored:
        outcome.fail_batch(
            ctx,
            ignored,
            f"{object_type}/get returned {len(ignored)} requested id(s) neither in list "
            "nor in notFound",
        )
    return Fetched(items, not_found, failed=len(ignored))


@dataclass
class ItemOutcome:
    """What happened to individual items while applying a plan."""

    failed: dict[str, str] = field(default_factory=dict)
    gone: set[str] = field(default_factory=set)

    def fail_item(self, ctx: SyncContext, item_id: str, message: str) -> None:
        ctx.record_error(message, item_id=item_id)
        self.failed[item_id] = message

    def fail_batch(self, ctx: SyncContext, item_ids: Iterable[str], message: str) -> None:
        ctx.record_error(message)
        self.failed.update(dict.fromkeys(item_ids, message))


def settle_pending(
    ctx: SyncContext, data_type: str, outcome: ItemOutcome, retried: Iterable[str]
) -> None:
    """Drop retried ids that no longer fail and record the failures; call in a transaction."""
    account_id = ctx.account_id
    ctx.state.clear_pending(
        account_id, data_type, [item_id for item_id in retried if item_id not in outcome.failed]
    )
    for item_id, message in outcome.failed.items():
        ctx.state.add_pending(account_id, data_type, item_id, message)
    ctx.stats.pending = len(ctx.state.pending_ids(account_id, data_type))
