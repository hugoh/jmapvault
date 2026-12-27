from datetime import timedelta

import pytest
from icalendar import Calendar

from jmapvault.ical import jscalendar_to_ics


def convert(**fields):
    event = {
        "@type": "Event",
        "uid": "uid-1",
        "title": "Dentist",
        "updated": "2026-02-01T08:00:00Z",
        "start": "2026-03-01T10:00:00",
        "duration": "PT1H",
        **fields,
    }
    return jscalendar_to_ics(event).decode()


def lines(ics):
    return ics.replace("\r\n ", "").split("\r\n")


def events_of(ics):
    return Calendar.from_ical(ics).walk("VEVENT")


def test_calendar_wrapper_and_basic_fields():
    ics = convert(description="Bring card", status="confirmed", freeBusyStatus="busy")

    found = lines(ics)
    assert found[0] == "BEGIN:VCALENDAR"
    assert "VERSION:2.0" in found
    assert any(line.startswith("PRODID:") for line in found)
    assert "UID:uid-1" in found
    assert "DTSTAMP:20260201T080000Z" in found
    assert "SUMMARY:Dentist" in found
    assert "DESCRIPTION:Bring card" in found
    assert "STATUS:CONFIRMED" in found
    assert "TRANSP:OPAQUE" in found
    assert "DURATION:PT1H" in found


def test_timed_event_with_time_zone_uses_tzid_and_vtimezone():
    ics = convert(timeZone="Europe/Paris")

    found = lines(ics)
    assert "DTSTART;TZID=Europe/Paris:20260301T100000" in found
    assert "BEGIN:VTIMEZONE" in found
    assert "TZID:Europe/Paris" in found


def test_floating_event_has_no_zone():
    ics = convert(timeZone=None)

    assert "DTSTART:20260301T100000" in lines(ics)
    assert "BEGIN:VTIMEZONE" not in ics


def test_utc_event_uses_z_suffix():
    ics = convert(timeZone="Etc/UTC")

    assert "DTSTART:20260301T100000Z" in lines(ics)
    assert "BEGIN:VTIMEZONE" not in ics


def test_all_day_event_uses_dates_and_exclusive_end():
    ics = convert(start="2026-03-01T00:00:00", duration="P2D", showWithoutTime=True, timeZone=None)

    found = lines(ics)
    assert "DTSTART;VALUE=DATE:20260301" in found
    assert "DTEND;VALUE=DATE:20260303" in found
    assert not any(line.startswith("DURATION") for line in found)


def test_location_names_are_joined():
    ics = convert(locations={"l1": {"name": "Clinic"}, "l2": {"name": "Room 4"}})

    assert "LOCATION:Clinic\\, Room 4" in lines(ics)


def test_weekly_rule_with_by_day_and_until():
    ics = convert(
        timeZone="Europe/Paris",
        recurrenceRule={
            "frequency": "weekly",
            "interval": 2,
            "byDay": [{"day": "mo"}, {"day": "fr", "nthOfPeriod": -1}],
            "until": "2026-06-01T10:00:00",
        },
    )

    rrule = next(line for line in lines(ics) if line.startswith("RRULE:"))
    parts = dict(part.split("=") for part in rrule.removeprefix("RRULE:").split(";"))
    assert parts["FREQ"] == "WEEKLY"
    assert parts["INTERVAL"] == "2"
    assert parts["BYDAY"] == "MO,-1FR"
    assert parts["UNTIL"] == "20260601T080000Z"


def test_rfc8984_recurrence_rules_array_is_accepted():
    ics = convert(
        timeZone="Etc/UTC",
        recurrenceRules=[
            {"frequency": "monthly", "count": 3, "byMonthDay": [1, 15], "byMonth": ["1", "6"]}
        ],
    )

    rrule = next(line for line in lines(ics) if line.startswith("RRULE:"))
    parts = dict(part.split("=") for part in rrule.removeprefix("RRULE:").split(";"))
    assert parts["FREQ"] == "MONTHLY"
    assert parts["COUNT"] == "3"
    assert parts["BYMONTHDAY"] == "1,15"
    assert parts["BYMONTH"] == "1,6"


def test_excluded_occurrence_becomes_exdate():
    ics = convert(
        timeZone="Europe/Paris",
        recurrenceRule={"frequency": "weekly"},
        recurrenceOverrides={"2026-03-08T10:00:00": {"excluded": True}},
    )

    assert "EXDATE;TZID=Europe/Paris:20260308T100000" in lines(ics)
    assert len(events_of(ics)) == 1


def test_modified_override_becomes_second_vevent_with_recurrence_id():
    ics = convert(
        timeZone="Europe/Paris",
        recurrenceRule={"frequency": "weekly"},
        recurrenceOverrides={
            "2026-03-08T10:00:00": {"title": "Dentist (moved)", "start": "2026-03-08T14:00:00"}
        },
    )

    master, override = events_of(ics)
    assert "RRULE" in master
    assert "RRULE" not in override
    assert override["UID"] == "uid-1"
    assert str(override["SUMMARY"]) == "Dentist (moved)"
    assert override["RECURRENCE-ID"].dt.hour == 10
    assert override["DTSTART"].dt.hour == 14
    assert "RECURRENCE-ID;TZID=Europe/Paris:20260308T100000" in lines(ics)


def test_added_occurrence_becomes_rdate():
    ics = convert(
        timeZone="Europe/Paris",
        recurrenceRule={"frequency": "weekly", "count": 2},
        recurrenceOverrides={"2026-03-04T10:00:00": {}, "2026-03-05T10:00:00": {"title": "Extra"}},
    )

    master, *overrides = events_of(ics)
    assert "RDATE;TZID=Europe/Paris:20260304T100000,20260305T100000" in lines(ics)
    assert len(overrides) == 2
    assert all("RDATE" not in override for override in overrides)
    assert "EXDATE" not in master


