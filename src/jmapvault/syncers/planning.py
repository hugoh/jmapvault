"""Planning shared by the syncers that follow a JMAP type through ``/changes``.

Mail, contacts and calendars plan the same way: without a stored state, or when an
excluded container is included again, every id is listed; with one, ``/changes``
says what moved, and ``cannotCalculateChanges`` falls back to a listing (a resync).
Ids pending from earlier runs are retried first (see ``syncers.consistency``). Each
id to fetch is either missing (no usable copy stored) or present (to refresh), as
the subclass's ``item_present`` decides. The container list is rewritten when it
changed or its file is missing.
"""

from dataclasses import dataclass, field
from typing import Any, ClassVar

from jmapvault.changes import ChangeSet, ResyncRequired, collect_changes
from jmapvault.engine import Plan, SyncContext
from jmapvault.state import Item
from jmapvault.syncers.consistency import list_everything
from jmapvault.syncers.exclusions import (
    ContainerKind,
    Exclusions,
    excludes,
    plan_exclusions,
    screen_missing,
    summary_parts,
    summary_prefix,
)
from jmapvault.syncers.retire import expired_tombstones, item_files

MAX_PAGE_SIZE = 500


@dataclass
class SyncPlan(Plan):
    state: str | None = None
    missing_ids: list[str] = field(default_factory=list)
    refresh_ids: list[str] = field(default_factory=list)
    destroyed_ids: list[str] = field(default_factory=list)
    pending_ids: list[str] = field(default_factory=list)
    container_state: str | None = None
    containers_changed: bool = True
    listing: bool = False
    resync: bool = False
    purgeable: int = 0
    exclusions: Exclusions | None = None

    @property
    def is_noop(self) -> bool:
        return not (self.missing_ids or self.refresh_ids or self.destroyed_ids)


