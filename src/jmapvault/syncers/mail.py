from dataclasses import dataclass, field
from functools import partial
from typing import Any

import anyio
from anyio import to_thread
from jmap.core.errors import JMAPError
from jmap.models.mail.objects import Email

from jmapvault.engine import Plan, SyncContext, describe_error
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
RECEIVED_AT_ASCENDING = [{"property": "receivedAt", "isAscending": True}]


@dataclass
class MailPlan(Plan):
    email_state: str | None = None
    email_ids: list[str] = field(default_factory=list)
    missing_ids: list[str] = field(default_factory=list)


@dataclass
class _Downloaded:
    email: Email
    sha256: str
    path: str
    size: int


class MailSyncer:
    """Full, resumable and idempotent mail sync.

    Used whenever it runs, including when an Email sync state already exists: until
    incremental ``/changes`` sync lands it re-lists the account and fetches only what
    ``items`` does not hold, so new mail is picked up but server-side deletions and
    keyword changes are not.
    """

    data_type = "mail"
    capability = "urn:ietf:params:jmap:mail"

    def __init__(self, page_size: int | None = None) -> None:
        self._page_size = page_size

    def _page_size_for(self, ctx: SyncContext) -> int:
        return self._page_size or min(ctx.client.session.limits.max_objects_in_get, MAX_PAGE_SIZE)

    async def plan(self, ctx: SyncContext) -> MailPlan:
        # The state must be read before listing so changes made while listing are
        # picked up by the next incremental run.
        snapshot = await ctx.client.call(
            "Email/get", {"ids": [], "properties": ["id"]}, account_id=ctx.account_id
        )
        email_ids = await self._list_email_ids(ctx)
        missing = [email_id for email_id in email_ids if not self._is_present(ctx, email_id)]
        return MailPlan(
            count=len(missing),
            summary=f"{len(missing)} to download",
            email_state=snapshot.state,
            email_ids=email_ids,
            missing_ids=missing,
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
        mailbox_state = await self._write_mailboxes(ctx)
        ctx.reporter.start(self.data_type, len(plan.missing_ids))
        try:
            page_size = self._page_size_for(ctx)
            for start in range(0, len(plan.missing_ids), page_size):
                await self._sync_batch(ctx, plan.missing_ids[start : start + page_size])
        finally:
            ctx.reporter.finish(self.data_type)
        self._write_index(ctx)
        if ctx.stats.errors == 0:
            with ctx.state.transaction():
                if plan.email_state:
                    ctx.state.set_sync_state(ctx.account_id, EMAIL_STATE, plan.email_state)
                if mailbox_state:
                    ctx.state.set_sync_state(ctx.account_id, MAILBOX_STATE, mailbox_state)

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
                data = await ctx.client.download(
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
