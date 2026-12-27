import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesHeaderParser
from functools import partial
from pathlib import Path
from typing import Any

import anyio
from anyio import to_thread
from jmap.core.errors import JMAPError

from jmapvault.errors import JmapvaultError, main_failure, reraise_if_authentication_failure
from jmapvault.export.common import parse_timestamp, read_message
from jmapvault.export.containers import ContainerTree
from jmapvault.restore.common import Conflict, RestoreOptions, Target, select_items
from jmapvault.restore.containers import VOLATILE_ROLES, MailboxMap
from jmapvault.retry import upload_blob
from jmapvault.state import Item
from jmapvault.syncers.mail import EMAIL_STATE

MESSAGE_TYPE = "message/rfc822"
MATCH_PROPERTIES = ["size", "messageId", "blobId", "mailboxIds", "keywords"]


@dataclass
class _Source:
    item: Item
    size: int
    message_ids: frozenset[str]
    sha256: str

    @property
    def mailbox_ids(self) -> list[str]:
        return mailbox_ids(self.item)


@dataclass
class _Plan:
    imports: list[_Source] = field(default_factory=list)
    replacements: list[tuple[_Source, dict[str, Any]]] = field(default_factory=list)


def mailbox_ids(item: Item) -> list[str]:
    return sorted(key for key, member in (item.meta.get("mailboxIds") or {}).items() if member)


async def restore_mail(target: Target, destination: Path, items: list[Item]) -> None:
    options = target.options
    emails = [item for item in items if item.data_type == EMAIL_STATE]
    referenced = {mailbox_id for item in emails for mailbox_id in mailbox_ids(item)}
    tree = ContainerTree(destination, target.result.source_account, "mail", "mailboxes", referenced)
    chosen = _choose(emails, tree, options)
    mailboxes = MailboxMap(target, tree, await target.get_all("Mailbox"))
    target.reporter.log(f"reading {len(chosen)} message(s) from the backup")
    sources = await _read_sources(target, destination, chosen)
    plan = await _match(target, mailboxes, sources)

    needed = {m for s in plan.imports for m in s.mailbox_ids}
    needed |= {m for s, _ in plan.replacements for m in s.mailbox_ids}
    if not options.is_filtered:
        needed |= {c.id for c in tree.containers if not c.removed}
    await mailboxes.ensure(needed)
    _note_volatile(target, mailboxes, plan)
    if not options.apply:
        target.result.created = len(plan.imports)
        target.result.replaced = len(plan.replacements)
        for source in plan.imports:
            _place(target, mailboxes, source)
        return
    await _import(target, destination, mailboxes, plan.imports)
    await _replace(target, mailboxes, plan.replacements)


def _choose(emails: list[Item], tree: ContainerTree, options: RestoreOptions) -> list[Item]:
    chosen = select_items(emails, options)
    if options.containers:
        wanted = {container.id for container in tree.select(options.containers)}
        chosen = [item for item in chosen if wanted & set(mailbox_ids(item))]

    def in_period(item: Item) -> bool:
        received = parse_timestamp(item.meta.get("receivedAt"), item.first_seen)
        return (options.since is None or received >= options.since) and (
            options.before is None or received < options.before
        )

    chosen = [item for item in chosen if in_period(item)]
    if not options.only_deleted:
        return chosen
    # A message moved on a server that gives it a new id leaves a tombstone each time.
    latest: dict[str | None, Item] = {}
    for item in sorted(chosen, key=lambda i: (i.deleted_at or "", i.item_id)):
        latest[item.sha256] = item
    return list(latest.values())


async def _read_sources(target: Target, destination: Path, items: list[Item]) -> list[_Source]:
    sources: list[_Source] = []
    for item in items:
        try:
            sources.append(await to_thread.run_sync(partial(_read_source, destination, item)))
        except Exception as error:
            target.result.fail(item.item_id, error)
    return sources


def _read_source(destination: Path, item: Item) -> _Source:
    raw = read_message(destination, item)
    return _Source(item, len(raw), _message_ids(raw), hashlib.sha256(raw).hexdigest())


def _message_ids(raw: bytes) -> frozenset[str]:
    try:
        values = BytesHeaderParser(policy=policy.compat32).parsebytes(raw).get_all("Message-ID", [])
    except Exception:
        return frozenset()
    return frozenset(_bare_id(str(value)) for value in values if str(value).strip())


def _bare_id(value: str) -> str:
    return "".join(value.split()).removeprefix("<").removesuffix(">")


async def _match(target: Target, mailboxes: MailboxMap, sources: list[_Source]) -> _Plan:
    """Tell apart the messages to import from those already on the target."""
    plan = _Plan()
    options = target.options
    if options.conflict is Conflict.duplicate or not sources:
        plan.imports = sources
        return plan
    scope = mailboxes.subtree_ids() if options.into else None
    if scope is not None and not scope:
        plan.imports = sources
        return plan
    target.reporter.log("listing the messages already in the target account")
    present = _Present(target)
    for row in await target.list_objects("Email", MATCH_PROPERTIES):
        if scope is None or scope & set(row.get("mailboxIds") or {}):
            present.add(row)
    # Copies in the same mailbox pair up first, or one would take the place of another.
    take = not options.only_deleted
    paired: dict[str, dict[str, Any]] = {}
    for together in (True, False):
        for source in sources:
            if source.item.item_id in paired:
                continue
            wanted = {mailboxes.node(m).id for m in source.mailbox_ids} if together else None
            if found := await present.find(source, wanted, take=take):
                paired[source.item.item_id] = found
    for source in sources:
        found = paired.get(source.item.item_id)
        if found is None:
            plan.imports.append(source)
        elif options.conflict is Conflict.replace and _differs(mailboxes, source, found):
            plan.replacements.append((source, found))
        else:
            target.result.skipped += 1
    return plan


