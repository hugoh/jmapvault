"""Shared sync for JMAP types made of mutable JSON objects held in containers.

Contacts (``ContactCard`` in ``AddressBook``) and calendars (``CalendarEvent`` in
``Calendar``) work the same way: the container list is rewritten when it changes,
objects are listed in full on the first run and on resync, followed through
``/changes`` otherwise, and each is stored as native JSON plus an optional export
next to it. An object may sit in several containers; its files live under the first
container id in sorted order and ``meta`` records them all.
"""

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from jmap.core.errors import JMAPError

from jmapvault.changes import ChangeSet, ResyncRequired, collect_changes
from jmapvault.engine import Plan, SyncContext, describe_error
from jmapvault.errors import reraise_if_authentication_failure
from jmapvault.state import Item
from jmapvault.store import json_bytes, write_bytes_if_changed
from jmapvault.syncers.consistency import ItemOutcome, list_everything, settle_pending
from jmapvault.syncers.retire import (
    expired_tombstones,
    item_files,
    live_items_among,
    purge_expired,
    trash_files,
)

MAX_PAGE_SIZE = 500


@dataclass
class ObjectsPlan(Plan):
    object_state: str | None = None
    missing_ids: list[str] = field(default_factory=list)
    refresh_ids: list[str] = field(default_factory=list)
    destroyed_ids: list[str] = field(default_factory=list)
    pending_ids: list[str] = field(default_factory=list)
    container_state: str | None = None
    containers_changed: bool = True
    resync: bool = False
    listing: bool = False
    purgeable: int = 0

    @property
    def fetch_ids(self) -> list[str]:
        return [*self.missing_ids, *self.refresh_ids]


