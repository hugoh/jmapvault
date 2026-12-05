"""Sync correctness when the server changes while jmapvault lists or fetches."""

import hashlib
from collections.abc import Callable

import pytest

from jmapvault.state import Item, StateDB, state_db_path
from jmapvault.syncers.contacts import ContactsSyncer
from tests.mail_helpers import RAW_1, RAW_2, backup, make_profile, object_files

pytestmark = pytest.mark.anyio


def contacts_profile(destination, **overrides):
    return make_profile(destination, types=["contacts"], **overrides)


def stored(destination, data_type: str, item_id: str) -> Item | None:
    with StateDB(state_db_path(destination)) as db:
        return db.get_item("A1", data_type, item_id)


def card(destination, card_id: str) -> Item:
    found = stored(destination, "ContactCard", card_id)
    assert found is not None
    return found


def email(destination, email_id: str) -> Item:
    found = stored(destination, "Email", email_id)
    assert found is not None
    return found


def pending(destination, data_type: str) -> list[str]:
    with StateDB(state_db_path(destination)) as db:
        return db.pending_ids("A1", data_type)


def sync_state(destination, data_type: str) -> str | None:
    with StateDB(state_db_path(destination)) as db:
        return db.get_sync_state("A1", data_type)


def intercept_query(
    fake,
    method: str,
    action: Callable[[], None],
    *,
    later_pages_only: bool = True,
    once: bool = True,
) -> None:
    """Run ``action`` before the fake serves a ``/query`` page."""
    fired: list[bool] = []

    def wrap(original):
        def handler(account, arguments):
            if (arguments.get("position", 0) > 0 or not later_pages_only) and not (once and fired):
                fired.append(True)
                action()
            return original(account, arguments)

        return handler

    if method in getattr(fake, "_handlers", {}):
        fake._handlers[method] = wrap(fake._handlers[method])
    else:
        fake._email_query = wrap(fake._email_query)


def seed_cards(pim, count: int) -> list[str]:
    pim.add_address_book("A1", "ab1", "Personal")
    return [pim.add_contact("A1", f"Person {number}") for number in range(count)]


def seed_emails(server, count: int) -> list[str]:
    return [
        server.add_email("A1", f"Subject: {n}\r\n\r\nbody {n}\r\n".encode()).id
        for n in range(count)
    ]


def file_sha256(destination, relpath: str) -> str:
    return hashlib.sha256((destination / relpath).read_bytes()).hexdigest()


async def test_first_listing_restarts_when_an_earlier_card_is_deleted(pim, destination):
    pim.max_objects_in_get = 2
    ids = seed_cards(pim, 4)
    intercept_query(pim, "ContactCard/query", lambda: pim.destroy_contact("A1", ids[0]))

    report = await backup(contacts_profile(destination))

    assert report.exit_code == 0
    assert all(card(destination, card_id).deleted_at is None for card_id in ids[1:])
    assert pim.methods_called().count("ContactCard/query") > 2


async def test_resync_does_not_trash_a_card_shifted_out_of_the_listing(pim, destination):
    pim.max_objects_in_get = 2
    ids = seed_cards(pim, 4)
    profile = contacts_profile(destination)
    await backup(profile)
    pim.update_contact("A1", ids[3], name={"full": "x"})
    pim.expire_changes_before("A1", pim.contact_state(pim.accounts["A1"]))
    intercept_query(pim, "ContactCard/query", lambda: pim.destroy_contact("A1", ids[0]))

    report = await backup(profile)

    assert report.exit_code == 0
    shifted = card(destination, ids[2])
    assert shifted.deleted_at is None
    assert (destination / shifted.path).exists()
    assert card(destination, ids[0]).deleted_at is not None


async def test_resync_keeps_cards_missing_from_the_listing_that_still_exist(pim, destination):
    ids = seed_cards(pim, 3)
    profile = contacts_profile(destination)
    await backup(profile)
    pim.update_contact("A1", ids[1], name={"full": "Renamed"})
    pim.destroy_contact("A1", ids[2])
    pim.expire_changes_before("A1", pim.contact_state(pim.accounts["A1"]))
    original = pim._handlers["ContactCard/query"]

    def query_hiding_first_two(account, arguments):
        result = original(account, arguments)
        result["ids"] = [i for i in result["ids"] if i not in ids[:2]]
        result["total"] = len(result["ids"])
        return result

    pim._handlers["ContactCard/query"] = query_hiding_first_two

    report = await backup(profile)

    assert report.exit_code == 0
    assert card(destination, ids[0]).deleted_at is None
    renamed = card(destination, ids[1])
    assert renamed.deleted_at is None
    assert "Renamed" in (destination / renamed.path).read_text()
    assert card(destination, ids[2]).deleted_at is not None


