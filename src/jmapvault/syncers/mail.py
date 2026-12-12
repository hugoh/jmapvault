import json
from dataclasses import dataclass, field
from functools import partial
from typing import Any

import anyio
from anyio import to_thread
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from jmap.core.errors import JMAPError
from jmap.models.mail.objects import Email, Mailbox
from jmap.models.responses import GetResponse

from jmapvault.changes import ChangeSet, ResyncRequired, collect_changes
from jmapvault.engine import Plan, SyncContext, describe_error
from jmapvault.errors import AuthenticationFailed, reraise_if_authentication_failure
from jmapvault.mailbox_filter import MailboxFilter, entries_from_mailboxes
from jmapvault.retry import download_blob_to
from jmapvault.state import Item
from jmapvault.store import atomic_write_json, atomic_write_jsonl
from jmapvault.syncers.consistency import ItemOutcome, list_everything, settle_pending
from jmapvault.syncers.retire import expired_tombstones

EMAIL_STATE = "Email"
MAILBOX_STATE = "Mailbox"
# Not a JMAP state: the sorted ids of the mailboxes excluded by the last run, kept
# so a mailbox that stops being excluded triggers a full listing.
EXCLUSIONS_STATE = "_mail_exclusions"
MAX_PAGE_SIZE = 500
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


