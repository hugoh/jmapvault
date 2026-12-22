from dataclasses import dataclass, field
from typing import Any

from jmap.core.errors import JMAPError
from jmap.models.sieve import SieveScript

from jmapvault.engine import Plan, SyncContext, describe_error
from jmapvault.errors import JmapvaultError, reraise_if_authentication_failure
from jmapvault.retry import download_blob_to
from jmapvault.store import json_bytes, write_bytes_if_changed
from jmapvault.syncers.retire import live_items_among, purge_expired, trash_files

SCRIPT_STATE = "SieveScript"


@dataclass
class SievePlan(Plan):
    scripts: list[SieveScript] = field(default_factory=list)
    download_ids: list[str] = field(default_factory=list)
    destroyed_ids: list[str] = field(default_factory=list)


class SieveSyncer:
    """Sieve scripts (RFC 9661): always a full listing, since there is no ``/changes``.

    Blobs are immutable, so a script is downloaded only when its ``blobId`` differs
    from the stored one or its file is missing.
    """

    data_type = "sieve"
    object_type = SCRIPT_STATE
    capabilities = ("urn:ietf:params:jmap:sieve",)

    async def plan(self, ctx: SyncContext) -> SievePlan:
        response = await ctx.client.call(
            "SieveScript/get", {"ids": None}, account_id=ctx.account_id
        )
        scripts = sorted(response.items, key=lambda script: script.id or "")
        listed = {script.id for script in scripts}
        plan = SievePlan(
            count=0,
            summary="",
            scripts=scripts,
            download_ids=[s.id for s in scripts if s.id and self._needs_download(ctx, s)],
            destroyed_ids=sorted(ctx.state.live_item_ids(ctx.account_id, SCRIPT_STATE) - listed),
        )
        plan.count = len(plan.download_ids)
        plan.summary = f"{plan.count} new or changed, {len(plan.destroyed_ids)} deleted"
        return plan

    def _needs_download(self, ctx: SyncContext, script: SieveScript) -> bool:
        assert script.id is not None
        item = ctx.state.get_item(ctx.account_id, SCRIPT_STATE, script.id)
        return (
            item is None
            or item.deleted_at is not None
            or item.meta.get("blobId") != script.blob_id
            or not ctx.store.absolute(item.path).exists()
        )

    async def apply(self, ctx: SyncContext, plan: Plan) -> None:
        assert isinstance(plan, SievePlan)
        ctx.reporter.start(self.data_type, len(plan.download_ids))
        try:
            for script in plan.scripts:
                assert script.id is not None
                if script.id in plan.download_ids:
                    await self._download(ctx, script)
                    ctx.reporter.advance(self.data_type)
                else:
                    self._refresh_meta(ctx, script)
        finally:
            ctx.reporter.finish(self.data_type)
        doomed = live_items_among(ctx, SCRIPT_STATE, plan.destroyed_ids)
        with ctx.state.transaction():
            ctx.stats.deleted += ctx.state.tombstone_items(
                ctx.account_id, SCRIPT_STATE, plan.destroyed_ids
            )
        if ctx.profile.allow_delete:
            purge_expired(ctx, SCRIPT_STATE)
        else:
            trash_files(ctx, doomed)
        self._write_index(ctx, plan.scripts)

    async def _download(self, ctx: SyncContext, script: SieveScript) -> None:
        assert script.id is not None
        try:
            if script.blob_id is None:
                raise ValueError("script has no blobId")
            async with ctx.limiter:
                blob = await download_blob_to(
                    ctx.client,
                    ctx.profile.retries,
                    script.blob_id,
                    name=f"{script.id}.sieve",
                    content_type="application/sieve",
                    account_id=ctx.account_id,
                    directory=ctx.store.temp_dir(ctx.account_id, "sieve"),
                )
            path = ctx.store.sieve_path(ctx.account_id, script.id)
            try:
                ctx.store.replace_file(blob.path, path)
            except BaseException:
                blob.discard()
                raise
        except (JMAPError, JmapvaultError, ValueError, OSError) as error:
            reraise_if_authentication_failure(error)
            ctx.record_error(describe_error(error), item_id=script.id)
            return
        existing = ctx.state.get_item(ctx.account_id, SCRIPT_STATE, script.id)
        if existing is None or existing.deleted_at is not None:
            ctx.stats.new += 1
        else:
            ctx.stats.updated += 1
        ctx.stats.bytes += blob.size
        with ctx.state.transaction():
            ctx.state.upsert_item(
                ctx.account_id,
                SCRIPT_STATE,
                script.id,
                path=path,
                sha256=blob.sha256,
                meta=_meta(script),
            )

    def _refresh_meta(self, ctx: SyncContext, script: SieveScript) -> None:
        assert script.id is not None
        item = ctx.state.get_item(ctx.account_id, SCRIPT_STATE, script.id)
        if item is None or item.meta == _meta(script):
            return
        with ctx.state.transaction():
            ctx.state.upsert_item(
                ctx.account_id,
                SCRIPT_STATE,
                script.id,
                path=item.path,
                sha256=item.sha256,
                meta=_meta(script),
            )

    def _write_index(self, ctx: SyncContext, scripts: list[SieveScript]) -> None:
        rows = []
        for script in scripts:
            assert script.id is not None
            item = ctx.state.get_item(ctx.account_id, SCRIPT_STATE, script.id)
            digest = item.sha256 if item and item.deleted_at is None else None
            rows.append({**_meta(script), "id": script.id, "sha256": digest})
        path = ctx.store.container_index_path(ctx.account_id, "sieve", "scripts")
        write_bytes_if_changed(ctx.store.absolute(path), json_bytes(rows))


def _meta(script: SieveScript) -> dict[str, Any]:
    return {"name": script.name, "isActive": bool(script.is_active), "blobId": script.blob_id}
