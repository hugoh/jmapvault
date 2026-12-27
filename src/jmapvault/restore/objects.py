"""Contacts and calendar events: native JSON objects, matched by ``uid``."""

import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jmap.core.errors import JMAPError

from jmapvault.blobrefs import blob_references, replace_blob_ids
from jmapvault.errors import JmapvaultError, reraise_if_authentication_failure
from jmapvault.export.common import check_hash, safe_path
from jmapvault.export.containers import ContainerTree
from jmapvault.restore.common import Conflict, Target, select_items
from jmapvault.restore.containers import BOOK_PROPERTIES, CALENDAR_PROPERTIES, FlatMap
from jmapvault.retry import upload_blob
from jmapvault.state import Item
from jmapvault.store import Store
from jmapvault.syncers.calendars import CalendarsSyncer
from jmapvault.syncers.contacts import ContactsSyncer
from jmapvault.syncers.exclusions import ContainerKind

UID_NAMESPACE = uuid.UUID("5b0b7f0e-3d0c-4f0e-9a53-6f3a2d5c8e11")
URN_UUID = "urn:uuid:"
TIMESTAMPS = frozenset({"created", "updated"})


@dataclass(frozen=True)
class ObjectType:
    kind: ContainerKind
    index_name: str
    noun: str
    container_properties: tuple[str, ...]
    server_set: frozenset[str]
    set_arguments: dict[str, Any]


CONTACTS = ObjectType(
    kind=ContactsSyncer.kind,
    index_name=ContactsSyncer.container_index_name,
    noun="address book",
    container_properties=BOOK_PROPERTIES,
    server_set=frozenset({"id"}),
    set_arguments={},
)
CALENDARS = ObjectType(
    kind=CalendarsSyncer.kind,
    index_name=CalendarsSyncer.container_index_name,
    noun="calendar",
    container_properties=CALENDAR_PROPERTIES,
    server_set=frozenset({"id", "baseEventId", "isOrigin", "utcStart", "utcEnd", "myRights"}),
    # The default is false too, but an invitation sent by mistake cannot be taken back.
    set_arguments={"sendSchedulingMessages": False},
)


@dataclass
class _Source:
    item: Item
    wire: dict[str, Any]
    uid: str | None
    target_id: str | None = None


async def restore_objects(
    target: Target, destination: Path, items: list[Item], kind: ObjectType
) -> None:
    restorer = _Restorer(target, destination, kind)
    await restorer.run([item for item in items if item.data_type == kind.kind.object_type])