class _Present:
    """The target's messages, looked up by size, then Message-ID or content."""

    def __init__(self, target: Target) -> None:
        self._target = target
        self._by_size: dict[int, list[dict[str, Any]]] = defaultdict(list)
        self._hashes: dict[str, str | None] = {}

    def add(self, row: dict[str, Any]) -> None:
        self._by_size[row.get("size") or 0].append(row)

    async def find(
        self, source: _Source, wanted: set[str | None] | None, *, take: bool
    ) -> dict[str, Any] | None:
        """A copy of ``source``, in one of the ``wanted`` mailboxes unless that is ``None``.

        ``take`` uses the copy up, so that two copies in the backup need two on the target.
        """
        candidates = self._by_size.get(source.size, [])
        for row in list(candidates):
            if wanted is not None and not wanted & set(row.get("mailboxIds") or {}):
                continue
            if await self._same(source, row):
                if take:
                    candidates.remove(row)
                return row
        return None

    async def _same(self, source: _Source, row: dict[str, Any]) -> bool:
        there = {_bare_id(value) for value in row.get("messageId") or []}
        if source.message_ids and there:
            return bool(source.message_ids & there)
        return await self._hash(row) == source.sha256

    async def _hash(self, row: dict[str, Any]) -> str | None:
        if row["id"] not in self._hashes:
            target = self._target
            try:
                raw = await target.client.download(row["blobId"], account_id=target.account_id)
                self._hashes[row["id"]] = hashlib.sha256(raw).hexdigest()
            except JMAPError as error:
                reraise_if_authentication_failure(error)
                self._hashes[row["id"]] = None
        return self._hashes[row["id"]]


def _keywords(item: Item) -> dict[str, bool]:
    return {key: True for key, on in (item.meta.get("keywords") or {}).items() if on}


def _differs(mailboxes: MailboxMap, source: _Source, row: dict[str, Any]) -> bool:
    wanted = {mailboxes.node(m).id for m in source.mailbox_ids}
    there = {key.lower() for key, on in (row.get("keywords") or {}).items() if on}
    return wanted != set(row.get("mailboxIds") or {}) or there != {
        key.lower() for key in _keywords(source.item)
    }


def _place(target: Target, mailboxes: MailboxMap, source: _Source) -> None:
    for mailbox_id in source.mailbox_ids:
        target.result.placements[mailboxes.node(mailbox_id).label] += 1


def _note_volatile(target: Target, mailboxes: MailboxMap, plan: _Plan) -> None:
    if target.options.into:
        return
    count = sum(
        1
        for source in plan.imports
        if source.mailbox_ids
        and all(mailboxes.tree.get(m).role in VOLATILE_ROLES for m in source.mailbox_ids)
    )
    if count:
        target.result.notes.append(
            f"{count} message(s) were last seen in the trash or junk mailbox and go back there, "
            "where the server may purge them; use --into to restore them elsewhere"
        )


async def _import(
    target: Target, destination: Path, mailboxes: MailboxMap, sources: list[_Source]
) -> None:
    target.reporter.start("mail", len(sources), sum(source.size for source in sources))
    try:
        for start in range(0, len(sources), target.batch_size):
            batch = sources[start : start + target.batch_size]
            uploads: dict[str, dict[str, Any]] = {}
            try:
                async with anyio.create_task_group() as group:
                    for source in batch:
                        group.start_soon(_upload, target, destination, mailboxes, source, uploads)
            except BaseExceptionGroup as failures:
                raise main_failure(failures) from failures
            created = await target.create("Email/import", uploads, key="emails")
            target.result.created += len(created)
            for source in batch:
                if source.item.item_id in created:
                    _place(target, mailboxes, source)
    finally:
        target.reporter.finish("mail")


async def _upload(
    target: Target,
    destination: Path,
    mailboxes: MailboxMap,
    source: _Source,
    uploads: dict[str, dict[str, Any]],
) -> None:
    item = source.item
    try:
        async with target.limiter:
            membership = mailboxes.membership(source.mailbox_ids)
            raw = await to_thread.run_sync(partial(read_message, destination, item))
            blob_id = await upload_blob(
                target.client,
                target.profile.retries,
                raw,
                content_type=MESSAGE_TYPE,
                account_id=target.account_id,
            )
    except (JMAPError, JmapvaultError, OSError, ValueError) as error:
        reraise_if_authentication_failure(error)
        target.result.fail(item.item_id, error)
        return
    finally:
        target.reporter.advance("mail", bytes=source.size)
    received = parse_timestamp(item.meta.get("receivedAt"), item.first_seen)
    uploads[item.item_id] = {
        "blobId": blob_id,
        "mailboxIds": membership,
        "keywords": _keywords(item),
        "receivedAt": received.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


async def _replace(
    target: Target, mailboxes: MailboxMap, replacements: list[tuple[_Source, dict[str, Any]]]
) -> None:
    patches: dict[str, tuple[str, dict[str, Any]]] = {}
    for source, row in replacements:
        try:
            membership = mailboxes.membership(source.mailbox_ids)
        except JmapvaultError as error:
            target.result.fail(source.item.item_id, error)
            continue
        patch = {"mailboxIds": membership, "keywords": _keywords(source.item)}
        patches[source.item.item_id] = (row["id"], patch)
    target.result.replaced += len(await target.update("Email/set", patches))
