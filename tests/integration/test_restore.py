"""Back up a seeded account, then restore it to an empty one and to itself."""

import json
import os
import uuid
from pathlib import Path

import pytest
import tomli_w
from typer.testing import CliRunner

from jmapvault.cli import app
from tests.integration.conftest import (
    ADMIN_PASSWORD_ENV,
    ADMIN_USER_ENV,
    DOMAIN_ENV,
    URL_ENV,
    Account,
)
from tests.integration.seed import CALENDARS, CONTACTS, JMAP, SIEVE, JmapUser, StalwartAdmin

pytestmark = pytest.mark.integration

PHOTO = b"\x89PNG not really"


@pytest.fixture(scope="module")
def other():
    """An empty account to migrate to."""
    url = os.environ[URL_ENV]
    admin = StalwartAdmin(url, os.environ[ADMIN_USER_ENV], os.environ[ADMIN_PASSWORD_ENV])
    username, password = admin.create_user(
        f"to{uuid.uuid4().hex[:10]}", domain=os.environ.get(DOMAIN_ENV, "itest.local")
    )
    admin.close()
    user = JmapUser(url, username, password)
    yield user, password
    user.close()


@pytest.fixture
def migrate(monkeypatch, workdir: Path, account: Account, destination: Path, other):
    user, password = other
    config = workdir / "other.toml"
    profile = {"server": account.url, "user": user.username, "destination": str(workdir / "none")}
    config.write_text(tomli_w.dumps({"profiles": {"other": profile}}))
    monkeypatch.setenv("JMAPVAULT_PASSWORD", password)

    def invoke(data_type: str, *args: str):
        command = ["--config", str(config), "restore", data_type, "--from", str(destination)]
        return CliRunner().invoke(app, [*command, *args])

    return invoke


def listing(user: JmapUser, object_type: str, capability: str) -> list[dict]:
    using = [f"{JMAP}core", capability]
    return user.call(f"{object_type}/get", {"ids": None}, using=using)["list"]


def mail(user: JmapUser) -> list:
    boxes = {m["id"]: m for m in listing(user, "Mailbox", f"{JMAP}mail")}

    def path(mailbox_id: str) -> str:
        box = boxes[mailbox_id]
        return f"{path(box['parentId'])}/{box['name']}" if box["parentId"] else box["name"]

    properties = ["messageId", "keywords", "receivedAt", "size", "mailboxIds"]
    emails = user.call("Email/get", {"ids": None, "properties": properties})["list"]
    return sorted(
        (
            e["messageId"],
            sorted(e["keywords"]),
            e["receivedAt"],
            e["size"],
            sorted(path(m) for m in e["mailboxIds"]),
        )
        for e in emails
    )


def events(user: JmapUser) -> list:
    keys = ("uid", "title", "start", "duration", "timeZone", "recurrenceRule", "participants")
    return sorted(
        json.dumps({k: e.get(k) for k in keys}, sort_keys=True)
        for e in listing(user, "CalendarEvent", CALENDARS)
    )


def test_backup_with_a_photo_and_a_recurring_event(cli, account: Account):
    user, seeded = account.user, account.seeded
    card = {
        "@type": "Card",
        "version": "1.0",
        "uid": f"urn:uuid:{uuid.uuid4()}",
        "addressBookIds": {seeded.address_book_id: True},
        "name": {"full": "With Photo"},
        "media": {"p": {"@type": "Media", "kind": "photo", "blobId": user.upload(PHOTO)}},
    }
    user.call("ContactCard/set", {"create": {"c": card}}, using=[f"{JMAP}core", CONTACTS])
    event = {
        "@type": "Event",
        "calendarIds": {seeded.calendar_id: True},
        "uid": str(uuid.uuid4()),
        "title": "Weekly",
        "start": "2026-03-02T09:00:00",
        "duration": "PT1H",
        "timeZone": "Europe/Paris",
        "recurrenceRule": {"@type": "RecurrenceRule", "frequency": "weekly", "count": 4},
        "recurrenceOverrides": {"2026-03-09T09:00:00": {"title": "Moved"}},
        "participants": {
            "p": {
                "@type": "Participant",
                "calendarAddress": "mailto:guest@example.org",
                "roles": {"attendee": True},
            }
        },
    }
    user.call("CalendarEvent/set", {"create": {"e": event}}, using=[f"{JMAP}core", CALENDARS])
    result = cli("backup", "--progress", "none")
    assert result.exit_code == 0, result.output


