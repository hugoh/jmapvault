import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from icalendar import Calendar

from jmapvault.export.common import (
    ExportProblem,
    ExportResult,
    choose_account,
    escape_name,
    prepare_output,
    read_items,
    safe_path,
    unique_name,
)
from jmapvault.export.containers import ContainerTree
from jmapvault.ical import PRODID, jscalendar_to_ics
from jmapvault.state import Item
from jmapvault.store import atomic_write_bytes
from jmapvault.syncers.calendars import EVENT_STATE
from jmapvault.syncers.contacts import CARD_STATE
from jmapvault.vcard import jscontact_to_vcard

VCF_NAME = "contacts.vcf"
VTIMEZONE = "VTIMEZONE"


def export_contacts(
    destination: Path, output: Path, *, account: str | None = None, force: bool = False
) -> ExportResult:
    items = read_items(destination)
    account_id = choose_account(items, CARD_STATE, account)
    cards = _live(items, account_id, CARD_STATE)
    prepare_output(output, destination, force=force)
    result = ExportResult(containers=1)
    chunks: list[bytes] = []
    for item in sorted(cards, key=lambda i: i.path):
        try:
            vcard = jscontact_to_vcard(_read_json(destination, item))
        except Exception as error:
            result.problems.append(ExportProblem(item.item_id, f"{type(error).__name__}: {error}"))
            continue
        chunks.append(vcard.encode())
        result.items += 1
        result.copies += 1
    data = b"".join(chunks)
    atomic_write_bytes(output / VCF_NAME, data)
    result.bytes = len(data)
    return result


def export_calendars(
    destination: Path, output: Path, *, account: str | None = None, force: bool = False
) -> ExportResult:
    items = read_items(destination)
    account_id = choose_account(items, EVENT_STATE, account)
    events = _live(items, account_id, EVENT_STATE)
    referenced = {cid for item in events for cid in item.meta.get("calendarIds") or []}
    tree = ContainerTree(destination, account_id, "calendars", "calendars", referenced)
    prepare_output(output, destination, force=force)

    by_calendar: dict[str, list[Item]] = defaultdict(list)
    for item in events:
        for calendar_id in item.meta.get("calendarIds") or []:
            by_calendar[calendar_id].append(item)

    result = ExportResult()
    exported: set[str] = set()
    used_names: set[str] = set()
    for container in tree.containers:
        merged = _new_calendar()
        timezones: set[str] = set()
        for item in sorted(by_calendar[container.id], key=lambda i: i.path):
            try:
                _merge(merged, _event_calendar(destination, item), timezones)
            except Exception as error:
                result.problems.append(
                    ExportProblem(item.item_id, f"{type(error).__name__}: {error}")
                )
                continue
            result.copies += 1
            if item.item_id not in exported:
                exported.add(item.item_id)
                result.items += 1
        name = unique_name(escape_name(container.name), used_names, container.id)
        data = merged.to_ical()
        atomic_write_bytes(output / f"{name}.ics", data)
        result.containers += 1
        result.bytes += len(data)
    return result


def _live(items: list[Item], account_id: str | None, data_type: str) -> list[Item]:
    return [
        item
        for item in items
        if item.account_id == account_id and item.data_type == data_type and item.deleted_at is None
    ]


def _read_json(destination: Path, item: Item) -> dict[str, Any]:
    return json.loads(safe_path(destination, item.path).read_text())


def _new_calendar() -> Calendar:
    calendar = Calendar()
    calendar.add("prodid", PRODID)
    calendar.add("version", "2.0")
    return calendar


def _event_calendar(destination: Path, item: Item) -> Calendar:
    return Calendar.from_ical(jscalendar_to_ics(_read_json(destination, item)))


def _merge(target: Calendar, source: Calendar, timezones: set[str]) -> None:
    for component in source.subcomponents:
        if component.name == VTIMEZONE:
            tzid = str(component.get("TZID"))
            if tzid in timezones:
                continue
            timezones.add(tzid)
        target.add_component(component)
