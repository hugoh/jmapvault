from dataclasses import dataclass, field

from jmap.aio import AsyncJMAPClient
from jmap.core.errors import MethodError
from jmap.core.ids import Id

from jmapvault.errors import JmapvaultError

CANNOT_CALCULATE_CHANGES = "cannotCalculateChanges"


class ResyncRequired(JmapvaultError):
    """The server cannot compute changes since the stored state; list everything again."""


@dataclass
class ChangeSet:
    """Net effect of one or more ``/changes`` pages, in server order.

    The latest page wins: an id created then updated stays "created", one destroyed
    after being created or updated is "destroyed" (it may already be stored from a
    listing beyond the stored state; tombstoning an unknown id is a no-op), and one
    created or updated after being destroyed is live again.
    """

    new_state: str
    created: dict[str, None] = field(default_factory=dict)
    updated: dict[str, None] = field(default_factory=dict)
    destroyed: dict[str, None] = field(default_factory=dict)

    def absorb(
        self, created: list[str], updated: list[str], destroyed: list[str], new_state: str
    ) -> None:
        self.new_state = new_state
        for item_id in created:
            self.destroyed.pop(item_id, None)
            self.updated.pop(item_id, None)
            self.created[item_id] = None
        for item_id in updated:
            self.destroyed.pop(item_id, None)
            if item_id not in self.created:
                self.updated[item_id] = None
        for item_id in destroyed:
            self.created.pop(item_id, None)
            self.updated.pop(item_id, None)
            self.destroyed[item_id] = None

    @property
    def is_empty(self) -> bool:
        return not (self.created or self.updated or self.destroyed)

    def summary(self) -> str:
        return (
            f"{len(self.created)} new, {len(self.updated)} updated, {len(self.destroyed)} deleted"
        )


async def collect_changes(
    client: AsyncJMAPClient,
    account_id: Id,
    data_type: str,
    since_state: str,
    max_changes: int,
) -> ChangeSet:
    """Page ``<data_type>/changes`` from ``since_state`` until ``hasMoreChanges`` is false.

    Raises ``ResyncRequired`` on ``cannotCalculateChanges``. Every JMAP type with
    ``/changes`` (ContactCard, CalendarEvent, ...) can reuse this unchanged.
    """
    changes = ChangeSet(new_state=since_state)
    since = since_state
    while True:
        try:
            page = await client.call(
                f"{data_type}/changes",
                {"sinceState": since, "maxChanges": max_changes},
                account_id=account_id,
            )
        except MethodError as error:
            if error.type == CANNOT_CALCULATE_CHANGES:
                raise ResyncRequired(
                    f"{data_type}: cannot calculate changes since {since}"
                ) from error
            raise
        new_state = page.new_state or since
        if page.has_more_changes and new_state == since:
            raise JmapvaultError(f"{data_type}/changes made no progress at state {since}")
        changes.absorb(page.created, page.updated, page.destroyed, new_state)
        if not page.has_more_changes:
            return changes
        since = new_state
