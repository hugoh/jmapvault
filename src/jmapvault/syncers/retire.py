"""Deletion policy shared by syncers that keep one or more files per item.

An item's files are listed in ``meta["files"]`` (falling back to ``item.path``) so
exports written next to the native file are moved or deleted together with it.
"""

from jmapvault.engine import SyncContext
from jmapvault.state import Item


def item_files(item: Item) -> list[str]:
    return item.meta.get("files") or [item.path]


def trash_files(ctx: SyncContext, items: list[Item]) -> None:
    for item in items:
        for relpath in item_files(item):
            ctx.store.move_to_trash(relpath)


def live_items_among(ctx: SyncContext, data_type: str, item_ids: list[str]) -> list[Item]:
    found = (ctx.state.get_item(ctx.account_id, data_type, item_id) for item_id in item_ids)
    return [item for item in found if item is not None and item.deleted_at is None]


def expired_tombstones(ctx: SyncContext, data_type: str) -> list[Item]:
    return ctx.state.tombstones_older_than(
        ctx.profile.delete_grace_days, account_id=ctx.account_id, data_type=data_type
    )


def purge_expired(ctx: SyncContext, data_type: str) -> None:
    """Delete expired tombstones and their files, keeping files another item points at.

    A copy in ``.trash/``, from when ``allow_delete`` was off, goes too.
    """
    with ctx.state.transaction():
        for item in expired_tombstones(ctx, data_type):
            for relpath in item_files(item):
                if not ctx.state.is_path_shared(
                    item.account_id, item.data_type, item.item_id, relpath
                ):
                    ctx.store.delete_file(relpath)
                    ctx.store.delete_file(ctx.store.trash_path(relpath))
            ctx.state.purge_item(item.account_id, item.data_type, item.item_id)
