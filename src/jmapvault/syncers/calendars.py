from typing import Any

from jmapvault.engine import SyncContext
from jmapvault.ical import jscalendar_to_ics
from jmapvault.syncers.exclusions import ContainerKind
from jmapvault.syncers.objects import ObjectSyncer

EVENT_STATE = "CalendarEvent"
CALENDAR_STATE = "Calendar"


class CalendarsSyncer(ObjectSyncer):
    """Calendars sync (beta, draft-ietf-jmap-calendars): one JSCalendar JSON per event.

    Recurring events are stored as the server returns them (master event with its
    ``recurrenceRule`` and ``recurrenceOverrides``); recurrences are never expanded.
    An event may sit in several calendars; see ``ObjectSyncer``.
    """

    data_type = "calendars"
    capabilities = ("urn:ietf:params:jmap:calendars",)
    object_type = EVENT_STATE
    container_type = CALENDAR_STATE
    container_ids_key = "calendarIds"
    container_index_name = "calendars"
    export_suffix = ".ics"
    kind = ContainerKind(
        data_type="calendars",
        object_type=EVENT_STATE,
        container_type=CALENDAR_STATE,
        membership_key="calendarIds",
        hierarchical=False,
        plural="calendars",
        rules=lambda profile: (profile.calendars.exclude_calendars, []),
    )

    def object_path(
        self, ctx: SyncContext, container_id: str, object_id: str, *, suffix: str = ".json"
    ) -> str:
        return ctx.store.event_path(ctx.account_id, container_id, object_id, suffix=suffix)

    def wants_export(self, ctx: SyncContext) -> bool:
        return "ics" in ctx.profile.calendars.exports

    def render_export(self, wire: dict[str, Any]) -> bytes:
        return jscalendar_to_ics(wire)