def test_added_all_day_occurrence_becomes_a_date_rdate():
    ics = convert(
        start="2026-03-01T00:00:00",
        showWithoutTime=True,
        recurrenceOverrides={"2026-03-04T00:00:00": {}},
    )

    assert "RDATE;VALUE=DATE:20260304" in lines(ics)


def test_override_with_nested_patch_path_is_applied():
    ics = convert(
        timeZone="Etc/UTC",
        locations={"l1": {"name": "Clinic"}},
        recurrenceRule={"frequency": "daily"},
        recurrenceOverrides={"2026-03-02T10:00:00": {"locations/l1/name": "Home"}},
    )

    _, override = events_of(ics)
    assert str(override["LOCATION"]) == "Home"


def test_offset_alert_becomes_valarm():
    ics = convert(
        alerts={
            "a1": {"trigger": {"@type": "OffsetTrigger", "offset": "-PT15M"}},
            "a2": {"trigger": {"offset": "PT0S", "relativeTo": "end"}, "action": "email"},
        }
    )

    event = events_of(ics)[0]
    alarms = [component for component in event.subcomponents if component.name == "VALARM"]
    assert len(alarms) == 2
    first, second = alarms
    assert first["TRIGGER"].dt == timedelta(minutes=-15)
    assert first["ACTION"] == "DISPLAY"
    assert str(first["DESCRIPTION"]) == "Dentist"
    assert second["ACTION"] == "EMAIL"
    assert second["TRIGGER"].params["RELATED"] == "END"


def test_participants_become_organizer_and_attendees():
    ics = convert(
        participants={
            "p1": {
                "name": "Alice",
                "email": "alice@example.com",
                "roles": {"owner": True, "attendee": True},
                "participationStatus": "accepted",
            },
            "p2": {
                "name": "Bob",
                "email": "bob@example.com",
                "roles": {"attendee": True, "optional": True},
                "participationStatus": "needs-action",
                "expectReply": True,
                "kind": "individual",
            },
            "p3": {"name": "No address", "roles": {"attendee": True}},
        }
    )

    event = events_of(ics)[0]
    assert str(event["ORGANIZER"]) == "mailto:alice@example.com"
    assert event["ORGANIZER"].params["CN"] == "Alice"
    attendees = {str(a): a for a in event["ATTENDEE"]}
    assert set(attendees) == {"mailto:alice@example.com", "mailto:bob@example.com"}
    bob = attendees["mailto:bob@example.com"]
    assert bob.params["CN"] == "Bob"
    assert bob.params["PARTSTAT"] == "NEEDS-ACTION"
    assert bob.params["ROLE"] == "OPT-PARTICIPANT"
    assert bob.params["RSVP"] == "TRUE"


def test_organizer_calendar_address_without_owner_participant():
    ics = convert(organizerCalendarAddress="mailto:boss@example.com")

    assert "ORGANIZER:mailto:boss@example.com" in lines(ics)


def test_keywords_become_categories():
    ics = convert(keywords={"health": True, "family": True, "ignored": False})

    categories = next(line for line in lines(ics) if line.startswith("CATEGORIES:"))
    assert sorted(categories.removeprefix("CATEGORIES:").split(",")) == ["family", "health"]


def test_unknown_properties_are_skipped():
    ics = convert(**{"vendor:thing": {"a": 1}, "calendarIds": {"cal1": True}, "id": "x1"})

    assert "vendor" not in ics
    assert len(events_of(ics)) == 1


def test_output_is_deterministic():
    assert convert(timeZone="Europe/Paris") == convert(timeZone="Europe/Paris")


def test_event_without_timestamps_still_has_dtstamp():
    event = {"uid": "u", "start": "2026-03-01T10:00:00"}

    ics = jscalendar_to_ics(event).decode()

    assert "DTSTAMP:" in ics


def test_all_day_event_with_time_duration_rounds_up_to_whole_days():
    ics = convert(
        start="2026-03-01T00:00:00", duration="PT12H", showWithoutTime=True, timeZone=None
    )

    found = lines(ics)
    assert "DTEND;VALUE=DATE:20260302" in found
    assert not any(line.startswith("DURATION") for line in found)


def test_all_day_event_with_mixed_duration_rounds_up():
    ics = convert(
        start="2026-03-01T00:00:00", duration="P1DT1H", showWithoutTime=True, timeZone=None
    )

    assert "DTEND;VALUE=DATE:20260303" in lines(ics)


@pytest.mark.parametrize(
    ("declared", "organizer", "other"),
    [(None, "a", "b"), ("mailto:b@example.com", "b", "a")],
)
def test_several_owners_give_one_organizer_and_attendees(declared, organizer, other):
    ics = convert(
        organizerCalendarAddress=declared,
        participants={
            name: {"calendarAddress": f"mailto:{name}@example.com", "roles": {"owner": True}}
            for name in ("a", "b")
        },
    )

    event = events_of(ics)[0]
    assert str(event["ORGANIZER"]) == f"mailto:{organizer}@example.com"
    assert str(event["ATTENDEE"]) == f"mailto:{other}@example.com"


def test_excluded_recurrence_rules_become_exrule():
    ics = convert(
        timeZone="Etc/UTC",
        recurrenceRules=[{"frequency": "daily"}],
        excludedRecurrenceRules=[{"frequency": "weekly", "byDay": [{"day": "su"}]}],
    )

    assert "RRULE:FREQ=DAILY" in lines(ics)
    assert "EXRULE:FREQ=WEEKLY;BYDAY=SU" in lines(ics)
