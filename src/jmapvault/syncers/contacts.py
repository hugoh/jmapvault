from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from jmap.core.errors import JMAPError
from jmap.models.contacts import ContactCard

from jmapvault.changes import ChangeSet, ResyncRequired, collect_changes
from jmapvault.engine import Plan, SyncContext, describe_error
from jmapvault.state import Item
from jmapvault.store import json_bytes, write_bytes_if_changed
from jmapvault.syncers.retire import (
    expired_tombstones,
    item_files,
    live_items_among,
    purge_expired,
    trash_files,
)
from jmapvault.vcard import jscontact_to_vcard

CARD_STATE = "ContactCard"
BOOK_STATE = "AddressBook"
MAX_PAGE_SIZE = 500


@dataclass
class ContactsPlan(Plan):
    card_state: str | None = None
    missing_ids: list[str] = field(default_factory=list)
    refresh_ids: list[str] = field(default_factory=list)
    destroyed_ids: list[str] = field(default_factory=list)
    book_state: str | None = None
    books_changed: bool = True
    resync: bool = False
    listing: bool = False
    purgeable: int = 0

    @property
    def fetch_ids(self) -> list[str]:
        return [*self.missing_ids, *self.refresh_ids]


class ContactsSyncer:
    """Contacts sync (RFC 9610): one native JSContact JSON file per card.

    A card may sit in several address books; its files live in the directory of the
    first address book id in sorted order and ``meta["addressBookIds"]`` records all
    of them. Cards are small and mutable, so every updated card is fetched again and
    rewritten. A resync (``cannotCalculateChanges``) lists every id and refetches
    them all, because the listing alone says nothing about content changes.
    """

    data_type = "contacts"
    capability = "urn:ietf:params:jmap:contacts"

    def __init__(self, page_size: int | None = None) -> None:
        self._page_size = page_size

    def _page_size_for(self, ctx: SyncContext) -> int:
        return self._page_size or min(ctx.client.session.limits.max_objects_in_get, MAX_PAGE_SIZE)

    async def plan(self, ctx: SyncContext) -> ContactsPlan:
        since = ctx.state.get_sync_state(ctx.account_id, CARD_STATE)
        if since is None:
            return self._finish_plan(ctx, await self._plan_listing(ctx))
        try:
            changes = await collect_changes(
                ctx.client, ctx.account_id, CARD_STATE, since, self._page_size_for(ctx)
            )
        except ResyncRequired:
            ctx.reporter.log(
                f"{ctx.account_id} contacts: server cannot calculate changes since {since}; "
                "resyncing from a full listing"
            )
            plan = await self._plan_listing(ctx)
            plan.resync = True
            return self._finish_plan(ctx, plan)
        return self._finish_plan(ctx, await self._plan_incremental(ctx, changes))

    def _finish_plan(self, ctx: SyncContext, plan: ContactsPlan) -> ContactsPlan:
        if ctx.profile.allow_delete:
            plan.purgeable = len(expired_tombstones(ctx, CARD_STATE))
        plan.count = len(plan.missing_ids)
        parts = [
            f"{len(plan.missing_ids)} new",
            f"{len(plan.refresh_ids)} updated",
            f"{len(plan.destroyed_ids)} deleted",
        ]
        if plan.purgeable:
            parts.append(f"{plan.purgeable} to purge")
        plan.summary = ("resync: " if plan.resync else "") + ", ".join(parts)
        return plan

    async def _plan_incremental(self, ctx: SyncContext, changes: ChangeSet) -> ContactsPlan:
        missing = [i for i in changes.created if not self._is_present(ctx, i)]
        refresh: list[str] = []
        for card_id in changes.updated:
            (refresh if self._is_present(ctx, card_id) else missing).append(card_id)
        plan = ContactsPlan(
            count=0,
            summary="",
            card_state=changes.new_state,
            missing_ids=missing,
            refresh_ids=refresh,
            destroyed_ids=list(changes.destroyed),
        )
        await self._plan_address_books(ctx, plan)
        return plan

    async def _plan_address_books(self, ctx: SyncContext, plan: ContactsPlan) -> None:
        since = ctx.state.get_sync_state(ctx.account_id, BOOK_STATE)
        index = ctx.store.absolute(self._address_books_path(ctx))
        if since is None or not index.exists():
            return
        try:
            changes = await collect_changes(
                ctx.client, ctx.account_id, BOOK_STATE, since, self._page_size_for(ctx)
            )
        except ResyncRequired:
            return
        plan.books_changed = not changes.is_empty
        plan.book_state = changes.new_state

    async def _plan_listing(self, ctx: SyncContext) -> ContactsPlan:
        snapshot = await ctx.client.call(
            "ContactCard/get", {"ids": [], "properties": ["id"]}, account_id=ctx.account_id
        )
        card_ids = await self._list_card_ids(ctx)
        listed = set(card_ids)
        present = [i for i in card_ids if self._is_present(ctx, i)]
        present_set = set(present)
        return ContactsPlan(
            count=0,
            summary="",
            card_state=snapshot.state,
            missing_ids=[i for i in card_ids if i not in present_set],
            refresh_ids=present,
            destroyed_ids=sorted(ctx.state.live_item_ids(ctx.account_id, CARD_STATE) - listed),
            listing=True,
        )

    async def _list_card_ids(self, ctx: SyncContext) -> list[str]:
        limit = self._page_size_for(ctx)
        ids: list[str] = []
        total: int | None = None
        while True:
            page = await ctx.client.call(
                "ContactCard/query",
                {"position": len(ids), "limit": limit, "calculateTotal": True},
                account_id=ctx.account_id,
            )
            ids.extend(page.ids)
            total = page.total if page.total is not None else total
            if not page.ids or (total is not None and len(ids) >= total):
                return list(dict.fromkeys(ids))

    def _wants_vcard(self, ctx: SyncContext) -> bool:
        return "vcard" in ctx.profile.contacts.exports

    def _is_present(self, ctx: SyncContext, card_id: str) -> bool:
        item = ctx.state.get_item(ctx.account_id, CARD_STATE, card_id)
        if item is None or item.deleted_at is not None:
            return False
        files = item_files(item)
        if not all(ctx.store.absolute(path).exists() for path in files):
            return False
        return not self._wants_vcard(ctx) or any(path.endswith(".vcf") for path in files)

    @staticmethod
    def _address_books_path(ctx: SyncContext) -> str:
        return ctx.store.container_index_path(ctx.account_id, "contacts", "addressbooks")

    async def apply(self, ctx: SyncContext, plan: Plan) -> None:
        assert isinstance(plan, ContactsPlan)
        book_state = plan.book_state
        if plan.books_changed:
            book_state = await self._write_address_books(ctx)
        fetch_ids = plan.fetch_ids
        ctx.reporter.start(self.data_type, len(fetch_ids))
        try:
            page_size = self._page_size_for(ctx)
            for start in range(0, len(fetch_ids), page_size):
                await self._fetch_batch(ctx, fetch_ids[start : start + page_size])
        finally:
            ctx.reporter.finish(self.data_type)
        doomed = live_items_among(ctx, CARD_STATE, plan.destroyed_ids)
        with ctx.state.transaction():
            ctx.stats.deleted += ctx.state.tombstone_items(
                ctx.account_id, CARD_STATE, plan.destroyed_ids
            )
            if ctx.stats.errors == 0:
                if plan.card_state:
                    ctx.state.set_sync_state(ctx.account_id, CARD_STATE, plan.card_state)
                if book_state:
                    ctx.state.set_sync_state(ctx.account_id, BOOK_STATE, book_state)
        if ctx.profile.allow_delete:
            purge_expired(ctx, CARD_STATE)
        else:
            trash_files(ctx, doomed)

    async def _write_address_books(self, ctx: SyncContext) -> str | None:
        try:
            response = await ctx.client.call(
                "AddressBook/get", {"ids": None}, account_id=ctx.account_id
            )
        except JMAPError as error:
            ctx.record_error(describe_error(error))
            return None
        books = sorted((book.to_wire() for book in response.items), key=lambda b: b["id"])
        path = ctx.store.absolute(self._address_books_path(ctx))
        write_bytes_if_changed(path, json_bytes(books))
        return response.state

    async def _fetch_batch(self, ctx: SyncContext, card_ids: list[str]) -> None:
        try:
            response = await ctx.client.call(
                "ContactCard/get", {"ids": card_ids}, account_id=ctx.account_id
            )
        except JMAPError as error:
            ctx.record_error(describe_error(error))
            ctx.reporter.advance(self.data_type, len(card_ids))
            return
        ctx.reporter.advance(self.data_type, len(response.not_found))
        stored: list[tuple[str, str, str, dict[str, Any]]] = []
        for card in response.items:
            try:
                stored.append(self._write_card(ctx, card))
            except Exception as error:
                ctx.record_error(describe_error(error), item_id=card.id)
            ctx.reporter.advance(self.data_type)
        with ctx.state.transaction():
            for card_id, path, digest, meta in stored:
                ctx.state.upsert_item(
                    ctx.account_id, CARD_STATE, card_id, path=path, sha256=digest, meta=meta
                )

    def _write_card(
        self, ctx: SyncContext, card: ContactCard
    ) -> tuple[str, str, str, dict[str, Any]]:
        assert card.id is not None
        book_ids = sorted(card.address_books)
        if not book_ids:
            raise ValueError("card belongs to no address book")
        wire = card.to_wire()
        data = json_bytes(wire)
        digest = sha256(data).hexdigest()
        path = ctx.store.contact_path(ctx.account_id, book_ids[0], card.id)
        files = [path]
        write_bytes_if_changed(ctx.store.absolute(path), data)
        if self._wants_vcard(ctx):
            vcf_path = ctx.store.contact_path(ctx.account_id, book_ids[0], card.id, suffix=".vcf")
            vcard = jscontact_to_vcard(wire).encode()
            write_bytes_if_changed(ctx.store.absolute(vcf_path), vcard)
            files.append(vcf_path)
        existing = ctx.state.get_item(ctx.account_id, CARD_STATE, card.id)
        self._remove_relocated(ctx, existing, files)
        if existing is None or existing.deleted_at is not None:
            ctx.stats.new += 1
        elif existing is not None and existing.sha256 != digest:
            ctx.stats.updated += 1
        ctx.stats.bytes += len(data)
        meta = {"addressBookIds": book_ids, "uid": wire.get("uid"), "files": files}
        return card.id, path, digest, meta

    @staticmethod
    def _remove_relocated(ctx: SyncContext, existing: Item | None, files: list[str]) -> None:
        if existing is None or existing.deleted_at is not None:
            return
        for stale in set(item_files(existing)) - set(files):
            ctx.store.delete_file(stale)
