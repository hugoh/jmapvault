import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jmapvault.export.common import ExportError
from jmapvault.store import Store

MAX_DEPTH = 64


@dataclass(frozen=True)
class Container:
    id: str
    name: str
    parent_id: str | None
    role: str | None


class ContainerTree:
    """Mailboxes, address books or calendars as listed by the container index file."""

    def __init__(
        self,
        destination: Path,
        account_id: str | None,
        area: str,
        name: str,
        extra_ids: Iterable[str],
    ) -> None:
        self._containers: dict[str, Container] = {}
        if account_id is not None:
            self._load(destination, account_id, area, name)
        for container_id in sorted(set(extra_ids) - self._containers.keys()):
            self._containers[container_id] = Container(container_id, container_id, None, None)

    def _load(self, destination: Path, account_id: str, area: str, name: str) -> None:
        store = Store(destination)
        path = store.absolute(store.container_index_path(account_id, area, name))
        try:
            rows: list[dict[str, Any]] = json.loads(path.read_text())
        except (FileNotFoundError, ValueError):
            return
        for row in rows:
            self._containers[row["id"]] = Container(
                row["id"], str(row.get("name") or row["id"]), row.get("parentId"), row.get("role")
            )

    @property
    def containers(self) -> list[Container]:
        return sorted(self._containers.values(), key=lambda c: (self.path(c.id), c.id))

    def get(self, container_id: str) -> Container:
        return self._containers[container_id]

    def path(self, container_id: str) -> tuple[str, ...]:
        names: list[str] = []
        current = self._containers.get(container_id)
        while current is not None and len(names) < MAX_DEPTH:
            names.append(current.name)
            current = self._containers.get(current.parent_id) if current.parent_id else None
        return tuple(reversed(names))

    def select(self, selectors: Iterable[str]) -> list[Container]:
        chosen: dict[str, Container] = {}
        for selector in selectors:
            matches = [
                c
                for c in self._containers.values()
                if selector in (c.id, c.name, "/".join(self.path(c.id)))
            ]
            if not matches:
                known = ", ".join("/".join(self.path(c.id)) for c in self.containers)
                raise ExportError(f"no mailbox matches {selector!r}; known: {known}")
            chosen.update((c.id, c) for c in matches)
        return sorted(chosen.values(), key=lambda c: (self.path(c.id), c.id))