class _Restorer:
    def __init__(self, target: Target, destination: Path, kind: ObjectType) -> None:
        self.target = target
        self.destination = destination
        self.type = kind
        self.object_type = kind.kind.object_type
        self.membership_key = kind.kind.membership_key

    def _containers_of(self, item: Item) -> list[str]:
        return list(item.meta.get(self.membership_key) or [])

    async def run(self, items: list[Item]) -> None:
        target, options = self.target, self.target.options
        referenced = {container_id for item in items for container_id in self._containers_of(item)}
        tree = ContainerTree(
            self.destination,
            target.result.source_account,
            self.type.kind.data_type,
            self.type.index_name,
            referenced,
        )
        chosen = select_items(items, options)
        if options.containers:
            wanted = {c.id for c in tree.select(options.containers, self.type.noun)}
            chosen = [item for item in chosen if wanted & set(self._containers_of(item))]
        container_type = self.type.kind.container_type
        containers = FlatMap(
            target,
            tree,
            await target.get_all(container_type),
            container_type,
            self.type.container_properties,
        )
        creations, replacements = await self._match(self._read(chosen), containers)
        writes = [*creations, *replacements]
        await containers.ensure({c for s in writes for c in self._containers_of(s.item)})
        if not options.apply:
            target.result.created = len(creations)
            target.result.replaced = len(replacements)
            for source in creations:
                self._place(containers, source)
            return
        target.reporter.start(self.type.kind.data_type, len(writes))
        try:
            await self._write(containers, creations, replacements)
        finally:
            target.reporter.finish(self.type.kind.data_type)

    def _place(self, containers: FlatMap, source: _Source) -> None:
        for container_id in self._containers_of(source.item):
            self.target.result.placements[containers.node(container_id).label] += 1

    def _read(self, items: list[Item]) -> list[_Source]:
        store = Store(self.destination)
        sources: list[_Source] = []
        for item in items:
            try:
                data = read_kept(self.destination, store, item.path)
                check_hash(data, item.sha256)
                wire = json.loads(data)
                sources.append(_Source(item, wire, wire.get("uid")))
            except Exception as error:
                self.target.result.fail(item.item_id, error)
        return sources

    async def _match(
        self, sources: list[_Source], containers: FlatMap
    ) -> tuple[list[_Source], list[_Source]]:
        """Split into objects to create and to replace, giving side copies their own uid."""
        options = self.target.options
        copies = options.into is not None or options.conflict is Conflict.duplicate
        rows = await self.target.list_objects(self.object_type, ["uid", self.membership_key])
        present = {row["uid"]: row for row in rows if row.get("uid")}
        scope = containers.subtree_ids() if options.into else set()
        renamed: dict[str, str] = {}
        creations: list[_Source] = []
        replacements: list[_Source] = []
        claimed: set[str] = set()
        for source in sources:
            row = present.get(source.uid or "")
            if copies and source.uid and row is not None:
                inside = scope & set(row.get(self.membership_key) or {})
                if not inside:
                    copy_uid = _derived_uid(source.uid, options.into)
                    renamed[source.uid] = copy_uid
                    source.uid = copy_uid
                    row = present.get(copy_uid)
            if row is None and source.uid not in claimed:
                creations.append(source)
                if source.uid:
                    claimed.add(source.uid)
            elif row is not None and options.conflict is Conflict.replace:
                source.target_id = row["id"]
                replacements.append(source)
            else:
                self.target.result.skipped += 1
        for source in (*creations, *replacements):
            self._apply_uids(source, renamed)
        return creations, replacements

    @staticmethod
    def _apply_uids(source: _Source, renamed: dict[str, str]) -> None:
        if source.uid:
            source.wire["uid"] = source.uid
        members = source.wire.get("members")
        if isinstance(members, dict):
            source.wire["members"] = {renamed.get(uid, uid): on for uid, on in members.items()}

    async def _write(
        self, containers: FlatMap, creations: list[_Source], replacements: list[_Source]
    ) -> None:
        target = self.target
        method = f"{self.object_type}/set"
        for start in range(0, len(creations), target.batch_size):
            batch = creations[start : start + target.batch_size]
            objects = await self._prepare(containers, batch)
            created = await target.create(method, objects, **self.type.set_arguments)
            target.result.created += len(created)
            for source in batch:
                if source.item.item_id in created:
                    self._place(containers, source)
        for start in range(0, len(replacements), target.batch_size):
            batch = replacements[start : start + target.batch_size]
            objects = await self._prepare(containers, batch)
            await self._replace(method, batch, objects)

    async def _prepare(
        self, containers: FlatMap, batch: list[_Source]
    ) -> dict[str, dict[str, Any]]:
        """What to send for each object: target containers and blobs, no server-set property."""
        prepared: dict[str, dict[str, Any]] = {}
        for source in batch:
            item = source.item
            try:
                membership = containers.membership(self._containers_of(item))
                wire = {k: v for k, v in source.wire.items() if k not in self.type.server_set}
                wire = await self._with_blobs(item, wire)
            except (JMAPError, JmapvaultError, OSError, ValueError) as error:
                reraise_if_authentication_failure(error)
                self.target.result.fail(item.item_id, error)
            else:
                prepared[item.item_id] = {**wire, self.membership_key: membership}
            self.target.reporter.advance(self.type.kind.data_type)
        return prepared

    async def _with_blobs(self, item: Item, wire: dict[str, Any]) -> dict[str, Any]:
        references = blob_references(wire)
        if not references:
            return wire
        kept = item.meta.get("blobs") or {}
        store = Store(self.destination)
        uploaded: dict[str, str] = {}
        for blob_id, media_type in references.items():
            if blob_id not in kept:
                continue
            data = read_kept(self.destination, store, kept[blob_id]["path"])
            check_hash(data, kept[blob_id]["sha256"])
            uploaded[blob_id] = await upload_blob(
                self.target.client,
                self.target.profile.retries,
                data,
                content_type=media_type or "application/octet-stream",
                account_id=self.target.account_id,
            )
        if lost := len(references) - len(uploaded):
            self.target.result.fail(
                item.item_id, f"restored without {lost} photo(s) or attachment(s) not in the backup"
            )
        return replace_blob_ids(wire, uploaded)

    async def _replace(
        self, method: str, batch: list[_Source], objects: dict[str, dict[str, Any]]
    ) -> None:
        target = self.target
        ids = [s.target_id for s in batch if s.item.item_id in objects]
        if not ids:
            return
        response = await target.call(f"{self.object_type}/get", {"ids": ids})
        current = {row.id: row.to_wire() for row in response.items}
        patches: dict[str, tuple[str, dict[str, Any]]] = {}
        for source in batch:
            wanted = objects.get(source.item.item_id)
            if wanted is None or source.target_id is None:
                continue
            if source.target_id not in current:
                target.result.fail(source.item.item_id, "it disappeared from the server meanwhile")
                continue
            patch = self._patch(current[source.target_id], wanted)
            if patch.keys() <= TIMESTAMPS:
                target.result.skipped += 1
            else:
                patches[source.item.item_id] = (source.target_id, patch)
        updated = await target.update(method, patches, **self.type.set_arguments)
        target.result.replaced += len(updated)

    def _patch(self, current: dict[str, Any], wanted: dict[str, Any]) -> dict[str, Any]:
        ignored = self.type.server_set | TIMESTAMPS
        patch = {k: v for k, v in wanted.items() if current.get(k) != v}
        patch.update((k, None) for k in current if k not in wanted and k not in ignored)
        return {k.replace("~", "~0").replace("/", "~1"): v for k, v in patch.items()}


def _derived_uid(uid: str, into: str | None) -> str:
    derived = str(uuid.uuid5(UID_NAMESPACE, f"{into or ''}\n{uid}"))
    return f"{URN_UUID}{derived}" if uid.startswith(URN_UUID) else derived


def read_kept(destination: Path, store: Store, relpath: str) -> bytes:
    """A file of a live or deleted item: in place, or moved to ``.trash/``."""
    try:
        return safe_path(destination, relpath).read_bytes()
    except FileNotFoundError:
        trashed = safe_path(destination, store.trash_path(relpath))
        if not trashed.exists():
            raise
        return trashed.read_bytes()