def test_dry_run_changes_nothing(migrate, other):
    before = mail(other[0]), listing(other[0], "Mailbox", f"{JMAP}mail")
    result = migrate("mail")
    assert result.exit_code == 0, result.output
    assert "Nothing was written" in result.output
    assert (mail(other[0]), listing(other[0], "Mailbox", f"{JMAP}mail")) == before


def test_mail_migrates_exactly_and_only_once(migrate, account: Account, other):
    for expected in ("21 created", "0 created, 0 replaced, 21 already there"):
        result = migrate("mail", "--apply")
        assert result.exit_code == 0, result.output
        assert expected in result.output
        assert mail(other[0]) == mail(account.user)


def test_contacts_migrate_with_the_photo_into_the_default_book(migrate, other):
    for expected in ("4 created", "4 already there"):
        result = migrate("contacts", "--apply")
        assert result.exit_code == 0, result.output
        assert expected in result.output
    assert len(listing(other[0], "AddressBook", CONTACTS)) == 1
    cards = {c["name"]["full"]: c for c in listing(other[0], "ContactCard", CONTACTS)}
    assert set(cards) == {"Ada Lovelace", "Grace Hopper", "Alan Turing", "With Photo"}
    blob_id = cards["With Photo"]["media"]["p"]["blobId"]
    url = other[0].session["downloadUrl"]
    for key, value in {
        "accountId": other[0].account_id,
        "blobId": blob_id,
        "name": "x",
        "type": "image/png",
    }.items():
        url = url.replace(f"{{{key}}}", value)
    assert other[0].http.get(url).raise_for_status().content == PHOTO


def test_contact_copies_beside_the_originals(migrate, other):
    for expected in ("4 created", "4 already there"):
        result = migrate("contacts", "--into", "Old", "--apply")
        assert result.exit_code == 0, result.output
        assert expected in result.output
    assert len(listing(other[0], "ContactCard", CONTACTS)) == 8


def test_calendars_migrate(migrate, account: Account, other):
    for expected in ("3 created", "3 already there"):
        result = migrate("calendars", "--apply")
        assert result.exit_code == 0, result.output
        assert expected in result.output
    assert events(other[0]) == events(account.user)
    replaced = migrate("calendars", "--on-conflict", "replace", "--apply")
    assert replaced.exit_code == 0, replaced.output


def test_sieve_and_settings_migrate(migrate, other):
    result = migrate("sieve", "--apply")
    assert result.exit_code == 0, result.output
    scripts = listing(other[0], "SieveScript", SIEVE)
    assert "seed-filter" in {s["name"] for s in scripts}
    assert not any(s["isActive"] for s in scripts)
    # Stalwart refuses an identity for an address that is not the account's own.
    result = migrate("settings", "--apply")
    assert result.exit_code == 1, result.output
    assert "not configured for this account" in result.output


def test_undo_a_deletion_in_the_same_account(cli, account: Account):
    user, seeded = account.user, account.seeded
    before = mail(user), events(user)
    user.destroy_email(seeded.emails["Shared message"])
    user.destroy_event(seeded.event_ids[0])
    user.destroy_card(seeded.cards["Ada Lovelace"])
    assert cli("backup", "--progress", "none").exit_code == 0
    for data_type in ("mail", "calendars", "contacts"):
        result = cli("restore", data_type, "--deleted", "--apply")
        assert result.exit_code == 0, result.output
        assert "1 created" in result.output
    assert (mail(user), events(user)) == before
    assert cli("backup", "--progress", "none").exit_code == 0
    assert cli("verify", "--deep").exit_code == 0