class PlannedSyncer:
    data_type: str
    kind: ContainerKind
    container_index_name: str
    plan_type: ClassVar[type[SyncPlan]] = SyncPlan
    listing_query: ClassVar[dict[str, Any]] = {}
    refreshes_in_listing_summary: ClassVar[bool] = True

    def __init__(self, page_size: int | None = None) -> None:
        self._page_size = page_size

    @property
    def object_type(self) -> str:
        return self.kind.object_type

    def item_present(self, ctx: SyncContext, item: Item | None) -> bool:
        raise NotImplementedError

    def extra_ids(self, ctx: SyncContext, exclusions: Exclusions | None) -> list[str]:
        """Stored ids to fetch again although ``/changes`` does not mention them."""
        return []

    def _damaged_ids(self, ctx: SyncContext, exclusions: Exclusions | None) -> list[str]:
        """Stored ids with a missing file, when repairing; ``/changes`` never lists them.

        Excluded items are left as they are, like everywhere else.
        """
        if not ctx.repair:
            return []
        damaged = [
            item.item_id
            for item in ctx.state.live_items(ctx.account_id, self.kind.object_type)
            if not all(ctx.store.absolute(path).is_file() for path in item_files(item))
            and not excludes(exclusions, item.meta.get(self.kind.membership_key))
        ]
        ctx.reporter.log(
            f"{ctx.account_id} {self.data_type}: {len(damaged)} stored items have missing files"
        )
        return damaged

    async def screen(self, ctx: SyncContext, plan: SyncPlan, exclusions: Exclusions) -> None:
        screened = await screen_missing(
            ctx, self.kind, exclusions, plan.missing_ids, self._page_size_for(ctx)
        )
        if screened is not None:
            plan.missing_ids = screened[0]

    def _page_size_for(self, ctx: SyncContext) -> int:
        return self._page_size or min(ctx.client.session.limits.max_objects_in_get, MAX_PAGE_SIZE)

    def _containers_path(self, ctx: SyncContext) -> str:
        return ctx.store.container_index_path(
            ctx.account_id, self.data_type, self.container_index_name
        )

    def _is_present(self, ctx: SyncContext, item_id: str) -> bool:
        item = ctx.state.get_item(ctx.account_id, self.kind.object_type, item_id)
        return self.item_present(ctx, item)

    async def plan(self, ctx: SyncContext) -> SyncPlan:
        exclusions = await plan_exclusions(ctx, self.kind)
        plan = await self._plan_items(ctx, exclusions)
        plan.exclusions = exclusions
        if exclusions is not None:
            await self.screen(ctx, plan, exclusions)
        return self._finish_plan(ctx, plan)

    async def _plan_items(self, ctx: SyncContext, exclusions: Exclusions | None) -> SyncPlan:
        since = ctx.state.get_sync_state(ctx.account_id, self.kind.object_type)
        if since is None or (exclusions is not None and exclusions.reincluded):
            return await self._plan_listing(ctx)
        try:
            changes = await collect_changes(
                ctx.client, ctx.account_id, self.kind.object_type, since, self._page_size_for(ctx)
            )
        except ResyncRequired:
            ctx.reporter.log(
                f"{ctx.account_id} {self.data_type}: server cannot calculate changes since "
                f"{since}; resyncing from a full listing"
            )
            plan = await self._plan_listing(ctx)
            plan.resync = True
            return plan
        return await self._plan_incremental(ctx, changes, exclusions)

    async def _plan_incremental(
        self, ctx: SyncContext, changes: ChangeSet, exclusions: Exclusions | None
    ) -> SyncPlan:
        pending = ctx.state.pending_ids(ctx.account_id, self.kind.object_type)
        touched = dict.fromkeys(
            [
                *pending,
                *changes.created,
                *changes.updated,
                *self.extra_ids(ctx, exclusions),
                *self._damaged_ids(ctx, exclusions),
            ]
        )
        missing: list[str] = []
        refresh: list[str] = []
        for item_id in touched:
            if item_id not in changes.destroyed:
                (refresh if self._is_present(ctx, item_id) else missing).append(item_id)
        plan = self.plan_type(
            count=0,
            summary="",
            state=changes.new_state,
            missing_ids=missing,
            refresh_ids=refresh,
            destroyed_ids=list(changes.destroyed),
            pending_ids=pending,
        )
        await self._plan_containers(ctx, plan)
        return plan

    async def _plan_containers(self, ctx: SyncContext, plan: SyncPlan) -> None:
        since = ctx.state.get_sync_state(ctx.account_id, self.kind.container_type)
        index = ctx.store.absolute(self._containers_path(ctx))
        if since is None or not index.exists():
            return
        try:
            changes = await collect_changes(
                ctx.client,
                ctx.account_id,
                self.kind.container_type,
                since,
                self._page_size_for(ctx),
            )
        except ResyncRequired:
            return
        plan.containers_changed = not changes.is_empty
        plan.container_state = changes.new_state

    async def _plan_listing(self, ctx: SyncContext) -> SyncPlan:
        object_type = self.kind.object_type
        pending = ctx.state.pending_ids(ctx.account_id, object_type)
        listed = await list_everything(
            ctx, object_type, self._page_size_for(ctx), self.listing_query, pending
        )
        live = {item.item_id: item for item in ctx.state.live_items(ctx.account_id, object_type)}
        present = [i for i in listed.ids if self.item_present(ctx, live.get(i))]
        present_set = set(present)
        return self.plan_type(
            count=0,
            summary="",
            state=listed.state,
            missing_ids=[i for i in listed.ids if i not in present_set],
            refresh_ids=present,
            destroyed_ids=listed.gone,
            pending_ids=pending,
            listing=True,
        )

    def _finish_plan(self, ctx: SyncContext, plan: SyncPlan) -> SyncPlan:
        if ctx.profile.allow_delete:
            plan.purgeable = len(expired_tombstones(ctx, self.kind.object_type))
        plan.count = len(plan.missing_ids)
        parts = [f"{len(plan.missing_ids)} new"]
        if self.refreshes_in_listing_summary or not plan.listing:
            parts.append(f"{len(plan.refresh_ids)} updated")
        parts.append(f"{len(plan.destroyed_ids)} deleted")
        if plan.pending_ids:
            parts.append(f"{len(plan.pending_ids)} retried")
        if plan.purgeable:
            parts.append(f"{plan.purgeable} to purge")
        parts.extend(summary_parts(self.kind, plan.exclusions))
        prefix = summary_prefix(plan.exclusions) or ("resync: " if plan.resync else "")
        plan.summary = prefix + ", ".join(parts)
        return plan
