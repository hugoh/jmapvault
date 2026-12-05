from dataclasses import dataclass, field
from functools import partial
from typing import Any

import anyio
from anyio import to_thread
from jmap.core.errors import JMAPError
from jmap.models.mail.objects import Email

from jmapvault.changes import ChangeSet, ResyncRequired, collect_changes
from jmapvault.engine import Plan, SyncContext, describe_error
from jmapvault.retry import download_blob
from jmapvault.state import Item
from jmapvault.store import atomic_write_json, atomic_write_jsonl

EMAIL_STATE = "Email"
MAILBOX_STATE = "Mailbox"
MAX_PAGE_SIZE = 500
EMAIL_PROPERTIES = [
    "id",
    "blobId",
    "threadId",
    "mailboxIds",
    "keywords",
    "receivedAt",
    "size",
    "subject",
    "from",
]
MUTABLE_PROPERTIES = ["mailboxIds", "keywords"]
RECEIVED_AT_ASCENDING = [{"property": "receivedAt", "isAscending": True}]


@dataclass
class MailPlan(Plan):
    email_state: str | None = None
    missing_ids: list[str] = field(default_factory=list)
    refresh_ids: list[str] = field(default_factory=list)
    destroyed_ids: list[str] = field(default_factory=list)
    mailbox_state: str | None = None
    mailboxes_changed: bool = True
    listing: bool = False
    resync: bool = False
    purgeable: int = 0

    @property
    def is_noop(self) -> bool:
        return not (self.missing_ids or self.refresh_ids or self.destroyed_ids)


@dataclass
class _Downloaded:
    email: Email
    sha256: str
    path: str
    size: int