class ObjectSyncer:
    """Subclasses name the JMAP types and say where files go and how exports are made.

    An updated object is fetched again and rewritten. A resync
    (``cannotCalculateChanges``) lists every id and refetches them all, because the
    listing alone says nothing about content changes. Ids pending from earlier runs
    are retried first (see ``syncers.consistency``), and when an export is enabled,
    live objects without their export file are refetched so it gets written.
    """

    data_type: str
    capabilities: tuple[str, ...]
    object_type: str
    container_type: str
    container_ids_key: str
    container_index_name: str
    export_suffix: str

    def __init__(self, page_size: int | None = None) -> None:
        self._page_size = page_size

    def object_path(
        self, ctx: SyncContext, container_id: str, object_id: str, *, suffix: str = ".json"
    ) -> str:
        raise NotImplementedError

    def wants_export(self, ctx: SyncContext) -> bool:
        raise NotImplementedError

    def render_export(self, wire: dict[str, Any]) -> bytes:
        raise NotImplementedError

    def _page_size_for(self, ctx: SyncContext) -> int:
        return self._page_size or min(ctx.client.session.limits.max_objects_in_get, MAX_PAGE_SIZE)

    async def plan(self, ctx: SyncContext) -> ObjectsPlan:
        since = ctx.state.get_sync_state(ctx.account_id, self.object_type)
        if since is None:
            return self._finish_plan(ctx, await self._plan_listing(ctx))
        try:
            changes = await collect_changes(
                ctx.client, ctx.account_id, self.object_type, since, self._page_size_for(ctx)
            )
        except ResyncRequired:
            ctx.reporter.log(
                f"{ctx.account_id} {self.data_type}: server cannot calculate changes since "
                f"{since}; resyncing from a full listing"
            )
            plan = await self._plan_listing(ctx)
            plan.resync = True
            return self._finish_plan(ctx, plan)
        return self._finish_plan(ctx, await self._plan_incremental(ctx, changes))

    def _finish_plan(self, ctx: SyncContext, plan: ObjectsPlan) -> ObjectsPlan:
        if ctx.profile.allow_delete:
            plan.purgeable = len(expired_tombstones(ctx, self.object_type))
        plan.count = len(plan.missing_ids)
        parts = [
            f"{len(plan.missing_ids)} new",
            f"{len(plan.refresh_ids)} updated",
            f"{len(plan.destroyed_ids)} deleted",
        ]
        if plan.pending_ids:
            parts.append(f"{len(plan.pending_ids)} retried")
        if plan.purgeable:
            parts.append(f"{plan.purgeable} to purge")
        plan.summary = ("resync: " if plan.resync else "") + ", ".join(parts)
        return plan

    async def _plan_incremental(self, ctx: SyncContext, changes: ChangeSet) -> ObjectsPlan:
        pending = ctx.state.pending_ids(ctx.account_id, self.object_type)
        touched = dict.fromkeys(
            [*pending, *changes.created, *changes.updated, *self._missing_exports(ctx)]
        )
        missing: list[str] = []
        refresh: list[str] = []
        for object_id in touched:
            if object_id not in changes.destroyed:
                (refresh if self._is_present(ctx, object_id) else missing).append(object_id)
        plan = ObjectsPlan(
            count=0,
            summary="",
            object_state=changes.new_state,
            missing_ids=missing,
            refresh_ids=refresh,
            destroyed_ids=list(changes.destroyed),
            pending_ids=pending,
        )
        await self._plan_containers(ctx, plan)
        return plan

    async def _plan_containers(self, ctx: SyncContext, plan: ObjectsPlan) -> None:
        since = ctx.state.get_sync_state(ctx.account_id, self.container_type)
        index = ctx.store.absolute(self._containers_path(ctx))
        if since is None or not index.exists():
            return
        try:
            changes = await collect_changes(
                ctx.client, ctx.account_id, self.container_type, since, self._page_size_for(ctx)
            )
        except ResyncRequired:
            return
        plan.containers_changed = not changes.is_empty
        plan.container_state = changes.new_state

    async def _plan_listing(self, ctx: SyncContext) -> ObjectsPlan:
        pending = ctx.state.pending_ids(ctx.account_id, self.object_type)
        listed = await list_everything(ctx, self.object_type, self._page_size_for(ctx), {}, pending)
        live = {
            item.item_id: item for item in ctx.state.live_items(ctx.account_id, self.object_type)
        }
        present = [i for i in listed.ids if self._item_present(ctx, live.get(i))]
        present_set = set(present)
        return ObjectsPlan(
            count=0,
            summary="",
            object_state=listed.state,
            missing_ids=[i for i in listed.ids if i not in present_set],
            refresh_ids=present,
            destroyed_ids=listed.gone,
            pending_ids=pending,
            listing=True,
        )

    def _missing_exports(self, ctx: SyncContext) -> list[str]:
        if not self.wants_export(ctx):
            return []
        return [
            item.item_id
            for item in ctx.state.live_items(ctx.account_id, self.object_type)
            if not self._has_export(item)
        ]

    def _has_export(self, item: Item) -> bool:
        return any(path.endswith(self.export_suffix) for path in item_files(item))

    def _is_present(self, ctx: SyncContext, object_id: str) -> bool:
        item = ctx.state.get_item(ctx.account_id, self.object_type, object_id)
        return self._item_present(ctx, item)

    def _item_present(self, ctx: SyncContext, item: Item | None) -> bool:
        if item is None or item.deleted_at is not None:
            return False
        files = item_files(item)
        if not all(ctx.store.absolute(path).exists() for path in files):
            return False
        return not self.wants_export(ctx) or self._has_export(item)

    def _containers_path(self, ctx: SyncContext) -> str:
        return ctx.store.container_index_path(
            ctx.account_id, self.data_type, self.container_index_name
        )

    async def apply(self, ctx: SyncContext, plan: Plan) -> None:
        assert isinstance(plan, ObjectsPlan)
        container_state = plan.container_state
        if plan.containers_changed:
            container_state = await self._write_containers(ctx)
        fetch_ids = plan.fetch_ids
        ctx.reporter.start(self.data_type, len(fetch_ids))
        outcome = ItemOutcome()
        try:
            page_size = self._page_size_for(ctx)
            for start in range(0, len(fetch_ids), page_size):
                await self._fetch_batch(ctx, fetch_ids[start : start + page_size], outcome)
        finally:
            ctx.reporter.finish(self.data_type)
        destroyed_ids = [*plan.destroyed_ids, *sorted(outcome.gone)]
        doomed = live_items_among(ctx, self.object_type, destroyed_ids)
        with ctx.state.transaction():
            ctx.stats.deleted += ctx.state.tombstone_items(
                ctx.account_id, self.object_type, destroyed_ids
            )
            settle_pending(ctx, self.object_type, outcome, plan.pending_ids)
            if plan.object_state:
                ctx.state.set_sync_state(ctx.account_id, self.object_type, plan.object_state)
            if container_state:
                ctx.state.set_sync_state(ctx.account_id, self.container_type, container_state)
        if ctx.profile.allow_delete:
            purge_expired(ctx, self.object_type)
        else:
            trash_files(ctx, doomed)

    async def _write_containers(self, ctx: SyncContext) -> str | None:
        try:
            response = await ctx.client.call(
                f"{self.container_type}/get", {"ids": None}, account_id=ctx.account_id
            )
        except JMAPError as error:
            reraise_if_authentication_failure(error)
            ctx.record_error(describe_error(error))
            return None
        containers = sorted((c.to_wire() for c in response.items), key=lambda c: c["id"])
        write_bytes_if_changed(
            ctx.store.absolute(self._containers_path(ctx)), json_bytes(containers)
        )
        return response.state

    async def _fetch_batch(
        self, ctx: SyncContext, object_ids: list[str], outcome: ItemOutcome
    ) -> None:
        try:
            response = await ctx.client.call(
                f"{self.object_type}/get", {"ids": object_ids}, account_id=ctx.account_id
            )
        except JMAPError as error:
            reraise_if_authentication_failure(error)
            outcome.fail_batch(ctx, object_ids, describe_error(error))
            ctx.reporter.advance(self.data_type, len(object_ids))
            return
        not_found = response.not_found or []
        outcome.gone.update(not_found)
        ctx.reporter.advance(self.data_type, len(not_found))
        stored: list[tuple[str, str, str, dict[str, Any]]] = []
        for obj in response.items:
            assert obj.id is not None
            try:
                stored.append(self._write_object(ctx, obj.id, obj.to_wire()))
            except Exception as error:
                outcome.fail_item(ctx, obj.id, describe_error(error))
            ctx.reporter.advance(self.data_type)
        with ctx.state.transaction():
            for object_id, path, digest, meta in stored:
                ctx.state.upsert_item(
                    ctx.account_id, self.object_type, object_id, path=path, sha256=digest, meta=meta
                )

    def _write_object(
        self, ctx: SyncContext, object_id: str, wire: dict[str, Any]
    ) -> tuple[str, str, str, dict[str, Any]]:
        """Write the JSON, then the export; an export failure only costs the export.

        The JSON is still recorded so ``items`` matches what is on disk; a missing
        export is written again by a later run (see ``_missing_exports``).
        """
        container_ids = sorted(
            key for key, member in wire.get(self.container_ids_key, {}).items() if member
        )
        if not container_ids:
            raise ValueError(f"{self.data_type} object belongs to no container")
        data = json_bytes(wire)
        digest = sha256(data).hexdigest()
        export = self._render_export(ctx, object_id, wire)
        path = self.object_path(ctx, container_ids[0], object_id)
        files = [path]
        write_bytes_if_changed(ctx.store.absolute(path), data)
        if export is not None:
            export_path = self.object_path(
                ctx, container_ids[0], object_id, suffix=self.export_suffix
            )
            try:
                write_bytes_if_changed(ctx.store.absolute(export_path), export)
            except OSError as error:
                ctx.record_error(f"export not written: {describe_error(error)}", item_id=object_id)
            else:
                files.append(export_path)
        existing = ctx.state.get_item(ctx.account_id, self.object_type, object_id)
        self._remove_relocated(ctx, existing, files)
        if existing is None or existing.deleted_at is not None:
            ctx.stats.new += 1
        elif existing.sha256 != digest:
            ctx.stats.updated += 1
        ctx.stats.bytes += len(data)
        meta = {self.container_ids_key: container_ids, "uid": wire.get("uid"), "files": files}
        return object_id, path, digest, meta

    def _render_export(
        self, ctx: SyncContext, object_id: str, wire: dict[str, Any]
    ) -> bytes | None:
        if not self.wants_export(ctx):
            return None
        try:
            return self.render_export(wire)
        except Exception as error:
            ctx.record_error(f"export not written: {describe_error(error)}", item_id=object_id)
            return None

    @staticmethod
    def _remove_relocated(ctx: SyncContext, existing: Item | None, files: list[str]) -> None:
        if existing is None or existing.deleted_at is not None:
            return
        for stale in set(item_files(existing)) - set(files):
            ctx.store.delete_file(stale)
