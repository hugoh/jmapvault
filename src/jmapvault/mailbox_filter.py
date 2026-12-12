"""Which mailboxes are left out of the mail backup.

``mail.exclude_mailboxes`` holds path patterns matched segment by segment with
shell-style wildcards (``*``, ``?``, ``[...]``; ``*`` never crosses ``/``). A pattern
matches a mailbox when it matches the first segments of its path, so it also
excludes every subfolder: ``Archive`` covers ``Archive/2020``, ``Lists/*`` covers
the children of ``Lists`` but not ``Lists`` itself. ``mail.exclude_roles`` holds
JMAP mailbox roles (``junk``, ``trash``, ...) and also covers subfolders.

An email is excluded only when every mailbox it is in is excluded, so an email
that is also in an included mailbox is still backed up.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase

from jmap.models.mail.objects import Mailbox

from jmapvault.config import MailConfig

MAX_DEPTH = 64


@dataclass(frozen=True)
class MailboxEntry:
    id: str
    name: str
    parent_id: str | None
    role: str | None
    total_emails: int | None = None


@dataclass(frozen=True)
class MailboxDecision:
    mailbox: MailboxEntry
    path: str
    excluded_by: str | None

    @property
    def included(self) -> bool:
        return self.excluded_by is None


class MailboxFilter:
    def __init__(self, config: MailConfig, mailboxes: Iterable[MailboxEntry]) -> None:
        self._by_id = {mailbox.id: mailbox for mailbox in mailboxes}
        self._patterns = [(pattern, pattern.split("/")) for pattern in config.exclude_mailboxes]
        self._roles = list(dict.fromkeys(config.exclude_roles))
        self._matches: dict[str, list[str]] = {}
        self._paths: dict[str, str] = {}
        for mailbox_id, mailbox in self._by_id.items():
            chain = self._chain(mailbox)
            segments = [entry.name for entry in chain]
            self._paths[mailbox_id] = "/".join(segments)
            self._matches[mailbox_id] = self._rules_matching(chain, segments)
        self._excluded = {mailbox_id for mailbox_id, rules in self._matches.items() if rules}

    @property
    def active(self) -> bool:
        return bool(self._patterns or self._roles)

    @property
    def excluded_ids(self) -> set[str]:
        return set(self._excluded)

    def unused_rules(self) -> list[str]:
        """Configured patterns and roles that exclude no mailbox: likely typos."""
        used = {rule for rules in self._matches.values() for rule in rules}
        rules = [_pattern_reason(p) for p, _ in self._patterns]
        rules += [_role_reason(role) for role in self._roles]
        return [rule for rule in rules if rule not in used]

    def decisions(self) -> list[MailboxDecision]:
        decisions = [
            MailboxDecision(
                mailbox,
                self._paths[mailbox_id],
                self._matches[mailbox_id][0] if self._matches[mailbox_id] else None,
            )
            for mailbox_id, mailbox in self._by_id.items()
        ]
        return sorted(decisions, key=lambda d: (d.path, d.mailbox.id))

    def excludes_email(self, mailbox_ids: Mapping[str, bool] | None) -> bool:
        member_of = [mailbox_id for mailbox_id, member in (mailbox_ids or {}).items() if member]
        return bool(member_of) and all(mailbox_id in self._excluded for mailbox_id in member_of)

    def _chain(self, mailbox: MailboxEntry) -> list[MailboxEntry]:
        """The mailbox and its ancestors, root first."""
        chain: list[MailboxEntry] = []
        current: MailboxEntry | None = mailbox
        while current is not None and len(chain) < MAX_DEPTH:
            chain.append(current)
            current = self._by_id.get(current.parent_id) if current.parent_id else None
        return list(reversed(chain))

    def _rules_matching(self, chain: list[MailboxEntry], segments: list[str]) -> list[str]:
        """Every rule excluding the mailbox, roles first; an ancestor's match counts."""
        chain_roles = {entry.role for entry in chain if entry.role}
        rules = [_role_reason(role) for role in self._roles if role in chain_roles]
        rules += [
            _pattern_reason(pattern)
            for pattern, parts in self._patterns
            if _matches_prefix(parts, segments)
        ]
        return rules


def _matches_prefix(parts: list[str], segments: list[str]) -> bool:
    return len(parts) <= len(segments) and all(
        fnmatchcase(segment, part) for segment, part in zip(segments, parts, strict=False)
    )


def _pattern_reason(pattern: str) -> str:
    return f"pattern {pattern!r}"


def _role_reason(role: str) -> str:
    return f"role {role}"


def entries_from_mailboxes(mailboxes: Iterable[Mailbox]) -> list[MailboxEntry]:
    return [
        MailboxEntry(
            id=mailbox.id,
            name=mailbox.name or mailbox.id,
            parent_id=mailbox.parent_id,
            role=mailbox.role,
            total_emails=mailbox.total_emails,
        )
        for mailbox in mailboxes
        if mailbox.id is not None
    ]
