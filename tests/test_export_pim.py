import pytest
from icalendar import Calendar

from jmapvault.export import ExportError, export_calendars, export_contacts
from tests.export_helpers import FakeBackup


@pytest.fixture
def backup(destination):
    fake = FakeBackup(destination)
    yield fake
    fake.close()


@pytest.fixture
def output(tmp_path):
    return tmp_path / "out"


def add_card(backup, card_id, name):
    backup.json_object(
        "ContactCard",
        card_id,
        f"^a1/contacts/ab1/{card_id}.json",
        {"uid": card_id, "name": {"full": name}, "addressBookIds": {"ab1": True}},
        {"addressBookIds": ["ab1"]},
    )


def add_event(backup, event_id, title, calendars, zone="Europe/Paris"):
    backup.json_object(
        "CalendarEvent",
        event_id,
        f"^a1/calendars/{sorted(calendars)[0]}/{event_id}.json",
        {
            "@type": "Event",
            "uid": event_id,
            "title": title,
            "start": "2026-12-05T10:00:00",
            "timeZone": zone,
            "duration": "PT1H",
            "updated": "2026-12-01T00:00:00Z",
            "calendarIds": {c: True for c in calendars},
        },
        {"calendarIds": sorted(calendars)},
    )


def test_contacts_are_concatenated_into_one_vcf(backup, destination, output):
    add_card(backup, "c1", "Ada Lovelace")
    add_card(backup, "c2", "Grace Hopper")

    result = export_contacts(destination, output)

    assert result.exit_code == 0
    assert result.items == 2
    text = (output / "contacts.vcf").read_text()
    assert text.count("BEGIN:VCARD") == 2
    assert "FN:Ada Lovelace" in text
    assert "FN:Grace Hopper" in text


def test_contacts_skip_tombstoned_cards(backup, destination, output):
    add_card(backup, "c1", "Ada Lovelace")
    add_card(backup, "c2", "Grace Hopper")
    backup.db.tombstone_items("A1", "ContactCard", ["c2"])

    result = export_contacts(destination, output)

    assert result.items == 1
    assert "Grace" not in (output / "contacts.vcf").read_text()


def test_missing_card_file_is_listed(backup, destination, output):
    add_card(backup, "c1", "Ada Lovelace")
    (destination / "^a1/contacts/ab1/c1.json").unlink()

    result = export_contacts(destination, output)

    assert result.exit_code == 1
    assert [p.item_id for p in result.problems] == ["c1"]


def test_calendars_are_merged_per_calendar_with_unique_timezones(backup, destination, output):
    backup.containers(
        "calendars",
        "calendars",
        [{"id": "cal1", "name": "Work"}, {"id": "cal2", "name": "Home/Family"}],
    )
    add_event(backup, "ev1", "Standup", ["cal1"])
    add_event(backup, "ev2", "Review", ["cal1", "cal2"])

    result = export_calendars(destination, output)

    assert result.exit_code == 0
    assert (result.containers, result.items, result.copies) == (2, 2, 3)
    work = Calendar.from_ical((output / "Work.ics").read_bytes())
    assert sorted(str(e["SUMMARY"]) for e in work.walk("VEVENT")) == ["Review", "Standup"]
    assert [str(z["TZID"]) for z in work.walk("VTIMEZONE")] == ["Europe/Paris"]
    family = Calendar.from_ical((output / "Home%2FFamily.ics").read_bytes())
    assert [str(e["SUMMARY"]) for e in family.walk("VEVENT")] == ["Review"]


def test_pim_export_refuses_a_non_empty_output(backup, destination, output):
    add_card(backup, "c1", "Ada")
    output.mkdir()
    (output / "x").write_text("x")

    with pytest.raises(ExportError, match="not empty"):
        export_contacts(destination, output)