@dataclass
class MailPlan(Plan):
    email_state: str | None = None
    missing_ids: list[str] = field(default_factory=list)
    refresh_ids: list[str] = field(default_factory=list)
    destroyed_ids: list[str] = field(default_factory=list)
    pending_ids: list[str] = field(default_factory=list)
    mailbox_state: str | None = None
    mailboxes_changed: bool = True
    listing: bool = False
    resync: bool = False
    purgeable: int = 0
    mailbox_filter: MailboxFilter | None = None
    fetched_mailboxes: GetResponse[Mailbox] | None = None
    reincluded: bool = False
    to_exclude: int = 0
    skipped_ids: list[str] = field(default_factory=list)
    missing_bytes: int | None = None
    screened: bool = False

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
    Ids pending from earlier runs are retried first; see ``syncers.consistency``.
    """

    data_type = "mail"
    capabilities = ("urn:ietf:params:jmap:mail",)

    def __init__(self, page_size: int | None = None) -> None:
        self._page_size = page_size

    def _page_size_for(self, ctx: SyncContext) -> int:
        return self._page_size or min(ctx.client.session.limits.max_objects_in_get, MAX_PAGE_SIZE)

    async def plan(self, ctx: SyncContext) -> MailPlan:
        fetched, mailbox_filter, reincluded = await self._plan_filter(ctx)
        plan = await self._plan_emails(ctx, reincluded)
        plan.fetched_mailboxes = fetched
        plan.mailbox_filter = mailbox_filter
        if mailbox_filter is not None and mailbox_filter.excluded_ids:
            await self._screen_missing(ctx, plan, mailbox_filter)
        return self._finish_plan(ctx, plan)

    async def _plan_emails(self, ctx: SyncContext, reincluded: bool) -> MailPlan:
        since = ctx.state.get_sync_state(ctx.account_id, EMAIL_STATE)
        if since is None:
            return await self._plan_listing(ctx)
        if reincluded:
            ctx.reporter.log(
                f"{ctx.account_id} mail: some mailboxes are no longer excluded; "
                "listing everything to fetch their emails"
            )
            plan = await self._plan_listing(ctx)
            plan.reincluded = True
            return plan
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
            return plan
        return await self._plan_incremental(ctx, changes)

    async def _plan_filter(
        self, ctx: SyncContext
    ) -> tuple[GetResponse[Mailbox] | None, MailboxFilter | None, bool]:
        """The mailbox filter, and whether a mailbox excluded last run no longer is.

        Mailboxes are fetched only when exclusions are configured or were last run.
        """
        previous = _stored_exclusions(ctx)
        mail = ctx.profile.mail
        if not (mail.exclude_mailboxes or mail.exclude_roles or previous):
            return None, None, False
        fetched = await ctx.client.call("Mailbox/get", {"ids": None}, account_id=ctx.account_id)
        mailbox_filter = MailboxFilter(mail, entries_from_mailboxes(fetched.items))
        return fetched, mailbox_filter, bool(previous - mailbox_filter.excluded_ids)

    def _finish_plan(self, ctx: SyncContext, plan: MailPlan) -> MailPlan:
        if plan.mailbox_filter is not None and ctx.profile.allow_delete:
            plan.to_exclude = len(self._excluded_live_ids(ctx, plan.mailbox_filter))
        if ctx.profile.allow_delete:
            plan.purgeable = len(expired_tombstones(ctx, EMAIL_STATE))
        plan.count = len(plan.missing_ids)
        parts = [f"{len(plan.missing_ids)} new"]
        if not plan.listing:
            parts.append(f"{len(plan.refresh_ids)} updated")
        parts.append(f"{len(plan.destroyed_ids)} deleted")
        if plan.pending_ids:
            parts.append(f"{len(plan.pending_ids)} retried")
        if plan.skipped_ids:
            parts.append(f"{len(plan.skipped_ids)} skipped (excluded mailboxes)")
        if plan.to_exclude:
            parts.append(f"{plan.to_exclude} to remove (excluded mailboxes)")
        if plan.purgeable:
            parts.append(f"{plan.purgeable} to purge")
        if plan.mailbox_filter is not None and plan.mailbox_filter.active:
            parts.append(f"{len(plan.mailbox_filter.excluded_ids)} mailbox(es) excluded")
        prefix = "resync: " if plan.resync else ""
        if plan.reincluded:
            prefix = "exclusions changed, full listing: "
        plan.summary = prefix + ", ".join(parts)
        return plan

    async def _plan_incremental(self, ctx: SyncContext, changes: ChangeSet) -> MailPlan:
        pending = ctx.state.pending_ids(ctx.account_id, EMAIL_STATE)
        touched = dict.fromkeys([*pending, *changes.created, *changes.updated])
        missing: list[str] = []
        refresh: list[str] = []
        for email_id in touched:
            if email_id not in changes.destroyed:
                (refresh if self._is_present(ctx, email_id) else missing).append(email_id)
        plan = MailPlan(
            count=0,
            summary="",
            email_state=changes.new_state,
            missing_ids=missing,
            refresh_ids=refresh,
            destroyed_ids=list(changes.destroyed),
            pending_ids=pending,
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
        pending = ctx.state.pending_ids(ctx.account_id, EMAIL_STATE)
        listed = await list_everything(
            ctx, EMAIL_STATE, self._page_size_for(ctx), {"sort": RECEIVED_AT_ASCENDING}, pending
        )
        live = {item.item_id: item for item in ctx.state.live_items(ctx.account_id, EMAIL_STATE)}
        present = [i for i in listed.ids if self._item_present(ctx, live.get(i))]
        present_set = set(present)
        return MailPlan(
            count=0,
            summary="",
            email_state=listed.state,
            missing_ids=[i for i in listed.ids if i not in present_set],
            refresh_ids=present,
            destroyed_ids=listed.gone,
            pending_ids=pending,
            listing=True,
        )

    def _is_present(self, ctx: SyncContext, email_id: str) -> bool:
        return self._item_present(ctx, ctx.state.get_item(ctx.account_id, EMAIL_STATE, email_id))

    @staticmethod
    def _item_present(ctx: SyncContext, item: Item | None) -> bool:
        return (
            item is not None and item.deleted_at is None and ctx.store.absolute(item.path).exists()
        )

    async def apply(self, ctx: SyncContext, plan: Plan) -> None:
        assert isinstance(plan, MailPlan)
        mailbox_state = plan.mailbox_state
        if plan.mailboxes_changed:
            mailbox_state = await self._write_mailboxes(ctx, plan.fetched_mailboxes)
        mailbox_filter = plan.mailbox_filter
        missing_bytes = plan.missing_bytes
        if not plan.screened:
            missing_bytes = await self._missing_bytes(ctx, plan.missing_ids)
        ctx.reporter.start(
            self.data_type, len(plan.missing_ids) + len(plan.refresh_ids), missing_bytes
        )
        ctx.stats.excluded += len(plan.skipped_ids)
        outcome = ItemOutcome()
        try:
            page_size = self._page_size_for(ctx)
            await self._sync_missing(ctx, plan.missing_ids, outcome, mailbox_filter)
            for start in range(0, len(plan.refresh_ids), page_size):
                await self._refresh_batch(ctx, plan.refresh_ids[start : start + page_size], outcome)
        finally:
            ctx.reporter.finish(self.data_type)
        removed = 0
        with ctx.state.transaction():
            ctx.stats.deleted += ctx.state.tombstone_items(
                ctx.account_id, EMAIL_STATE, [*plan.destroyed_ids, *sorted(outcome.gone)]
            )
            if mailbox_filter is not None and ctx.profile.allow_delete:
                removed = ctx.state.tombstone_items(
                    ctx.account_id, EMAIL_STATE, self._excluded_live_ids(ctx, mailbox_filter)
                )
                ctx.stats.excluded += removed
            settle_pending(ctx, EMAIL_STATE, outcome, plan.pending_ids)
            if plan.email_state:
                ctx.state.set_sync_state(ctx.account_id, EMAIL_STATE, plan.email_state)
            if mailbox_state:
                ctx.state.set_sync_state(ctx.account_id, MAILBOX_STATE, mailbox_state)
            # After an unsettled re-inclusion listing, keep the old exclusions so the
            # next run lists again.
            if mailbox_filter is not None and (not plan.reincluded or plan.email_state):
                ctx.state.set_sync_state(
                    ctx.account_id,
                    EXCLUSIONS_STATE,
                    json.dumps(sorted(mailbox_filter.excluded_ids)),
                )
        if (
            not plan.is_noop
            or removed
            or not ctx.store.absolute(ctx.store.mail_index_path(ctx.account_id)).exists()
        ):
            self._write_index(ctx)
        if ctx.profile.allow_delete:
            self._purge_expired(ctx)

    @staticmethod
    def _excluded_live_ids(ctx: SyncContext, mailbox_filter: MailboxFilter) -> list[str]:
        if not mailbox_filter.excluded_ids:
            return []
        return [
            item.item_id
            for item in ctx.state.live_items(ctx.account_id, EMAIL_STATE)
            if mailbox_filter.excludes_email(item.meta.get("mailboxIds"))
        ]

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

    async def _screen_missing(
        self, ctx: SyncContext, plan: MailPlan, mailbox_filter: MailboxFilter
    ) -> None:
        """Drop missing emails that are only in excluded mailboxes, and sum the rest.

        On failure the plan is left as is: the download pager filters again.
        """
        page_size = self._page_size_for(ctx)
        skipped: set[str] = set()
        total = 0
        try:
            for start in range(0, len(plan.missing_ids), page_size):
                response = await ctx.client.call(
                    "Email/get",
                    {
                        "ids": plan.missing_ids[start : start + page_size],
                        "properties": ["size", "mailboxIds"],
                    },
                    account_id=ctx.account_id,
                )
                for email in response.items:
                    if mailbox_filter.excludes_email(email.mailbox_ids):
                        assert email.id is not None
                        skipped.add(email.id)
                    else:
                        total += email.size or 0
        except JMAPError as error:
            reraise_if_authentication_failure(error)
            return
        plan.skipped_ids = [i for i in plan.missing_ids if i in skipped]
        plan.missing_ids = [i for i in plan.missing_ids if i not in skipped]
        plan.missing_bytes = total if plan.missing_ids else None
        plan.screened = True

    def _purge_expired(self, ctx: SyncContext) -> None:
        for item in expired_tombstones(ctx, EMAIL_STATE):
            with ctx.state.transaction():
                if not ctx.state.is_path_shared(
                    item.account_id, item.data_type, item.item_id, item.path
                ):
                    ctx.store.delete_file(item.path)
                ctx.state.purge_item(item.account_id, item.data_type, item.item_id)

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
        self, ctx: SyncContext, fetched: GetResponse[Mailbox] | None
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
        path = ctx.store.container_index_path(ctx.account_id, "mail", "mailboxes")
        atomic_write_json(ctx.store.absolute(path), mailboxes)
        ctx.reporter.log(f"{ctx.account_id} mail: saved {len(mailboxes)} mailboxes")
        return response.state

    async def _sync_missing(
        self,
        ctx: SyncContext,
        email_ids: list[str],
        outcome: ItemOutcome,
        mailbox_filter: MailboxFilter | None,
    ) -> None:
        if not email_ids:
            return
        page_size = self._page_size_for(ctx)
        workers = ctx.limiter.total_tokens
        sender, receiver = anyio.create_memory_object_stream[Email](max_buffer_size=page_size)
        downloaded: list[_Downloaded] = []
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(self._feed, ctx, email_ids, sender, outcome, mailbox_filter)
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
        mailbox_filter: MailboxFilter | None,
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
                    if mailbox_filter is not None and mailbox_filter.excludes_email(
                        email.mailbox_ids
                    ):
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


def _stored_exclusions(ctx: SyncContext) -> set[str]:
    stored = ctx.state.get_sync_state(ctx.account_id, EXCLUSIONS_STATE)
    if not stored:
        return set()
    try:
        return set(json.loads(stored))
    except ValueError:
        return set()
