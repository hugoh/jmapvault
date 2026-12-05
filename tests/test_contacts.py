import json

import pytest

from jmapvault.state import StateDB, state_db_path
from tests.mail_helpers import RecordingReporter, backup, make_profile, snapshot

pytestmark = pytest.mark.anyio


def profile_for(destination, **overrides):
    return make_profile(destination, types=["contacts"], **overrides)


def read_json(destination, relpath):
    return json.loads((destination / relpath).read_text())


def item(destination, card_id, account="A1"):
    with StateDB(state_db_path(destination)) as db:
        return db.get_item(account, "ContactCard", card_id)


def sync_state(destination, data_type, account="A1"):
    with StateDB(state_db_path(destination)) as db:
        return db.get_sync_state(account, data_type)


def seed(pim):
    pim.add_address_book("A1", "ab1", "Personal")
    pim.add_address_book("A1", "ab2", "Work")
    first = pim.add_contact("A1", "Ada Lovelace", emails={"e": {"address": "ada@example.com"}})
    second = pim.add_contact("A1", "Grace Hopper", books=["ab2"])
    return first, second


async def test_full_sync_writes_json_vcf_and_addressbooks(pim, destination):
    first, second = seed(pim)

    report = await backup(profile_for(destination))

    assert report.exit_code == 0
    stats = report.stats["A1/contacts"]
    assert (stats.new, stats.errors) == (2, 0)
    card = read_json(destination, f"^a1/contacts/ab1/{first}.json")
    assert card["name"] == {"full": "Ada Lovelace"}
    assert card["addressBookIds"] == {"ab1": True}
    vcf = (destination / f"^a1/contacts/ab1/{first}.vcf").read_bytes().decode()
    assert "FN:Ada Lovelace\r\n" in vcf
    assert "EMAIL:ada@example.com\r\n" in vcf
    assert (destination / f"^a1/contacts/ab2/{second}.json").exists()
    books = read_json(destination, "^a1/contacts/addressbooks.json")
    assert [book["id"] for book in books] == ["ab1", "ab2"]
    assert books[0]["name"] == "Personal"
    stored = item(destination, first)
    assert stored is not None
    assert stored.path == f"^a1/contacts/ab1/{first}.json"
    assert stored.sha256 is not None
    assert stored.meta["addressBookIds"] == ["ab1"]
    assert stored.meta["files"] == [stored.path, f"^a1/contacts/ab1/{first}.vcf"]
    account = pim.accounts["A1"]
    assert sync_state(destination, "ContactCard") == pim.contact_state(account)
    assert sync_state(destination, "AddressBook") == pim.address_book_state(account)


async def test_vcard_export_can_be_disabled(pim, destination):
    first, _ = seed(pim)

    await backup(profile_for(destination, contacts={"exports": []}))

    assert (destination / f"^a1/contacts/ab1/{first}.json").exists()
    assert not list((destination / "^a1/contacts").rglob("*.vcf"))


async def test_card_in_several_address_books_is_stored_under_first_sorted_id(pim, destination):
    pim.add_address_book("A1", "ab1", "Personal")
    pim.add_address_book("A1", "ab2", "Work")
    card_id = pim.add_contact("A1", "Shared", books=["ab2", "ab1"])

    await backup(profile_for(destination))

    assert (destination / f"^a1/contacts/ab1/{card_id}.json").exists()
    assert not (destination / f"^a1/contacts/ab2/{card_id}.json").exists()
    stored = item(destination, card_id)
    assert stored is not None
    assert stored.meta["addressBookIds"] == ["ab1", "ab2"]


async def test_second_run_without_changes_fetches_nothing(pim, destination):
    seed(pim)
    await backup(profile_for(destination))
    before = snapshot(destination / "^a1")
    pim.api_calls.clear()

    report = await backup(profile_for(destination))

    stats = report.stats["A1/contacts"]
    assert (stats.new, stats.updated, stats.deleted) == (0, 0, 0)
    methods = pim.methods_called()
    assert "ContactCard/changes" in methods
    assert "ContactCard/get" not in methods
    assert "ContactCard/query" not in methods
    assert snapshot(destination / "^a1") == before


async def test_incremental_create_update_destroy(pim, destination):
    first, second = seed(pim)
    await backup(profile_for(destination))
    pim.api_calls.clear()
    created = pim.add_contact("A1", "Alan Turing")
    pim.update_contact("A1", first, name={"full": "Ada King"})
    pim.destroy_contact("A1", second)

    report = await backup(profile_for(destination))

    stats = report.stats["A1/contacts"]
    assert (stats.new, stats.updated, stats.deleted) == (1, 1, 1)
    assert "ContactCard/query" not in pim.methods_called()
    assert (
        read_json(destination, f"^a1/contacts/ab1/{created}.json")["name"]["full"] == "Alan Turing"
    )
    assert read_json(destination, f"^a1/contacts/ab1/{first}.json")["name"]["full"] == "Ada King"
    assert "FN:Ada King" in (destination / f"^a1/contacts/ab1/{first}.vcf").read_text()
    gone = item(destination, second)
    assert gone is not None
    assert gone.deleted_at is not None
    assert sync_state(destination, "ContactCard") == pim.contact_state(pim.accounts["A1"])