class MailSyncer:
    """Mail sync: full listing without a stored state, ``/changes`` with one.

    ``cannotCalculateChanges`` falls back to a resync: list everything, fetch what is
    missing, tombstone what vanished and refresh the metadata of what is present.
    """

    data_type = "mail"
    capabilities = ("urn:ietf:params:jmap:mail",)

    def __init__(self, page_size: int | None = None) -> None:
        self._page_size = page_size

    def _page_size_for(self, ctx: SyncContext) -> int:
        return self._page_size or min(ctx.client.session.limits.max_objects_in_get, MAX_PAGE_SIZE)

    async def plan(self, ctx: SyncContext) -> MailPlan:
        since = ctx.state.get_sync_state(ctx.account_id, EMAIL_STATE)
        if since is not None:
            try:
                changes = await collect_changes(
                    ctx.client, ctx.account_id, EMAIL_STATE, since, self._page_size_for(ctx)
                )
            except ResyncRequired:
                ctx.reporter.log(
                    f"{ctx.account_id} mail: server cannot calculate changes since {since}; "
                    "resyncing from a full listing"
                )
                plan = await self._plan_listing(ctx)
                plan.resync = True
                return self._finish_plan(ctx, plan)
            return self._finish_plan(ctx, await self._plan_incremental(ctx, changes))
        return self._finish_plan(ctx, await self._plan_listing(ctx))

    def _finish_plan(self, ctx: SyncContext, plan: MailPlan) -> MailPlan:
        if ctx.profile.allow_delete:
            plan.purgeable = len(self._expired_tombstones(ctx))
        plan.count = len(plan.missing_ids)
        parts = [f"{len(plan.missing_ids)} new"]
        if not plan.listing:
            parts.append(f"{len(plan.refresh_ids)} updated")
        parts.append(f"{len(plan.destroyed_ids)} deleted")
        if plan.purgeable:
            parts.append(f"{plan.purgeable} to purge")
        prefix = "resync: " if plan.resync else ""
        plan.summary = prefix + ", ".join(parts)
        return plan

    async def _plan_incremental(self, ctx: SyncContext, changes: ChangeSet) -> MailPlan:
        missing = list(changes.created)
        refresh: list[str] = []
        for email_id in changes.updated:
            (refresh if self._is_present(ctx, email_id) else missing).append(email_id)
        plan = MailPlan(
            count=0,
            summary="",
            email_state=changes.new_state,
            missing_ids=[i for i in missing if not self._is_present(ctx, i)],
            refresh_ids=refresh,
            destroyed_ids=list(changes.destroyed),
        )
        await self._plan_mailboxes(ctx, plan)
        return plan

    async def _plan_mailboxes(self, ctx: SyncContext, plan: MailPlan) -> None:
        since = ctx.state.get_sync_state(ctx.account_id, MAILBOX_STATE)
        if since is None:
            return
        try:
            changes = await collect_changes(
                ctx.client, ctx.account_id, MAILBOX_STATE, since, self._page_size_for(ctx)
            )
        except ResyncRequired:
            return
        plan.mailboxes_changed = not changes.is_empty
        plan.mailbox_state = changes.new_state

    async def _plan_listing(self, ctx: SyncContext) -> MailPlan:
        # The state must be read before listing so changes made while listing are
        # picked up by the next incremental run.
        snapshot = await ctx.client.call(
            "Email/get", {"ids": [], "properties": ["id"]}, account_id=ctx.account_id
        )
        email_ids = await self._list_email_ids(ctx)
        listed = set(email_ids)
        present = [i for i in email_ids if self._is_present(ctx, i)]
        present_set = set(present)
        return MailPlan(
            count=0,
            summary="",
            email_state=snapshot.state,
            missing_ids=[i for i in email_ids if i not in present_set],
            refresh_ids=present,
            destroyed_ids=sorted(ctx.state.live_item_ids(ctx.account_id, EMAIL_STATE) - listed),
            listing=True,
        )

    async def _list_email_ids(self, ctx: SyncContext) -> list[str]:
        limit = self._page_size_for(ctx)
        ids: list[str] = []
        total: int | None = None
        while True:
            page = await ctx.client.call(
                "Email/query",
                {
                    "sort": RECEIVED_AT_ASCENDING,
                    "position": len(ids),
                    "limit": limit,
                    "calculateTotal": True,
                },
                account_id=ctx.account_id,
            )
            ids.extend(page.ids)
            total = page.total if page.total is not None else total
            if not page.ids or (total is not None and len(ids) >= total):
                return list(dict.fromkeys(ids))

    def _is_present(self, ctx: SyncContext, email_id: str) -> bool:
        item = ctx.state.get_item(ctx.account_id, EMAIL_STATE, email_id)
        return (
            item is not None and item.deleted_at is None and ctx.store.absolute(item.path).exists()
        )

    async def apply(self, ctx: SyncContext, plan: Plan) -> None:
        assert isinstance(plan, MailPlan)
        mailbox_state = plan.mailbox_state
        if plan.mailboxes_changed:
            mailbox_state = await self._write_mailboxes(ctx)
        ctx.reporter.start(self.data_type, len(plan.missing_ids) + len(plan.refresh_ids))
        try:
            page_size = self._page_size_for(ctx)
            for start in range(0, len(plan.missing_ids), page_size):
                await self._sync_batch(ctx, plan.missing_ids[start : start + page_size])
            for start in range(0, len(plan.refresh_ids), page_size):
                await self._refresh_batch(ctx, plan.refresh_ids[start : start + page_size])
        finally:
            ctx.reporter.finish(self.data_type)
        with ctx.state.transaction():
            ctx.stats.deleted += ctx.state.tombstone_items(
                ctx.account_id, EMAIL_STATE, plan.destroyed_ids
            )
            if ctx.stats.errors == 0:
                if plan.email_state:
                    ctx.state.set_sync_state(ctx.account_id, EMAIL_STATE, plan.email_state)
                if mailbox_state:
                    ctx.state.set_sync_state(ctx.account_id, MAILBOX_STATE, mailbox_state)
        if (
            not plan.is_noop
            or not ctx.store.absolute(ctx.store.mail_index_path(ctx.account_id)).exists()
        ):
            self._write_index(ctx)
        if ctx.profile.allow_delete:
            self._purge_expired(ctx)

    def _expired_tombstones(self, ctx: SyncContext) -> list[Item]:
        return [
            item
            for item in ctx.state.tombstones_older_than(ctx.profile.delete_grace_days)
            if item.account_id == ctx.account_id and item.data_type == EMAIL_STATE
        ]

    def _purge_expired(self, ctx: SyncContext) -> None:
        for item in self._expired_tombstones(ctx):
            with ctx.state.transaction():
                if not ctx.state.has_live_item_with_path(item.path):
                    ctx.store.delete_file(item.path)
                ctx.state.purge_item(item.account_id, item.data_type, item.item_id)

    async def _refresh_batch(self, ctx: SyncContext, email_ids: list[str]) -> None:
        try:
            response = await ctx.client.call(
                "Email/get",
                {"ids": email_ids, "properties": MUTABLE_PROPERTIES},
                account_id=ctx.account_id,
            )
        except JMAPError as error:
            ctx.record_error(describe_error(error))
            ctx.reporter.advance(self.data_type, len(email_ids))
            return
        with ctx.state.transaction():
            for email in response.items:
                assert email.id is not None
                if self._refresh_meta(ctx, email):
                    ctx.stats.updated += 1
        ctx.reporter.advance(self.data_type, len(email_ids))

    def _refresh_meta(self, ctx: SyncContext, email: Email) -> bool:
        assert email.id is not None
        existing = ctx.state.get_item(ctx.account_id, EMAIL_STATE, email.id)
        if existing is None or existing.deleted_at is not None:
            return False
        meta = {
            **existing.meta,
            "mailboxIds": email.mailbox_ids or {},
            "keywords": email.keywords or {},
        }
        if meta == existing.meta:
            return False
        ctx.state.upsert_item(
            ctx.account_id,
            EMAIL_STATE,
            email.id,
            path=existing.path,
            sha256=existing.sha256,
            meta=meta,
        )
        return True

    async def _write_mailboxes(self, ctx: SyncContext) -> str | None:
        response = await ctx.client.call("Mailbox/get", {"ids": None}, account_id=ctx.account_id)
        mailboxes = [
            {
                "id": mailbox.id,
                "name": mailbox.name,
                "parentId": mailbox.parent_id,
                "role": mailbox.role,
                "sortOrder": mailbox.sort_order,
            }
            for mailbox in response.items
        ]
        path = ctx.store.container_index_path(ctx.account_id, "mail", "mailboxes")
        atomic_write_json(ctx.store.absolute(path), mailboxes)
        return response.state

    async def _sync_batch(self, ctx: SyncContext, email_ids: list[str]) -> None:
        try:
            response = await ctx.client.call(
                "Email/get",
                {"ids": email_ids, "properties": EMAIL_PROPERTIES},
                account_id=ctx.account_id,
            )
        except JMAPError as error:
            ctx.record_error(describe_error(error))
            ctx.reporter.advance(self.data_type, len(email_ids))
            return
        ctx.reporter.advance(self.data_type, len(response.not_found))
        downloaded: list[_Downloaded] = []
        async with anyio.create_task_group() as group:
            for email in response.items:
                group.start_soon(self._download, ctx, email, downloaded)
        with ctx.state.transaction():
            for result in downloaded:
                self._upsert(ctx, result)
        ctx.stats.new += len(downloaded)

    async def _download(self, ctx: SyncContext, email: Email, sink: list[_Downloaded]) -> None:
        assert email.id is not None
        size = 0
        try:
            async with ctx.limiter:
                if email.blob_id is None:
                    raise ValueError("email has no blobId")
                data = await download_blob(
                    ctx.client,
                    ctx.profile.retries,
                    email.blob_id,
                    name=f"{email.id}.eml",
                    content_type="message/rfc822",
                    account_id=ctx.account_id,
                )
                size = len(data)
                compress = ctx.profile.mail.compress == "zstd"
                sha256, path = await to_thread.run_sync(
                    partial(ctx.store.put_blob, ctx.account_id, data, compress=compress)
                )
        except Exception as error:
            ctx.record_error(describe_error(error), item_id=email.id)
            ctx.reporter.advance(self.data_type)
            return
        sink.append(_Downloaded(email, sha256, path, size))
        ctx.stats.bytes += size
        ctx.reporter.advance(self.data_type, bytes=size)

    def _upsert(self, ctx: SyncContext, result: _Downloaded) -> None:
        email = result.email
        assert email.id is not None
        ctx.state.upsert_item(
            ctx.account_id,
            EMAIL_STATE,
            email.id,
            path=result.path,
            sha256=result.sha256,
            meta=_email_meta(email, result.size),
        )

    def _write_index(self, ctx: SyncContext) -> None:
        rows = [
            {"id": item.item_id, "sha256": item.sha256, "path": item.path, **item.meta}
            for item in ctx.state.live_items(ctx.account_id, EMAIL_STATE)
        ]
        rows.sort(key=lambda row: (row.get("receivedAt") or "", row["id"]))
        path = ctx.store.mail_index_path(ctx.account_id)
        atomic_write_jsonl(ctx.store.absolute(path), rows)


def _email_meta(email: Email, downloaded_size: int) -> dict[str, Any]:
    return {
        "mailboxIds": email.mailbox_ids or {},
        "keywords": email.keywords or {},
        "receivedAt": email.received_at,
        "size": email.size if email.size is not None else downloaded_size,
        "subject": email.subject,
        "from": [{"name": a.name, "email": a.email} for a in email.from_ or []],
        "threadId": email.thread_id,
        "blobId": email.blob_id,
    }
