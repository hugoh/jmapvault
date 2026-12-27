"""Shared sync for JMAP types made of mutable JSON objects held in containers.

Contacts (``ContactCard`` in ``AddressBook``) and calendars (``CalendarEvent`` in
``Calendar``) work the same way: they are planned as in ``syncers.planning``, and
each object is stored as native JSON, with the blobs it refers to (photos,
attachments) and an optional export next to it. An object
may sit in several containers; its files live under the first container id in
sorted order and ``meta`` records them all.
"""

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

import anyio
from jmap.core.errors import JMAPError
from jmap.models.responses import GetResponse

from jmapvault.blobrefs import blob_references
from jmapvault.engine import SyncContext, describe_error
from jmapvault.errors import main_failure, reraise_if_authentication_failure
from jmapvault.retry import download_blob_to
from jmapvault.state import Item
from jmapvault.store import json_bytes, write_bytes_if_changed
from jmapvault.syncers.consistency import ItemOutcome, fetch_objects, settle_pending
from jmapvault.syncers.container_index import write_container_index
from jmapvault.syncers.exclusions import (
    Exclusions,
    excludes,
    record_exclusions,
    remove_excluded,
)
from jmapvault.syncers.planning import PlannedSyncer, SyncPlan
from jmapvault.syncers.retire import (
    item_files,
    live_items_among,
    purge_expired,
    trash_files,
)

BLOB_SUFFIX = "blob"


@dataclass
class _Blobs:
    """An object's blobs: ``stored`` maps blob ids to the ``path`` and ``sha256`` on disk."""

    stored: dict[str, dict[str, str]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)