async def test_listing_that_never_settles_keeps_items_but_not_the_state(pim, destination):
    pim.max_objects_in_get = 2
    ids = seed_cards(pim, 4)
    intercept_query(
        pim,
        "ContactCard/query",
        lambda: pim.update_contact("A1", ids[3], note="busy"),
        once=False,
    )

    report = await backup(contacts_profile(destination))

    assert report.exit_code == 1
    assert any("listing" in error.message for error in report.errors)
    assert all(card(destination, card_id).deleted_at is None for card_id in ids)
    assert sync_state(destination, "ContactCard") is None


async def test_mail_listing_restarts_when_an_earlier_email_is_deleted(server, destination):
    server.max_objects_in_get = 2
    ids = seed_emails(server, 4)
    intercept_query(server, "Email/query", lambda: server.destroy_email("A1", ids[0]))

    report = await backup(make_profile(destination))

    assert report.exit_code == 0
    assert all(email(destination, email_id).deleted_at is None for email_id in ids[1:])
    assert len(object_files(destination)) == 3


async def test_mail_resync_does_not_tombstone_an_email_shifted_out_of_the_listing(
    server, destination
):
    server.max_objects_in_get = 2
    ids = seed_emails(server, 4)
    profile = make_profile(destination)
    await backup(profile)
    server.set_keywords("A1", ids[3], ["$seen"])
    server.expire_changes_before("A1", server.accounts["A1"].email_state)
    intercept_query(server, "Email/query", lambda: server.destroy_email("A1", ids[0]))

    report = await backup(profile)

    assert report.exit_code == 0
    assert email(destination, ids[2]).deleted_at is None
    assert email(destination, ids[0]).deleted_at is not None


async def test_card_listed_beyond_the_state_then_updated_is_refreshed(pim, destination):
    pim.add_address_book("A1", "ab1", "Personal")
    added: list[str] = []
    intercept_query(
        pim,
        "ContactCard/query",
        lambda: added.append(pim.add_contact("A1", "Old Name")),
        later_pages_only=False,
    )
    profile = contacts_profile(destination)
    await backup(profile)
    [card_id] = added
    pim.update_contact("A1", card_id, name={"full": "New Name"})

    report = await backup(profile)

    assert report.exit_code == 0
    assert "New Name" in (destination / card(destination, card_id).path).read_text()


async def test_card_listed_beyond_the_state_then_destroyed_is_tombstoned(pim, destination):
    pim.add_address_book("A1", "ab1", "Personal")
    added: list[str] = []
    intercept_query(
        pim,
        "ContactCard/query",
        lambda: added.append(pim.add_contact("A1", "Gone soon")),
        later_pages_only=False,
    )
    profile = contacts_profile(destination)
    await backup(profile)
    [card_id] = added
    pim.destroy_contact("A1", card_id)

    report = await backup(profile)

    assert report.exit_code == 0
    assert card(destination, card_id).deleted_at is not None


async def test_email_listed_beyond_the_state_then_flagged_is_refreshed(server, destination):
    added: list[str] = []
    intercept_query(
        server,
        "Email/query",
        lambda: added.append(server.add_email("A1", RAW_1).id),
        later_pages_only=False,
    )
    profile = make_profile(destination)
    await backup(profile)
    [email_id] = added
    server.set_keywords("A1", email_id, ["$flagged"])

    report = await backup(profile)

    assert report.exit_code == 0
    assert email(destination, email_id).meta["keywords"] == {"$flagged": True}


async def test_update_after_an_item_error_is_not_lost(pim, destination):
    pim.add_address_book("A1", "ab1", "Personal")
    profile = contacts_profile(destination)
    await backup(profile)
    kept = pim.add_contact("A1", "Old Name")
    bad = pim.add_contact("A1", "Bad")
    pim.cards["A1"][bad]["addressBookIds"] = {}
    assert (await backup(profile)).exit_code == 1
    pim.update_contact("A1", kept, name={"full": "New Name"})
    pim.destroy_contact("A1", bad)

    report = await backup(profile)

    assert report.exit_code == 0
    assert "New Name" in (destination / card(destination, kept).path).read_text()
    assert pending(destination, "ContactCard") == []


async def test_destroy_after_an_item_error_is_not_lost(pim, destination):
    pim.add_address_book("A1", "ab1", "Personal")
    profile = contacts_profile(destination)
    await backup(profile)
    doomed = pim.add_contact("A1", "Gone soon")
    bad = pim.add_contact("A1", "Bad")
    pim.cards["A1"][bad]["addressBookIds"] = {}
    await backup(profile)
    pim.destroy_contact("A1", doomed)
    pim.destroy_contact("A1", bad)

    await backup(profile)

    assert card(destination, doomed).deleted_at is not None


