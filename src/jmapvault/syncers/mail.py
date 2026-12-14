from dataclasses import dataclass
from functools import partial
from typing import Any, ClassVar

import anyio
from anyio import to_thread
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from jmap.core.errors import JMAPError
from jmap.models.mail.objects import Email
from jmap.models.responses import GetResponse

from jmapvault.engine import Plan, SyncContext, describe_error
from jmapvault.errors import AuthenticationFailed, reraise_if_authentication_failure
from jmapvault.retry import download_blob_to
from jmapvault.state import Item
from jmapvault.store import atomic_write_json, atomic_write_jsonl
from jmapvault.syncers.consistency import ItemOutcome, settle_pending
from jmapvault.syncers.exclusions import (
    ContainerKind,
    Exclusions,
    excludes,
    record_exclusions,
    remove_excluded,
    screen_missing,
)
from jmapvault.syncers.planning import PlannedSyncer, SyncPlan
from jmapvault.syncers.retire import purge_expired

EMAIL_STATE = "Email"
MAILBOX_STATE = "Mailbox"
INDEX_STALE = "_mail_index_stale"
COMMIT_EVERY = 100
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
MAIL_KIND = ContainerKind(
    data_type="mail",
    object_type=EMAIL_STATE,
    container_type=MAILBOX_STATE,
    membership_key="mailboxIds",
    hierarchical=True,
    plural="mailboxes",
    rules=lambda profile: (profile.mail.exclude_mailboxes, profile.mail.exclude_roles),
)


@dataclass
class MailPlan(SyncPlan):
    missing_bytes: int | None = None
    screened: bool = False


@dataclass
class _Downloaded:
    email: Email
    sha256: str
    path: str
    size: int


