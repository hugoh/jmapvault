"""Finding, or creating, the target container of each backed-up one.

Never by id: a rebuilt server may give the same short id to something else.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from jmapvault.export.containers import MAX_DEPTH, Container, ContainerTree
from jmapvault.restore.common import RestoreError, Target, describe_refusal

BOOK_PROPERTIES = ("description", "sortOrder", "isSubscribed")
CALENDAR_PROPERTIES = (
    *BOOK_PROPERTIES,
    "color",
    "isVisible",
    "includeInAvailability",
    "defaultAlertsWithTime",
    "defaultAlertsWithoutTime",
    "timeZone",
)
MAILBOX_PROPERTIES = ("sortOrder", "isSubscribed")
VOLATILE_ROLES = frozenset({"trash", "junk"})


@dataclass(eq=False)
class Node:
    """A container of the target; ``id`` is ``None`` until it exists."""

    path: tuple[str, ...]
    parent: Node | None = None
    id: str | None = None
    role: str | None = None
    source: Container | None = None
    error: str | None = None

    @property
    def label(self) -> str:
        return "/".join(self.path)


class ContainerMap:
    """Common part: creating nodes, and turning source container ids into target ids."""

    object_type: str
    properties: tuple[str, ...]

    def __init__(self, target: Target, tree: ContainerTree, rows: list[dict[str, Any]]) -> None:
        self.target = target
        self.tree = tree
        self.rows = rows
        self.into = target.options.into_path
        self._nodes: dict[str, Node] = {}

    def node(self, container_id: str) -> Node:
        if container_id not in self._nodes:
            self._nodes[container_id] = self._resolve(self.tree.get(container_id))
        return self._nodes[container_id]

    def _resolve(self, container: Container) -> Node:
        raise NotImplementedError

    async def ensure(self, container_ids: Iterable[str]) -> None:
        """Create the missing containers, parents first; without ``--apply``, list them."""
        nodes = {self.node(container_id): None for container_id in container_ids}
        for node in sorted(nodes, key=lambda n: n.path):
            await self._ensure(node)

    async def _ensure(self, node: Node) -> None:
        if node.id is not None or node.error is not None:
            return
        if node.parent is not None:
            await self._ensure(node.parent)
            if node.parent.error is not None:
                node.error = f"parent not created: {node.parent.error}"
                return
        result = self.target.result
        if node.label in result.containers_created and not self.target.options.apply:
            return
        if self.target.options.apply:
            await self._create(node)
            if node.id is None:
                result.fail(node.label, f"{self.object_type} not created: {node.error}")
                return
        result.containers_created.append(node.label)

    async def _create(self, node: Node) -> None:
        wire = self._wire(node)
        response = await self._set(wire)
        refusal = response.not_created.get("c")
        if refusal and "role" in wire and "role" in (refusal.get("properties") or []):
            del wire["role"]
            response = await self._set(wire)
            refusal = response.not_created.get("c")
        if "c" in response.created:
            node.id = response.created["c"].id
        else:
            node.error = describe_refusal(refusal)

    async def _set(self, wire: dict[str, Any]) -> Any:
        return await self.target.call(f"{self.object_type}/set", {"create": {"c": wire}})

    def _wire(self, node: Node) -> dict[str, Any]:
        row = node.source.row if node.source else {}
        wire = {key: row[key] for key in self.properties if row.get(key) is not None}
        return {**wire, "name": node.path[-1]}

    def membership(self, container_ids: Iterable[str]) -> dict[str, bool]:
        """Target ids; a failed container is left out unless it leaves none."""
        nodes = [self.node(container_id) for container_id in container_ids]
        found = {node.id: True for node in nodes if node.id is not None}
        if not found:
            reasons = {node.error for node in nodes if node.error} or {"it was in no container"}
            raise RestoreError(f"no container to restore to: {'; '.join(sorted(reasons))}")
        return found


class MailboxMap(ContainerMap):
    object_type = "Mailbox"
    properties = MAILBOX_PROPERTIES

    def __init__(self, target: Target, tree: ContainerTree, rows: list[dict[str, Any]]) -> None:
        super().__init__(target, tree, rows)
        self._by_place = {(row.get("parentId"), row["name"]): row for row in rows}
        self._by_role = {row["role"]: row for row in rows if row.get("role")}
        self._children: dict[tuple[Node | str | None, str], Node] = {}
        self._root: Node | None = None
        for name in self.into:
            self._root = self._child(self._root, name, None)

    @property
    def root(self) -> Node | None:
        return self._root

    def subtree_ids(self) -> set[str]:
        """Existing target mailboxes at or below the ``--into`` root."""
        if self._root is None or self._root.id is None:
            return set()
        found = {self._root.id}
        while True:
            more = {r["id"] for r in self.rows if r.get("parentId") in found} - found
            if not more:
                return found
            found |= more

    def _resolve(self, container: Container) -> Node:
        lineage = [container]
        while len(lineage) < MAX_DEPTH and lineage[-1].parent_id:
            try:
                lineage.append(self.tree.get(lineage[-1].parent_id))
            except KeyError:
                break
        node = self._root
        for ancestor in reversed(lineage):
            existing = None if self.into else self._by_role.get(ancestor.role or "")
            if existing is not None:
                node = Node(self._path_of(existing), id=existing["id"], role=ancestor.role)
            else:
                node = self._child(node, ancestor.name, ancestor)
        assert node is not None
        return node

    def _path_of(self, row: dict[str, Any]) -> tuple[str, ...]:
        by_id = {r["id"]: r for r in self.rows}
        path = [row["name"]]
        while len(path) < MAX_DEPTH and (parent := by_id.get(row.get("parentId"))):
            path.append(parent["name"])
            row = parent
        return tuple(reversed(path))

    def _child(self, parent: Node | None, name: str, source: Container | None) -> Node:
        # An existing mailbox can have several nodes, found by role and by path: go by its id.
        key = (parent.id or parent if parent else None, name)
        if key not in self._children:
            row = None
            if parent is None or parent.id is not None:
                row = self._by_place.get((parent.id if parent else None, name))
            self._children[key] = Node(
                path=(*(parent.path if parent else ()), name),
                parent=parent,
                id=row["id"] if row else None,
                role=row.get("role") if row else None,
                source=source,
            )
        return self._children[key]

    def _wire(self, node: Node) -> dict[str, Any]:
        wire = {**super()._wire(node), "parentId": node.parent.id if node.parent else None}
        if not self.into and node.source is not None and node.source.role:
            wire["role"] = node.source.role
        return wire


class FlatMap(ContainerMap):
    """Address books or calendars. Two of the same name stay two, except that one gone from
    the server shares the target of a live one of its name."""

    def __init__(
        self,
        target: Target,
        tree: ContainerTree,
        rows: list[dict[str, Any]],
        object_type: str,
        properties: tuple[str, ...],
    ) -> None:
        super().__init__(target, tree, rows)
        self.object_type = object_type
        self.properties = properties
        self._taken: set[str] = set()
        # All of them, in a fixed order, so names pair up the same way on every run.
        # Live ones go first, or a removed one could take the target of its replacement.
        live = {c.name: c.id for c in reversed(tree.containers) if not c.removed}
        replaced = {c.id: live[c.name] for c in tree.containers if c.removed and c.name in live}
        own = [c for c in tree.containers if c.id not in replaced]
        own.sort(key=lambda c: c.removed)
        for container in own:
            self._nodes[container.id] = self._match(container)
        for container in own:
            self._default_to_default(container)
        for container_id, live_id in replaced.items():
            self._nodes[container_id] = self._nodes[live_id]

    def _resolve(self, container: Container) -> Node:
        return self._nodes[container.id]

    def subtree_ids(self) -> set[str]:
        return {node.id for node in self._nodes.values() if node.id is not None}

    def _match(self, container: Container) -> Node:
        name = "/".join([*self.into, container.name])
        row = next(
            (r for r in self.rows if r.get("name") == name and r["id"] not in self._taken), None
        )
        if row is not None:
            self._taken.add(row["id"])
        return Node((name,), id=row["id"] if row else None, source=container)

    def _default_to_default(self, container: Container) -> None:
        node = self._nodes[container.id]
        if self.into or node.id is not None or not container.row.get("isDefault"):
            return
        row = next(
            (r for r in self.rows if r.get("isDefault") and r["id"] not in self._taken), None
        )
        if row is not None:
            self._taken.add(row["id"])
            self._nodes[container.id] = Node((row["name"],), id=row["id"], source=container)