class ObjectSyncer(PlannedSyncer):
    """Subclasses name the JMAP types and say where files go and how exports are made.

    An updated object is fetched again and rewritten. A resync
    (``cannotCalculateChanges``) lists every id and refetches them all, because the
    listing alone says nothing about content changes. Ids pending from earlier runs
    are retried first (see ``syncers.consistency``), and when an export is enabled,
    live objects without their export file are refetched so it gets written. So are
    objects with a blob missing, or stored before blobs were.

    Objects only in containers excluded by ``kind.rules`` are not written; ones
    already stored keep their files, and only their recorded membership follows the
    server, which is what ``remove_excluded`` goes by (see ``syncers.exclusions``).
    """

    plan_type = SyncPlan
    capabilities: tuple[str, ...]
    export_suffix: str

    def object_path(
        self, ctx: SyncContext, container_id: str, object_id: str, *, suffix: str = ".json"
    ) -> str:
        raise NotImplementedError

    def wants_export(self, ctx: SyncContext) -> bool:
        raise NotImplementedError

    def render_export(self, wire: dict[str, Any]) -> bytes:
        raise NotImplementedError

    def extra_ids(self, ctx: SyncContext, exclusions: Exclusions | None) -> list[str]:
        """Live objects without their export or blobs; excluded ones are left as they are."""
        return [
            item.item_id
            for item in ctx.state.live_items(ctx.account_id, self.kind.object_type)
            if not self._is_complete(ctx, item)
            and not excludes(exclusions, item.meta.get(self.kind.membership_key))
        ]

    def _is_complete(self, ctx: SyncContext, item: Item) -> bool:
        if "blobs" not in item.meta or item.meta.get("missingBlobs"):
            return False
        return not self.wants_export(ctx) or self._has_export(item)

    def _has_export(self, item: Item) -> bool:
        return any(path.endswith(self.export_suffix) for path in item_files(item))

    async def screen(self, ctx: SyncContext, plan: SyncPlan, exclusions: Exclusions) -> None:
        """Screen new objects only: a stored one is fetched, to record a move."""
        stored = [i for i in plan.missing_ids if self._stored(ctx, i)]
        known = set(stored)
        plan.missing_ids = [i for i in plan.missing_ids if i not in known]
        await super().screen(ctx, plan, exclusions)
        plan.missing_ids = [*stored, *plan.missing_ids]

    def _stored(self, ctx: SyncContext, object_id: str) -> Item | None:
        item = ctx.state.get_item(ctx.account_id, self.kind.object_type, object_id)
        return item if item is not None and item.deleted_at is None else None

    def item_present(self, ctx: SyncContext, item: Item | None) -> bool:
        if item is None or item.deleted_at is not None:
            return False
        files = item_files(item)
        if not all(ctx.store.absolute(path).exists() for path in files):
            return False
        return self._is_complete(ctx, item)

    async def apply(self, ctx: SyncContext, plan: SyncPlan) -> None:
        container_state = plan.container_state
        exclusions = plan.exclusions
        if plan.containers_changed:
            container_state = await self._write_containers(
                ctx, exclusions.fetched if exclusions else None
            )
        fetch_ids = [*plan.missing_ids, *plan.refresh_ids]
        ctx.reporter.start(self.data_type, len(fetch_ids))
        if exclusions is not None:
            ctx.stats.excluded += len(exclusions.skipped_ids)
        outcome = ItemOutcome()
        try:
            page_size = self._page_size_for(ctx)
            for start in range(0, len(fetch_ids), page_size):
                await self._fetch_batch(
                    ctx, fetch_ids[start : start + page_size], outcome, exclusions
                )
        finally:
            ctx.reporter.finish(self.data_type)
        destroyed_ids = [*plan.destroyed_ids, *sorted(outcome.gone)]
        doomed = live_items_among(ctx, self.kind.object_type, destroyed_ids)
        with ctx.state.transaction():
            ctx.stats.deleted += ctx.state.tombstone_items(
                ctx.account_id, self.kind.object_type, destroyed_ids
            )
            remove_excluded(ctx, self.kind, exclusions)
            settle_pending(ctx, self.kind.object_type, outcome, plan.pending_ids)
            if plan.state:
                ctx.state.set_sync_state(ctx.account_id, self.kind.object_type, plan.state)
            if container_state:
                ctx.state.set_sync_state(ctx.account_id, self.kind.container_type, container_state)
            record_exclusions(ctx, self.kind, exclusions, settled=plan.state is not None)
        if ctx.profile.allow_delete:
            purge_expired(ctx, self.kind.object_type)
        else:
            trash_files(ctx, doomed)

    async def _write_containers(
        self, ctx: SyncContext, fetched: GetResponse[Any] | None
    ) -> str | None:
        response = fetched
        if response is None:
            try:
                response = await ctx.client.call(
                    f"{self.kind.container_type}/get", {"ids": None}, account_id=ctx.account_id
                )
            except JMAPError as error:
                reraise_if_authentication_failure(error)
                ctx.record_error(describe_error(error))
                return None
        containers = sorted((c.to_wire() for c in response.items), key=lambda c: c["id"])
        write_container_index(ctx, self.container_index_name, containers)
        return response.state

    async def _fetch_batch(
        self,
        ctx: SyncContext,
        object_ids: list[str],
        outcome: ItemOutcome,
        exclusions: Exclusions | None,
    ) -> None:
        fetched = await fetch_objects(ctx, self.kind.object_type, object_ids, outcome)
        ctx.reporter.advance(self.data_type, len(fetched.not_found) + fetched.failed)
        stored: list[tuple[str, str, str | None, dict[str, Any]]] = []
        blobs = await self._fetch_blobs(
            ctx,
            {
                obj.id: wire
                for obj in fetched.items
                if not excludes(exclusions, (wire := obj.to_wire()).get(self.kind.membership_key))
            },
        )
        for obj in fetched.items:
            assert obj.id is not None
            wire = obj.to_wire()
            if excludes(exclusions, wire.get(self.kind.membership_key)):
                existing = self._stored(ctx, obj.id)
                if existing is None:
                    ctx.stats.excluded += 1
                else:
                    meta = {**existing.meta, self.kind.membership_key: self._container_ids(wire)}
                    stored.append((obj.id, existing.path, existing.sha256, meta))
                ctx.reporter.advance(self.data_type)
                continue
            try:
                stored.append(self._write_object(ctx, obj.id, wire, blobs[obj.id]))
            except Exception as error:
                outcome.fail_item(ctx, obj.id, describe_error(error))
            ctx.reporter.advance(self.data_type)
        with ctx.state.transaction():
            for object_id, path, digest, meta in stored:
                ctx.state.upsert_item(
                    ctx.account_id,
                    self.kind.object_type,
                    object_id,
                    path=path,
                    sha256=digest,
                    meta=meta,
                )

    async def _fetch_blobs(
        self, ctx: SyncContext, wires: dict[str, dict[str, Any]]
    ) -> dict[str, _Blobs]:
        """Store the blobs the objects refer to, reusing the copies of blob ids already known."""
        found = {object_id: _Blobs() for object_id in wires}
        try:
            async with anyio.create_task_group() as group:
                for object_id, wire in wires.items():
                    container_ids = self._container_ids(wire)
                    if not container_ids:
                        continue
                    for blob_id, media_type in blob_references(wire).items():
                        group.start_soon(
                            self._fetch_blob,
                            ctx,
                            (container_ids[0], object_id, blob_id),
                            media_type,
                            found[object_id],
                        )
        except BaseExceptionGroup as failures:
            raise main_failure(failures) from failures
        return found

    async def _fetch_blob(
        self,
        ctx: SyncContext,
        key: tuple[str, str, str],
        media_type: str | None,
        blobs: _Blobs,
    ) -> None:
        container_id, object_id, blob_id = key
        try:
            known = self._known_blob(ctx, object_id, blob_id)
            if known is not None:
                digest = known["sha256"]
                path = self._blob_path(ctx, container_id, object_id, digest)
                if path != known["path"]:
                    data = ctx.store.absolute(known["path"]).read_bytes()
                    write_bytes_if_changed(ctx.store.absolute(path), data)
            else:
                async with ctx.limiter:
                    blob = await download_blob_to(
                        ctx.client,
                        ctx.profile.retries,
                        blob_id,
                        name="blob",
                        content_type=media_type or "application/octet-stream",
                        account_id=ctx.account_id,
                        directory=ctx.store.temp_dir(ctx.account_id, self.data_type),
                    )
                digest = blob.sha256
                path = self._blob_path(ctx, container_id, object_id, digest)
                ctx.store.replace_file(blob.path, path)
                ctx.stats.bytes += blob.size
        except Exception as error:
            reraise_if_authentication_failure(error)
            ctx.record_error(
                f"blob {blob_id} not saved: {describe_error(error)}", item_id=object_id
            )
            blobs.missing.append(blob_id)
            return
        blobs.stored[blob_id] = {"path": path, "sha256": digest}

    def _blob_path(self, ctx: SyncContext, container_id: str, object_id: str, digest: str) -> str:
        suffix = f".{digest}.{BLOB_SUFFIX}"
        return self.object_path(ctx, container_id, object_id, suffix=suffix)

    def _known_blob(self, ctx: SyncContext, object_id: str, blob_id: str) -> dict[str, str] | None:
        item = self._stored(ctx, object_id)
        known = (item.meta.get("blobs") or {}).get(blob_id) if item else None
        return known if known and ctx.store.absolute(known["path"]).is_file() else None

    def _container_ids(self, wire: dict[str, Any]) -> list[str]:
        membership = wire.get(self.kind.membership_key) or {}
        return sorted(key for key, member in membership.items() if member)

    def _write_object(
        self, ctx: SyncContext, object_id: str, wire: dict[str, Any], blobs: _Blobs
    ) -> tuple[str, str, str, dict[str, Any]]:
        """Write the JSON, then the export; an export failure only costs the export.

        The JSON is still recorded so ``items`` matches what is on disk; a missing
        export is written again by a later run (see ``extra_ids``).
        """
        container_ids = self._container_ids(wire)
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
        existing = ctx.state.get_item(ctx.account_id, self.kind.object_type, object_id)
        kept = blobs.stored
        if blobs.missing and existing is not None:
            # Until the new blobs are saved, the previous ones are the only copy there is.
            previous = existing.meta.get("blobs") or {}
            kept = {
                blob_id: blob
                for blob_id, blob in previous.items()
                if ctx.store.absolute(blob["path"]).is_file()
            } | kept
        files.extend(dict.fromkeys(blob["path"] for blob in kept.values()))
        self._remove_relocated(ctx, existing, files)
        if existing is None or existing.deleted_at is not None:
            ctx.stats.new += 1
        elif existing.sha256 != digest:
            ctx.stats.updated += 1
        ctx.stats.bytes += len(data)
        meta: dict[str, Any] = {
            self.kind.membership_key: container_ids,
            "uid": wire.get("uid"),
            "files": files,
            "blobs": kept,
        }
        if blobs.missing:
            meta["missingBlobs"] = sorted(blobs.missing)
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
        """Delete files recorded for the item that it no longer uses.

        This includes a tombstoned item coming back elsewhere: recording the new files
        drops the last reference to the old ones, so no purge would find them.
        """
        if existing is None:
            return
        for stale in set(item_files(existing)) - set(files):
            ctx.store.delete_file(stale)