async def test_update_moving_between_address_books_relocates_files(pim, destination):
    first, _ = seed(pim)
    await backup(profile_for(destination))

    pim.update_contact("A1", first, addressBookIds={"ab2": True})
    await backup(profile_for(destination))

    assert not (destination / f"^a1/contacts/ab1/{first}.json").exists()
    assert not (destination / f"^a1/contacts/ab1/{first}.vcf").exists()
    assert (destination / f"^a1/contacts/ab2/{first}.json").exists()
    assert (destination / f"^a1/contacts/ab2/{first}.vcf").exists()


async def test_destroy_without_allow_delete_moves_files_to_trash(pim, destination):
    first, _ = seed(pim)
    await backup(profile_for(destination))
    pim.destroy_contact("A1", first)

    await backup(profile_for(destination))

    assert not (destination / f"^a1/contacts/ab1/{first}.json").exists()
    assert not (destination / f"^a1/contacts/ab1/{first}.vcf").exists()
    assert (destination / f"^a1/.trash/contacts/ab1/{first}.json").exists()
    assert (destination / f"^a1/.trash/contacts/ab1/{first}.vcf").exists()


async def test_destroy_with_allow_delete_removes_files_after_grace(pim, destination):
    first, _ = seed(pim)
    profile = profile_for(destination, allow_delete=True, delete_grace_days=30)
    await backup(profile)
    pim.destroy_contact("A1", first)

    await backup(profile)

    assert (destination / f"^a1/contacts/ab1/{first}.json").exists()
    assert item(destination, first) is not None

    await backup(profile_for(destination, allow_delete=True, delete_grace_days=0))

    assert not (destination / f"^a1/contacts/ab1/{first}.json").exists()
    assert not (destination / f"^a1/contacts/ab1/{first}.vcf").exists()
    assert not (destination / "^a1/.trash").exists()
    assert item(destination, first) is None


async def test_resync_when_changes_cannot_be_calculated(pim, destination):
    first, second = seed(pim)
    await backup(profile_for(destination))
    stored_state = sync_state(destination, "ContactCard")
    assert stored_state is not None
    added = pim.add_contact("A1", "Alan Turing")
    pim.update_contact("A1", first, name={"full": "Ada King"})
    pim.destroy_contact("A1", second)
    pim.expire_changes_before("A1", pim.contact_state(pim.accounts["A1"]))
    reporter = RecordingReporter()

    report = await backup(profile_for(destination), reporter=reporter)

    assert report.exit_code == 0
    assert any("resync" in message for message in reporter.messages)
    assert "ContactCard/query" in pim.methods_called()
    stats = report.stats["A1/contacts"]
    assert (stats.new, stats.updated, stats.deleted) == (1, 1, 1)
    assert (destination / f"^a1/contacts/ab1/{added}.json").exists()
    assert read_json(destination, f"^a1/contacts/ab1/{first}.json")["name"]["full"] == "Ada King"
    assert (destination / f"^a1/.trash/contacts/ab2/{second}.json").exists()
    assert sync_state(destination, "ContactCard") == pim.contact_state(pim.accounts["A1"])


async def test_dry_run_writes_nothing(pim, destination):
    seed(pim)
    reporter = RecordingReporter()

    report = await backup(profile_for(destination), dry_run=True, reporter=reporter)

    assert report.stats["A1/contacts"].new == 2
    assert any("A1 contacts: 2 new" in message for message in reporter.messages)
    assert not destination.exists() or snapshot(destination) == {}


async def test_card_fetch_error_is_recorded_and_state_not_advanced(pim, destination):
    seed(pim)
    pim.api_failures["ContactCard/get"] = "serverFail"

    report = await backup(profile_for(destination))

    assert report.exit_code == 1
    assert report.stats["A1/contacts"].errors == 1
    assert sync_state(destination, "ContactCard") is None


async def test_contacts_skipped_when_capability_not_advertised(pim, destination):
    seed(pim)
    del pim.accounts["A1"].capabilities["urn:ietf:params:jmap:contacts"]

    report = await backup(profile_for(destination))

    assert "A1/contacts" not in report.stats
    assert not any(name.startswith(("AddressBook", "ContactCard")) for name in pim.methods_called())
