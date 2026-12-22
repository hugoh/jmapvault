import json

import pytest

from jmapvault.state import StateDB, state_db_path
from tests.fake_jmap_pim import CALENDARS
from tests.mail_helpers import RecordingReporter, backup, make_profile, snapshot

pytestmark = pytest.mark.anyio


def profile_for(destination, **overrides):
    return make_profile(destination, types=["calendars"], **overrides)


def read_json(destination, relpath):
    return json.loads((destination / relpath).read_text())


def item(destination, event_id, account="A1"):
    with StateDB(state_db_path(destination)) as db:
        return db.get_item(account, "CalendarEvent", event_id)


def sync_state(destination, data_type, account="A1"):
    with StateDB(state_db_path(destination)) as db:
        return db.get_sync_state(account, data_type)


def seed(pim):
    pim.add_calendar("A1", "cal1", "Personal")
    pim.add_calendar("A1", "cal2", "Work")
    first = pim.add_event("A1", "Dentist")
    second = pim.add_event("A1", "Standup", calendars=["cal2"])
    return first, second


async def test_full_sync_writes_json_ics_and_calendars(pim, destination):
    first, second = seed(pim)

    report = await backup(profile_for(destination))

    assert report.exit_code == 0
    stats = report.stats["A1/calendars"]
    assert (stats.new, stats.errors) == (2, 0)
    event = read_json(destination, f"^a1/calendars/cal1/{first}.json")
    assert event["title"] == "Dentist"
    assert event["calendarIds"] == {"cal1": True}
    ics = (destination / f"^a1/calendars/cal1/{first}.ics").read_bytes().decode()
    assert "SUMMARY:Dentist\r\n" in ics
    assert "BEGIN:VEVENT" in ics
    assert (destination / f"^a1/calendars/cal2/{second}.json").exists()
    calendars = read_json(destination, "^a1/calendars/calendars.json")
    assert [calendar["id"] for calendar in calendars] == ["cal1", "cal2"]
    stored = item(destination, first)
    assert stored is not None
    assert stored.path == f"^a1/calendars/cal1/{first}.json"
    assert stored.sha256 is not None
    assert stored.meta["calendarIds"] == ["cal1"]
    assert stored.meta["files"] == [stored.path, f"^a1/calendars/cal1/{first}.ics"]
    account = pim.accounts["A1"]
    assert sync_state(destination, "CalendarEvent") == pim.event_state(account)
    assert sync_state(destination, "Calendar") == pim.calendar_state(account)


async def test_events_are_requested_without_recurrence_expansion(pim, destination):
    seed(pim)

    await backup(profile_for(destination))

    queries = [args for name, args in pim.api_calls if name == "CalendarEvent/query"]
    assert queries
    assert all("expandRecurrences" not in args for args in queries)


async def test_recurring_master_is_stored_as_returned(pim, destination):
    pim.add_calendar("A1", "cal1", "Personal")
    rule = {"frequency": "weekly", "byDay": [{"day": "mo"}], "until": "2026-06-01T10:00:00"}
    overrides = {"2026-03-09T10:00:00": {"excluded": True}}
    event_id = pim.add_event("A1", "Run", recurrenceRule=rule, recurrenceOverrides=overrides)

    await backup(profile_for(destination))

    event = read_json(destination, f"^a1/calendars/cal1/{event_id}.json")
    assert event["recurrenceRule"] == rule
    assert event["recurrenceOverrides"] == overrides


async def test_ics_export_can_be_disabled(pim, destination):
    first, _ = seed(pim)

    await backup(profile_for(destination, calendars={"exports": []}))

    assert (destination / f"^a1/calendars/cal1/{first}.json").exists()
    assert not list((destination / "^a1/calendars").rglob("*.ics"))


async def test_event_in_several_calendars_is_stored_under_first_sorted_id(pim, destination):
    pim.add_calendar("A1", "cal1", "Personal")
    pim.add_calendar("A1", "cal2", "Work")
    event_id = pim.add_event("A1", "Shared", calendars=["cal2", "cal1"])

    await backup(profile_for(destination))

    assert (destination / f"^a1/calendars/cal1/{event_id}.json").exists()
    assert not (destination / f"^a1/calendars/cal2/{event_id}.json").exists()
    stored = item(destination, event_id)
    assert stored is not None
    assert stored.meta["calendarIds"] == ["cal1", "cal2"]


async def test_second_run_without_changes_fetches_nothing(pim, destination):
    seed(pim)
    await backup(profile_for(destination))
    before = snapshot(destination / "^a1")
    pim.api_calls.clear()

    report = await backup(profile_for(destination))

    stats = report.stats["A1/calendars"]
    assert (stats.new, stats.updated, stats.deleted) == (0, 0, 0)
    methods = pim.methods_called()
    assert "CalendarEvent/changes" in methods
    assert "CalendarEvent/get" not in methods
    assert "CalendarEvent/query" not in methods
    assert snapshot(destination / "^a1") == before


async def test_incremental_create_update_destroy(pim, destination):
    first, second = seed(pim)
    await backup(profile_for(destination))
    pim.api_calls.clear()
    created = pim.add_event("A1", "Lunch")
    pim.update_event("A1", first, title="Dentist (moved)")
    pim.destroy_event("A1", second)

    report = await backup(profile_for(destination))

    stats = report.stats["A1/calendars"]
    assert (stats.new, stats.updated, stats.deleted) == (1, 1, 1)
    assert "CalendarEvent/query" not in pim.methods_called()
    assert read_json(destination, f"^a1/calendars/cal1/{created}.json")["title"] == "Lunch"
    assert read_json(destination, f"^a1/calendars/cal1/{first}.json")["title"] == "Dentist (moved)"
    assert (
        "SUMMARY:Dentist (moved)" in (destination / f"^a1/calendars/cal1/{first}.ics").read_text()
    )
    gone = item(destination, second)
    assert gone is not None
    assert gone.deleted_at is not None
    assert sync_state(destination, "CalendarEvent") == pim.event_state(pim.accounts["A1"])


