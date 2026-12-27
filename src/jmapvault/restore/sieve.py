from pathlib import Path
from typing import Any

from jmap.core.errors import JMAPError

from jmapvault.errors import JmapvaultError, reraise_if_authentication_failure
from jmapvault.export.common import check_hash
from jmapvault.restore.common import Conflict, RestoreError, Target, select_items
from jmapvault.restore.objects import read_kept
from jmapvault.retry import upload_blob
from jmapvault.state import Item
from jmapvault.store import Store
from jmapvault.syncers.sieve import SCRIPT_STATE

SIEVE_TYPE = "application/sieve"
COPY_SUFFIX = " (restored)"


async def restore_sieve(target: Target, destination: Path, items: list[Item]) -> None:
    """Restore scripts by name. New ones are created inactive."""
    options, result = target.options, target.result
    chosen = _choose([item for item in items if item.data_type == SCRIPT_STATE], target)
    present = {row.get("name"): row["id"] for row in await target.get_all(SCRIPT_STATE)}
    claimed: set[str] = set()
    creations: dict[str, tuple[Item, str]] = {}
    replacements: dict[str, tuple[Item, str]] = {}
    for item in chosen:
        name = item.meta.get("name") or item.item_id
        if name in present and options.conflict is Conflict.duplicate:
            name += COPY_SUFFIX
        if name not in present and name not in claimed:
            creations[item.item_id] = (item, name)
            claimed.add(name)
        elif name in present and options.conflict is Conflict.replace:
            replacements[item.item_id] = (item, present[name])
        else:
            result.skipped += 1
        if item.meta.get("isActive") and item.deleted_at is None:
            result.notes.append(
                f"script {name!r} was the active one; restore does not activate scripts"
            )
    if not options.apply:
        result.created, result.replaced = len(creations), len(replacements)
        result.placements.update(name for _, name in creations.values())
        return
    objects: dict[str, dict[str, Any]] = {}
    for item_id, (item, name) in creations.items():
        if blob_id := await _upload(target, destination, item):
            objects[item_id] = {"name": name, "blobId": blob_id}

    def created(item_id: str) -> None:
        result.created += 1
        result.placements[objects[item_id]["name"]] += 1

    await target.create("SieveScript/set", objects, created)
    patches: dict[str, tuple[str, dict[str, Any]]] = {}
    for item_id, (item, target_id) in replacements.items():
        if blob_id := await _upload(target, destination, item):
            patches[item_id] = (target_id, {"blobId": blob_id})

    def replaced(_item_id: str) -> None:
        result.replaced += 1

    await target.update("SieveScript/set", patches, replaced)


def _choose(items: list[Item], target: Target) -> list[Item]:
    chosen = select_items(items, target.options)
    for selector in target.options.containers:
        if not any(selector in (item.item_id, item.meta.get("name")) for item in chosen):
            known = ", ".join(sorted(str(item.meta.get("name")) for item in chosen)) or "none"
            raise RestoreError(f"no script matches {selector!r}; known: {known}")
    if target.options.containers:
        wanted = set(target.options.containers)
        chosen = [item for item in chosen if wanted & {item.item_id, item.meta.get("name")}]
    if not target.options.only_deleted:
        return chosen
    # Of several versions deleted under one name, the latest is the one to have.
    latest: dict[str, Item] = {}
    for item in sorted(chosen, key=lambda item: (item.deleted_at or "", item.item_id)):
        latest[item.meta.get("name") or item.item_id] = item
    return list(latest.values())


async def _upload(target: Target, destination: Path, item: Item) -> str | None:
    try:
        data = read_kept(destination, Store(destination), item.path)
        check_hash(data, item.sha256)
        return await upload_blob(
            target.client,
            target.profile.retries,
            data,
            content_type=SIEVE_TYPE,
            account_id=target.account_id,
        )
    except (JMAPError, JmapvaultError, OSError, ValueError) as error:
        reraise_if_authentication_failure(error)
        target.result.fail(item.item_id, error)
        return None
