"""Container exclusions shared by the mail, contacts and calendars syncers.

When exclusions are configured, or were in force on the last run, ``plan()``
fetches the containers and builds a ``ContainerFilter``. Then:

- new objects only in excluded containers are dropped from the plan
  (``screen_missing``), and the fetch path filters again for objects moved since;
- with ``allow_delete``, stored objects that became excluded are tombstoned
  (``remove_excluded``); the normal grace period and purge follow;
- the excluded container ids are stored (the ``_<type>_exclusions`` row of
  ``sync_state``). A container excluded last run but not now means ``/changes``
  will never mention its objects, so the syncer lists everything instead.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from jmap.core.errors import JMAPError
from jmap.models.responses import GetResponse

from jmapvault.config import ProfileConfig
from jmapvault.container_filter import ContainerFilter, container_entries
from jmapvault.engine import SyncContext
from jmapvault.errors import reraise_if_authentication_failure

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ContainerKind:
    data_type: str
    object_type: str
    container_type: str
    membership_key: str
    hierarchical: bool
    plural: str
    rules: Callable[[ProfileConfig], tuple[list[str], list[str]]]

    @property
    def state_key(self) -> str:
        return f"_{self.data_type}_exclusions"


@dataclass
class Exclusions:
    filter: ContainerFilter
    fetched: GetResponse[Any]
    reincluded: bool
    skipped_ids: list[str] = field(default_factory=list)
    to_remove: int = 0


async def plan_exclusions(ctx: SyncContext, kind: ContainerKind) -> Exclusions | None:
    """The exclusions for this run, or ``None`` when none apply now or last run."""
    patterns, roles = kind.rules(ctx.profile)
    previous = stored_exclusions(ctx, kind)
    if not (patterns or roles or previous):
        return None
    fetched = await ctx.client.call(
        f"{kind.container_type}/get", {"ids": None}, account_id=ctx.account_id
    )
    container_filter = ContainerFilter(
        patterns, roles, container_entries(fetched.items), hierarchical=kind.hierarchical
    )
    for rule in container_filter.unused_rules():
        logger.warning(
            "exclusion %s matches none of the %s",
            rule,
            kind.plural,
            extra={"account": ctx.account_id, "data_type": kind.data_type},
        )
    existing = {container.id for container in fetched.items}
    exclusions = Exclusions(
        container_filter,
        fetched,
        reincluded=bool((previous & existing) - container_filter.excluded_ids),
    )
    if ctx.profile.allow_delete:
        exclusions.to_remove = len(excluded_live_ids(ctx, kind, container_filter))
    if exclusions.reincluded:
        ctx.reporter.log(
            f"{ctx.account_id} {kind.data_type}: some {kind.plural} are no longer excluded; "
            "listing everything to fetch their content"
        )
    return exclusions


async def screen_missing(
    ctx: SyncContext,
    kind: ContainerKind,
    exclusions: Exclusions,
    missing_ids: list[str],
    page_size: int,
    *,
    with_size: bool = False,
) -> tuple[list[str], int] | None:
    """The missing ids not only in excluded containers, and their summed ``size``.

    Records the dropped ids in ``exclusions.skipped_ids``. Returns ``None`` when the
    lookup fails; the fetch path filters on its own.
    """
    container_filter = exclusions.filter
    if not container_filter.excluded_ids or not missing_ids:
        return None
    properties = ["id", kind.membership_key, *(["size"] if with_size else [])]
    skipped: set[str] = set()
    total = 0
    try:
        for start in range(0, len(missing_ids), page_size):
            response = await ctx.client.call(
                f"{kind.object_type}/get",
                {"ids": missing_ids[start : start + page_size], "properties": properties},
                account_id=ctx.account_id,
            )
            for obj in response.items:
                wire = obj.to_wire()
                if container_filter.excludes(wire.get(kind.membership_key)):
                    skipped.add(wire["id"])
                else:
                    total += wire.get("size") or 0
    except JMAPError as error:
        reraise_if_authentication_failure(error)
        return None
    exclusions.skipped_ids = [i for i in missing_ids if i in skipped]
    return [i for i in missing_ids if i not in skipped], total


def excludes(exclusions: Exclusions | None, membership: Any) -> bool:
    return exclusions is not None and exclusions.filter.excludes(membership)


def excluded_live_ids(
    ctx: SyncContext, kind: ContainerKind, container_filter: ContainerFilter
) -> list[str]:
    if not container_filter.excluded_ids:
        return []
    return [
        item.item_id
        for item in ctx.state.live_items(ctx.account_id, kind.object_type)
        if container_filter.excludes(item.meta.get(kind.membership_key))
    ]


def remove_excluded(ctx: SyncContext, kind: ContainerKind, exclusions: Exclusions | None) -> int:
    """With ``allow_delete``, tombstone stored objects that are now excluded; call in a
    transaction. Returns how many were tombstoned."""
    if exclusions is None or not ctx.profile.allow_delete:
        return 0
    removed = ctx.state.tombstone_items(
        ctx.account_id, kind.object_type, excluded_live_ids(ctx, kind, exclusions.filter)
    )
    ctx.stats.excluded += removed
    return removed


def record_exclusions(
    ctx: SyncContext, kind: ContainerKind, exclusions: Exclusions | None, *, settled: bool
) -> None:
    """Store the excluded ids; call in the run's final transaction.

    ``settled`` is false after a listing whose state could not be stored: the old ids
    are then kept so a re-inclusion lists again next run.
    """
    if exclusions is None or (exclusions.reincluded and not settled):
        return
    ctx.state.set_sync_state(
        ctx.account_id, kind.state_key, json.dumps(sorted(exclusions.filter.excluded_ids))
    )


def stored_exclusions(ctx: SyncContext, kind: ContainerKind) -> set[str]:
    stored = ctx.state.get_sync_state(ctx.account_id, kind.state_key)
    if not stored:
        return set()
    try:
        return set(json.loads(stored))
    except ValueError:
        return set()


def summary_parts(kind: ContainerKind, exclusions: Exclusions | None) -> list[str]:
    if exclusions is None:
        return []
    parts = []
    if exclusions.skipped_ids:
        parts.append(f"{len(exclusions.skipped_ids)} skipped (excluded {kind.plural})")
    if exclusions.to_remove:
        parts.append(f"{exclusions.to_remove} to remove (excluded {kind.plural})")
    if exclusions.filter.active:
        parts.append(f"{len(exclusions.filter.excluded_ids)} {kind.plural} excluded")
    return parts


def summary_prefix(exclusions: Exclusions | None) -> str:
    return "exclusions changed, full listing: " if exclusions and exclusions.reincluded else ""
