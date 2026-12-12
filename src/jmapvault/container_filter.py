"""Which containers (mailboxes, address books, calendars) are left out of a backup.

Patterns use shell-style wildcards (``*``, ``?``, ``[...]``) and are matched case
sensitively.

- Hierarchical containers (mailboxes) are matched by path, segment by segment, so
  ``*`` never crosses ``/``. A pattern matches when it matches the leading segments
  of the path, so it also covers every subfolder: ``Archive`` covers
  ``Archive/2020``, ``Lists/*`` covers the children of ``Lists`` but not ``Lists``.
  A role matches the container or any ancestor.
- Flat containers (address books, calendars) are matched by their whole name, or
  by their exact id, since two of them may share a name.

An object is excluded only when every container it is in is excluded, so an object
that is also in an included container is still backed up.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any

MAX_DEPTH = 64


@dataclass(frozen=True)
class ContainerEntry:
    id: str
    name: str
    parent_id: str | None = None
    role: str | None = None
    total: int | None = None


@dataclass(frozen=True)
class ContainerDecision:
    container: ContainerEntry
    path: str
    excluded_by: str | None

    @property
    def included(self) -> bool:
        return self.excluded_by is None


class ContainerFilter:
    def __init__(
        self,
        patterns: Iterable[str],
        roles: Iterable[str],
        containers: Iterable[ContainerEntry],
        *,
        hierarchical: bool,
    ) -> None:
        self._hierarchical = hierarchical
        self._by_id = {container.id: container for container in containers}
        self._patterns = list(dict.fromkeys(patterns))
        self._roles = list(dict.fromkeys(roles))
        self._matches: dict[str, list[str]] = {}
        self._paths: dict[str, str] = {}
        for container_id, container in self._by_id.items():
            chain = self._chain(container)
            self._paths[container_id] = "/".join(entry.name for entry in chain)
            self._matches[container_id] = self._rules_matching(chain)
        self._excluded = {container_id for container_id, rules in self._matches.items() if rules}

    @property
    def active(self) -> bool:
        return bool(self._patterns or self._roles)

    @property
    def excluded_ids(self) -> set[str]:
        return set(self._excluded)

    def unused_rules(self) -> list[str]:
        """Configured patterns and roles that exclude no container: likely typos."""
        used = {rule for rules in self._matches.values() for rule in rules}
        rules = [_pattern_reason(pattern) for pattern in self._patterns]
        rules += [_role_reason(role) for role in self._roles]
        return [rule for rule in rules if rule not in used]

    def decisions(self) -> list[ContainerDecision]:
        decisions = [
            ContainerDecision(
                container,
                self._paths[container_id],
                self._matches[container_id][0] if self._matches[container_id] else None,
            )
            for container_id, container in self._by_id.items()
        ]
        return sorted(decisions, key=lambda d: (d.path, d.container.id))

    def excludes(self, membership: Mapping[str, Any] | Iterable[str] | None) -> bool:
        """Whether an object in ``membership`` (an id map or an id list) is excluded."""
        if isinstance(membership, Mapping):
            member_of = [key for key, member in membership.items() if member]
        else:
            member_of = list(membership or [])
        return bool(member_of) and all(key in self._excluded for key in member_of)

    def _chain(self, container: ContainerEntry) -> list[ContainerEntry]:
        """The container and its ancestors, root first (just itself when flat)."""
        if not self._hierarchical:
            return [container]
        chain: list[ContainerEntry] = []
        current: ContainerEntry | None = container
        while current is not None and len(chain) < MAX_DEPTH:
            chain.append(current)
            current = self._by_id.get(current.parent_id) if current.parent_id else None
        return list(reversed(chain))

    def _rules_matching(self, chain: list[ContainerEntry]) -> list[str]:
        """Every rule excluding the container, roles first; an ancestor's match counts."""
        chain_roles = {entry.role for entry in chain if entry.role}
        rules = [_role_reason(role) for role in self._roles if role in chain_roles]
        rules += [
            _pattern_reason(pattern)
            for pattern in self._patterns
            if _matches(pattern, chain, hierarchical=self._hierarchical)
        ]
        return rules


def _matches(pattern: str, chain: list[ContainerEntry], *, hierarchical: bool) -> bool:
    if not hierarchical:
        container = chain[-1]
        return container.id == pattern or fnmatchcase(container.name, pattern)
    parts = pattern.split("/")
    segments = [entry.name for entry in chain]
    return len(parts) <= len(segments) and all(
        fnmatchcase(segment, part) for segment, part in zip(segments, parts, strict=False)
    )


def _pattern_reason(pattern: str) -> str:
    return f"pattern {pattern!r}"


def _role_reason(role: str) -> str:
    return f"role {role}"


def container_entries(containers: Iterable[Any]) -> list[ContainerEntry]:
    """Entries from jmaplib ``Mailbox``, ``AddressBook`` or ``Calendar`` objects.

    Only mailboxes have a parent, a role and an item count.
    """
    return [
        ContainerEntry(
            id=container.id,
            name=container.name or container.id,
            parent_id=getattr(container, "parent_id", None),
            role=getattr(container, "role", None),
            total=getattr(container, "total_emails", None),
        )
        for container in containers
        if container.id is not None
    ]