class MailSyncer(PlannedSyncer):
    """Mail sync: planned as in ``syncers.planning``; emails are immutable, so a
    present email only has its mailboxes and keywords refreshed.
    """

    data_type = "mail"
    capabilities = ("urn:ietf:params:jmap:mail",)
    kind = MAIL_KIND
    container_index_name = "mailboxes"
    plan_type = MailPlan
    listing_query: ClassVar[dict[str, Any]] = {"sort": RECEIVED_AT_ASCENDING}
    refreshes_in_listing_summary = False

    def item_present(self, ctx: SyncContext, item: Item | None) -> bool:
        return (
            item is not None and item.deleted_at is None and ctx.store.absolute(item.path).exists()
        )

    async def screen(self, ctx: SyncContext, plan: SyncPlan, exclusions: Exclusions) -> None:
        assert isinstance(plan, MailPlan)
        screened = await screen_missing(
            ctx, MAIL_KIND, exclusions, plan.missing_ids, self._page_size_for(ctx), with_size=True
        )
        if screened is not None:
            plan.missing_ids, total = screened
            plan.missing_bytes = total if plan.missing_ids else None
            plan.screened = True

    async def apply(self, ctx: SyncContext, plan: Plan) -> None:
        assert isinstance(plan, MailPlan)
        mailbox_state = plan.container_state
        if plan.containers_changed:
            mailbox_state = await self._write_mailboxes(
                ctx, plan.exclusions.fetched if plan.exclusions else None
            )
        exclusions = plan.exclusions
        missing_bytes = plan.missing_bytes
        if not plan.screened:
            missing_bytes = await self._missing_bytes(ctx, plan.missing_ids)
        ctx.reporter.start(
            self.data_type, len(plan.missing_ids) + len(plan.refresh_ids), missing_bytes
        )
        if exclusions is not None:
            ctx.stats.excluded += len(exclusions.skipped_ids)
        outcome = ItemOutcome()
        try:
            page_size = self._page_size_for(ctx)
            await self._sync_missing(ctx, plan.missing_ids, outcome, exclusions)
            for start in range(0, len(plan.refresh_ids), page_size):
                await self._refresh_batch(ctx, plan.refresh_ids[start : start + page_size], outcome)
        finally:
            ctx.reporter.finish(self.data_type)
        with ctx.state.transaction():
            ctx.stats.deleted += ctx.state.tombstone_items(
                ctx.account_id, EMAIL_STATE, [*plan.destroyed_ids, *sorted(outcome.gone)]
            )
            removed = remove_excluded(ctx, MAIL_KIND, exclusions)
            settle_pending(ctx, EMAIL_STATE, outcome, plan.pending_ids)
            if plan.state:
                ctx.state.set_sync_state(ctx.account_id, EMAIL_STATE, plan.state)
            if mailbox_state:
                ctx.state.set_sync_state(ctx.account_id, MAILBOX_STATE, mailbox_state)
            record_exclusions(ctx, MAIL_KIND, exclusions, settled=plan.state is not None)
            if not plan.is_noop or removed:
                ctx.state.set_sync_state(ctx.account_id, INDEX_STALE, "true")
        if (
            ctx.state.get_sync_state(ctx.account_id, INDEX_STALE)
            or not ctx.store.absolute(ctx.store.mail_index_path(ctx.account_id)).exists()
        ):
            self._write_index(ctx)
            ctx.state.delete_sync_state(ctx.account_id, INDEX_STALE)
        if ctx.profile.allow_delete:
            purge_expired(ctx, EMAIL_STATE)

    async def _missing_bytes(self, ctx: SyncContext, email_ids: list[str]) -> int | None:
        if not email_ids:
            return None
        page_size = self._page_size_for(ctx)
        total = 0
        try:
            for start in range(0, len(email_ids), page_size):
                response = await ctx.client.call(
                    "Email/get",
                    {"ids": email_ids[start : start + page_size], "properties": ["size"]},
                    account_id=ctx.account_id,
                )
                total += sum(email.size or 0 for email in response.items)
        except JMAPError as error:
            reraise_if_authentication_failure(error)
            return None
        return total

    async def _refresh_batch(
        self, ctx: SyncContext, email_ids: list[str], outcome: ItemOutcome
    ) -> None:
        try:
            response = await ctx.client.call(
                "Email/get",
                {"ids": email_ids, "properties": MUTABLE_PROPERTIES},
                account_id=ctx.account_id,
            )
        except JMAPError as error:
            reraise_if_authentication_failure(error)
            outcome.fail_batch(ctx, email_ids, describe_error(error))
            ctx.reporter.advance(self.data_type, len(email_ids))
            return
        outcome.gone.update(response.not_found)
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

    async def _write_mailboxes(
        self, ctx: SyncContext, fetched: GetResponse[Any] | None
    ) -> str | None:
        response = fetched or await ctx.client.call(
            "Mailbox/get", {"ids": None}, account_id=ctx.account_id
        )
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
        path = self._containers_path(ctx)
        atomic_write_json(ctx.store.absolute(path), mailboxes)
        ctx.reporter.log(f"{ctx.account_id} mail: saved {len(mailboxes)} mailboxes")
        return response.state

    async def _sync_missing(
        self,
        ctx: SyncContext,
        email_ids: list[str],
        outcome: ItemOutcome,
        exclusions: Exclusions | None,
    ) -> None:
        if not email_ids:
            return
        page_size = self._page_size_for(ctx)
        workers = ctx.limiter.total_tokens
        sender, receiver = anyio.create_memory_object_stream[Email](max_buffer_size=page_size)
        downloaded: list[_Downloaded] = []
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(self._feed, ctx, email_ids, sender, outcome, exclusions)
                for _ in range(int(workers)):
                    group.start_soon(self._worker, ctx, receiver.clone(), downloaded, outcome)
                receiver.close()
        except* AuthenticationFailed as failures:
            raise failures.exceptions[0] from None
        finally:
            with anyio.CancelScope(shield=True):
                await self._commit(ctx, downloaded)

    async def _feed(
        self,
        ctx: SyncContext,
        email_ids: list[str],
        sender: MemoryObjectSendStream[Email],
        outcome: ItemOutcome,
        exclusions: Exclusions | None,
    ) -> None:
        page_size = self._page_size_for(ctx)
        async with sender:
            for start in range(0, len(email_ids), page_size):
                page = email_ids[start : start + page_size]
                try:
                    response = await ctx.client.call(
                        "Email/get",
                        {"ids": page, "properties": EMAIL_PROPERTIES},
                        account_id=ctx.account_id,
                    )
                except JMAPError as error:
                    reraise_if_authentication_failure(error)
                    outcome.fail_batch(ctx, page, describe_error(error))
                    ctx.reporter.advance(self.data_type, len(page))
                    continue
                outcome.gone.update(response.not_found)
                ctx.reporter.advance(self.data_type, len(response.not_found))
                for email in response.items:
                    if excludes(exclusions, email.mailbox_ids):
                        ctx.stats.excluded += 1
                        ctx.reporter.advance(self.data_type)
                        continue
                    await sender.send(email)

    async def _worker(
        self,
        ctx: SyncContext,
        receiver: MemoryObjectReceiveStream[Email],
        sink: list[_Downloaded],
        outcome: ItemOutcome,
    ) -> None:
        async with receiver:
            async for email in receiver:
                await self._download(ctx, email, sink, outcome)
                if len(sink) >= COMMIT_EVERY:
                    await self._commit(ctx, sink)

    @staticmethod
    async def _commit(ctx: SyncContext, sink: list[_Downloaded]) -> None:
        if not sink:
            return
        results = sink[:]
        sink.clear()
        await to_thread.run_sync(ctx.store.sync_files, [result.path for result in results])
        with ctx.state.transaction():
            for result in results:
                MailSyncer._upsert(ctx, result)
        ctx.stats.new += len(results)

    async def _download(
        self, ctx: SyncContext, email: Email, sink: list[_Downloaded], outcome: ItemOutcome
    ) -> None:
        assert email.id is not None
        size = 0
        try:
            async with ctx.limiter:
                await anyio.lowlevel.checkpoint()
                if email.blob_id is None:
                    raise ValueError("email has no blobId")
                compress = ctx.profile.mail.compress == "zstd"
                blob = await download_blob_to(
                    ctx.client,
                    ctx.profile.retries,
                    email.blob_id,
                    name=f"{email.id}.eml",
                    content_type="message/rfc822",
                    account_id=ctx.account_id,
                    directory=ctx.store.temp_dir(ctx.account_id, "mail"),
                    compress=compress,
                    sync=False,
                )
                size = blob.size
                try:
                    path = await to_thread.run_sync(
                        partial(
                            ctx.store.put_blob_file,
                            ctx.account_id,
                            blob.path,
                            blob.sha256,
                            compressed=blob.compressed,
                            durable=False,
                        )
                    )
                except BaseException:
                    blob.discard()
                    raise
        except Exception as error:
            reraise_if_authentication_failure(error)
            outcome.fail_item(ctx, email.id, describe_error(error))
            ctx.reporter.advance(self.data_type)
            return
        sink.append(_Downloaded(email, blob.sha256, path, size))
        ctx.stats.bytes += size
        ctx.reporter.advance(self.data_type, bytes=size)

    @staticmethod
    def _upsert(ctx: SyncContext, result: _Downloaded) -> None:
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
        rows = (
            {"id": item.item_id, "sha256": item.sha256, "path": item.path, **item.meta}
            for item in ctx.state.live_items_by_received_at(ctx.account_id, EMAIL_STATE)
        )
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
