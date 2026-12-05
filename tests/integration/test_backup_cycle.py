"""Full, incremental and dry-run backups of one seeded account, in order."""

import json
from pathlib import Path

import pytest

from jmapvault.exit_codes import ExitCode
from jmapvault.state import StateDB, state_db_path
from tests.integration.conftest import Account
from tests.integration.seed import CALENDARS, CONTACTS, MAIL, SIEVE

pytestmark = pytest.mark.integration

MAIL_COUNT = 21


def open_state(destination: Path) -> StateDB:
    return StateDB(state_db_path(destination), read_only=True)


def account_dir(destination: Path, account_id: str) -> Path:
    return destination / account_id


def read_index(destination: Path, account_id: str) -> dict[str, dict]:
    path = account_dir(destination, account_id) / "mail" / "index.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines() if line]
    return {row["id"]: row for row in rows}


def snapshot(destination: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(destination)): path.read_bytes()
        for path in destination.rglob("*")
        if path.is_file()
    }


def test_auth_test_reports_the_user(cli, account: Account):
    result = cli("auth", "test")

    assert result.exit_code == ExitCode.OK, result.output
    assert account.username in result.output


def test_discover_json_lists_supported_types(cli):
    result = cli("discover", "--json")

    assert result.exit_code == ExitCode.OK, result.output
    report = json.loads(result.stdout)
    status = {item["data_type"]: item["status"] for item in report["capabilities"]}
    assert status["mail"] == "supported"
    assert status["contacts"] == "supported"
    assert status["sieve"] == "supported"
    assert status["calendars"] == "supported-beta"


def test_first_backup_writes_every_type(cli, account: Account, destination: Path):
    result = cli("backup", "--progress", "none")

    assert result.exit_code == ExitCode.OK, result.output
    root = account_dir(destination, account.user.account_id)
    seeded = account.seeded
    index = read_index(destination, account.user.account_id)
    assert set(index) == set(seeded.emails.values())
    assert len(index) == MAIL_COUNT
    shared = index[seeded.emails["Shared message"]]
    assert set(shared["mailboxIds"]) == {seeded.mailboxes["Inbox"], seeded.mailboxes["Projects"]}
    seen = index[seeded.emails["Seed message 00"]]
    assert seen["keywords"]["$seen"] and seen["keywords"]["$flagged"]
    mailboxes = json.loads((root / "mail" / "mailboxes.json").read_text())
    names = {box["name"] for box in mailboxes}
    assert {"Inbox", "Projects", "Receipts", "Travel", "Alpha"} <= names
    assert len(list((root / "mail" / "objects").rglob("*.eml"))) == MAIL_COUNT
    contact_files = list((root / "contacts").rglob("*.json"))
    assert len([f for f in contact_files if f.parent.name == seeded.address_book_id]) == 3
    assert len(list((root / "contacts").rglob("*.vcf"))) == 3
    assert len(list((root / "sieve").glob("*.sieve"))) == 1
    assert len(list((root / "calendars").rglob("*.json"))) >= len(seeded.event_ids)
    assert len(list((root / "calendars").rglob("*.ics"))) == len(seeded.event_ids)


def test_status_and_deep_verify_succeed(cli):
    assert cli("status").exit_code == ExitCode.OK
    result = cli("verify", "--deep")
    assert result.exit_code == ExitCode.OK, result.output


def test_incremental_backup_reflects_exactly_the_mutations(
    cli, account: Account, destination: Path
):
    user, seeded = account.user, account.seeded
    account_id = user.account_id
    new_email = user.import_email("Brand new", "fresh\n", [seeded.mailboxes["Inbox"]], index=200)
    flagged = seeded.emails["Seed message 01"]
    user.update_email(flagged, {"keywords/$flagged": True, "keywords/$seen": True})
    moved = seeded.emails["Seed message 02"]
    user.update_email(moved, {"mailboxIds": {seeded.mailboxes["Travel"]: True}})
    destroyed = seeded.emails["Seed message 03"]
    user.destroy_email(destroyed)
    destroyed_event = seeded.event_ids[1]
    user.destroy_event(destroyed_event)
    updated_card = seeded.cards["Ada Lovelace"]
    user.update_card(updated_card, {"name/full": "Ada King"})
    destroyed_card = seeded.cards["Alan Turing"]
    user.destroy_card(destroyed_card)

    result = cli("backup", "--progress", "none")

    assert result.exit_code == ExitCode.OK, result.output
    index = read_index(destination, account_id)
    assert new_email in index
    assert destroyed not in index
    assert index[flagged]["keywords"]["$flagged"]
    assert set(index[moved]["mailboxIds"]) == {seeded.mailboxes["Travel"]}
    assert len(index) == MAIL_COUNT
    with open_state(destination) as db:
        tombstoned = {
            item.item_id
            for item in db.all_items()
            if item.deleted_at and item.account_id == account_id
        }
        assert tombstoned == {destroyed, destroyed_card, destroyed_event}
        live_events = db.live_item_ids(account_id, "CalendarEvent")
        live_cards = db.live_item_ids(account_id, "ContactCard")
        assert live_cards == {updated_card, seeded.cards["Grace Hopper"]}
    card_file = next(
        f for f in (account_dir(destination, account_id) / "contacts").rglob(f"{updated_card}.json")
    )
    assert live_events == {seeded.event_ids[0]}
    assert "Ada King" in card_file.read_text()
    assert cli("verify", "--deep").exit_code == ExitCode.OK


def test_dry_run_reports_and_writes_nothing(cli, account: Account, destination: Path):
    account.user.import_email("Pending", "later\n", [account.seeded.mailboxes["Inbox"]], index=300)
    before = snapshot(destination)

    result = cli("backup", "--dry-run", "--progress", "none")

    assert result.exit_code == ExitCode.OK, result.output
    assert snapshot(destination) == before
    with open_state(destination) as db:
        assert all(not run.dry_run for run in db.recent_runs())


@pytest.mark.parametrize("urn", [MAIL, CONTACTS, SIEVE, CALENDARS])
def test_server_advertises_capability(account: Account, urn: str):
    assert urn in account.user.capabilities