async def test_failed_card_is_pending_and_the_state_advances(pim, destination):
    pim.add_address_book("A1", "ab1", "Personal")
    good = pim.add_contact("A1", "Good")
    bad = pim.add_contact("A1", "Bad")
    pim.cards["A1"][bad]["addressBookIds"] = {}
    profile = contacts_profile(destination)

    first = await backup(profile)

    assert first.exit_code == 1
    assert first.stats["A1/contacts"].pending == 1
    assert card(destination, good).deleted_at is None
    assert pending(destination, "ContactCard") == [bad]
    assert sync_state(destination, "ContactCard") == pim.contact_state(pim.accounts["A1"])

    pim.cards["A1"][bad]["addressBookIds"] = {"ab1": True}
    second = await backup(profile)

    assert second.exit_code == 0
    assert card(destination, bad).deleted_at is None
    assert pending(destination, "ContactCard") == []
    assert second.stats["A1/contacts"].pending == 0


async def test_pending_card_that_no_longer_exists_is_tombstoned(pim, destination):
    [card_id] = seed_cards(pim, 1)
    profile = contacts_profile(destination)
    await backup(profile)
    pim.update_contact("A1", card_id, name={"full": "Changed"})
    pim.api_failures["ContactCard/get"] = "serverFail"
    assert (await backup(profile)).exit_code == 1
    assert pending(destination, "ContactCard") == [card_id]
    pim.api_failures.clear()
    del pim.cards["A1"][card_id]

    report = await backup(profile)

    assert report.exit_code == 0
    assert card(destination, card_id).deleted_at is not None
    assert pending(destination, "ContactCard") == []


async def test_failed_download_is_pending_until_it_succeeds(server, destination):
    server.add_email("A1", RAW_1)
    bad = server.add_email("A1", RAW_2)
    server.failing_blobs = {bad.blob_id}
    profile = make_profile(destination)

    first = await backup(profile)

    assert first.exit_code == 1
    assert sync_state(destination, "Email") == server.accounts["A1"].email_state
    assert pending(destination, "Email") == [bad.id]
    with StateDB(state_db_path(destination)) as db:
        [entry] = db.pending_items("A1", "Email")
    assert entry.attempts == 1
    assert "404" in (entry.last_error or "")

    second = await backup(profile)

    assert second.exit_code == 1
    with StateDB(state_db_path(destination)) as db:
        assert db.pending_items("A1", "Email")[0].attempts == 2

    server.failing_blobs = set()
    third = await backup(profile)

    assert third.exit_code == 0
    assert email(destination, bad.id).deleted_at is None
    assert pending(destination, "Email") == []


async def test_pending_email_that_no_longer_exists_is_dropped(server, destination):
    bad = server.add_email("A1", RAW_1)
    server.failing_blobs = {bad.blob_id}
    profile = make_profile(destination)
    await backup(profile)
    server.accounts["A1"].emails.clear()

    report = await backup(profile)

    assert report.exit_code == 0
    assert pending(destination, "Email") == []
    assert stored(destination, "Email", bad.id) is None


def fail_export_for(monkeypatch, name: str) -> None:
    original = ContactsSyncer.render_export

    def render(self, wire):
        if wire["name"]["full"] == name:
            raise ValueError("cannot export this card")
        return original(self, wire)

    monkeypatch.setattr(ContactsSyncer, "render_export", render)


async def test_export_failure_still_records_the_rewritten_json(pim, destination, monkeypatch):
    [card_id] = seed_cards(pim, 1)
    profile = contacts_profile(destination)
    await backup(profile)
    pim.update_contact("A1", card_id, name={"full": "Unexportable"})
    fail_export_for(monkeypatch, "Unexportable")

    report = await backup(profile)

    assert report.exit_code == 1
    assert [(e.item_id, "cannot export" in e.message) for e in report.errors] == [(card_id, True)]
    item = card(destination, card_id)
    assert item.meta["files"] == [item.path]
    assert item.sha256 == file_sha256(destination, item.path)
    assert "Unexportable" in (destination / item.path).read_text()
    assert sync_state(destination, "ContactCard") == pim.contact_state(pim.accounts["A1"])

    monkeypatch.undo()
    await backup(profile)

    item = card(destination, card_id)
    assert len(item.meta["files"]) == 2
    assert "FN:Unexportable" in (destination / item.meta["files"][1]).read_text()


async def test_enabling_vcard_export_later_backfills_untouched_cards(pim, destination):
    [card_id] = seed_cards(pim, 1)
    await backup(contacts_profile(destination, contacts={"exports": []}))
    assert len(card(destination, card_id).meta["files"]) == 1

    report = await backup(contacts_profile(destination))

    assert report.exit_code == 0
    files = card(destination, card_id).meta["files"]
    assert len(files) == 2
    assert (destination / files[1]).exists()


async def test_enabling_ics_export_later_backfills_untouched_events(pim, destination):
    pim.add_calendar("A1", "cal1", "Main")
    event_id = pim.add_event("A1", "Standup")
    await backup(make_profile(destination, types=["calendars"], calendars={"exports": []}))

    await backup(make_profile(destination, types=["calendars"]))

    event = stored(destination, "CalendarEvent", event_id)
    assert event is not None
    assert [path.endswith(".ics") for path in event.meta["files"]] == [False, True]