async def test_update_moving_between_calendars_relocates_files(pim, destination):
    first, _ = seed(pim)
    await backup(profile_for(destination))

    pim.update_event("A1", first, calendarIds={"cal2": True})
    await backup(profile_for(destination))

    assert not (destination / f"^a1/calendars/cal1/{first}.json").exists()
    assert not (destination / f"^a1/calendars/cal1/{first}.ics").exists()
    assert (destination / f"^a1/calendars/cal2/{first}.json").exists()
    assert (destination / f"^a1/calendars/cal2/{first}.ics").exists()


async def test_destroy_without_allow_delete_moves_files_to_trash(pim, destination):
    first, _ = seed(pim)
    await backup(profile_for(destination))
    pim.destroy_event("A1", first)

    await backup(profile_for(destination))

    assert not (destination / f"^a1/calendars/cal1/{first}.json").exists()
    assert not (destination / f"^a1/calendars/cal1/{first}.ics").exists()
    assert (destination / f"^a1/.trash/calendars/cal1/{first}.json").exists()
    assert (destination / f"^a1/.trash/calendars/cal1/{first}.ics").exists()


async def test_destroy_with_allow_delete_removes_files_after_grace(pim, destination):
    first, _ = seed(pim)
    profile = profile_for(destination, allow_delete=True, delete_grace_days=30)
    await backup(profile)
    pim.destroy_event("A1", first)

    await backup(profile)

    assert (destination / f"^a1/calendars/cal1/{first}.json").exists()
    assert item(destination, first) is not None

    await backup(profile_for(destination, allow_delete=True, delete_grace_days=0))

    assert not (destination / f"^a1/calendars/cal1/{first}.json").exists()
    assert not (destination / f"^a1/calendars/cal1/{first}.ics").exists()
    assert not (destination / "^a1/.trash").exists()
    assert item(destination, first) is None


async def test_resync_when_changes_cannot_be_calculated(pim, destination):
    first, second = seed(pim)
    await backup(profile_for(destination))
    added = pim.add_event("A1", "Lunch")
    pim.update_event("A1", first, title="Dentist (moved)")
    pim.destroy_event("A1", second)
    pim.expire_changes_before("A1", pim.event_state(pim.accounts["A1"]))
    reporter = RecordingReporter()

    report = await backup(profile_for(destination), reporter=reporter)

    assert report.exit_code == 0
    assert any("resync" in message for message in reporter.messages)
    assert "CalendarEvent/query" in pim.methods_called()
    stats = report.stats["A1/calendars"]
    assert (stats.new, stats.updated, stats.deleted) == (1, 1, 1)
    assert (destination / f"^a1/calendars/cal1/{added}.json").exists()
    assert read_json(destination, f"^a1/calendars/cal1/{first}.json")["title"] == "Dentist (moved)"
    assert (destination / f"^a1/.trash/calendars/cal2/{second}.json").exists()
    assert sync_state(destination, "CalendarEvent") == pim.event_state(pim.accounts["A1"])


async def test_dry_run_writes_nothing(pim, destination):
    seed(pim)
    reporter = RecordingReporter()

    report = await backup(profile_for(destination), dry_run=True, reporter=reporter)

    assert report.stats["A1/calendars"].new == 2
    assert any("A1 calendars: 2 new" in line for line in report.plan)
    assert not destination.exists() or snapshot(destination) == {}


async def test_event_fetch_error_is_recorded_and_state_not_advanced(pim, destination):
    seed(pim)
    pim.api_failures["CalendarEvent/get"] = "serverFail"

    report = await backup(profile_for(destination))

    assert report.exit_code == 1
    assert report.stats["A1/calendars"].errors == 1
    assert sync_state(destination, "CalendarEvent") is None


async def test_calendars_skipped_when_capability_not_advertised(pim, destination):
    seed(pim)
    del pim.accounts["A1"].capabilities[CALENDARS]

    report = await backup(profile_for(destination))

    assert "A1/calendars" not in report.stats
    assert not any(name.startswith(("Calendar", "CalendarEvent")) for name in pim.methods_called())


async def test_event_back_from_an_excluded_calendar_leaves_no_old_files(pim, destination):
    first, _ = seed(pim)
    await backup(profile_for(destination, allow_delete=True))
    excluding = profile_for(
        destination, allow_delete=True, calendars={"exclude_calendars": ["Personal"]}
    )
    await backup(excluding)
    old = destination / f"^a1/calendars/cal1/{first}.json"
    assert old.exists()

    pim.update_event("A1", first, calendarIds={"cal2": True})
    await backup(excluding)

    assert (destination / f"^a1/calendars/cal2/{first}.json").exists()
    assert list(old.parent.iterdir()) == []


async def test_enabling_allow_delete_purges_the_trash(pim, destination):
    first, second = seed(pim)
    await backup(profile_for(destination))
    pim.destroy_event("A1", first)
    await backup(profile_for(destination))
    trashed = destination / f"^a1/.trash/calendars/cal1/{first}.json"
    assert trashed.exists()

    await backup(profile_for(destination, allow_delete=True, delete_grace_days=0))

    assert not trashed.exists()
    assert not trashed.with_suffix(".ics").exists()
    assert item(destination, first) is None
    assert (destination / f"^a1/calendars/cal2/{second}.json").exists()
