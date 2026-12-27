import hashlib
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from jmapvault.cli import app
from jmapvault.errors import JmapvaultError
from jmapvault.meta import ensure_meta
from jmapvault.progress import QuietReporter
from jmapvault.restore import Conflict, RestoreError, RestoreOptions, run_restore
from jmapvault.session import connect
from tests.fake_jmap import BASE
from tests.fake_jmap_writable import FakeWritableServer
from tests.mail_helpers import backup, make_profile, object_files, snapshot

pytestmark = pytest.mark.anyio


def message(name: str, *, message_id: bool = True) -> bytes:
    header = f"Message-ID: <{name}@x>\r\n" if message_id else ""
    return f"From: b@x\r\n{header}Subject: {name}\r\n\r\nbody {name}\r\n".encode()


@pytest.fixture
def source(destination):
    """Backs up a server the test fills, then lets the test restore to another one."""

    class Source:
        def __init__(self) -> None:
            self.server = FakeWritableServer()

        async def backup(self, *types, **overrides):
            with respx.mock:
                self.server.install()
                ensure_meta(destination, server=BASE, user="alice@example.com")
                profile = make_profile(destination, types=list(types), **overrides)
                assert (await backup(profile)).exit_code == 0

    return Source()


async def restore(destination, data_type, **options: Any):
    values: dict[str, Any] = {"apply": True, **options}
    profile = make_profile(destination, types=["mail", "contacts", "calendars"])
    client = await connect(profile, httpx.BasicAuth("alice@example.com", "pw"))
    async with client:
        return await run_restore(
            destination,
            data_type,
            profile,
            client,
            RestoreOptions(**values),
            QuietReporter(),
        )


def mail_by_subject(server):
    paths = {m["id"]: m["name"] for m in server.accounts["A1"].mailboxes}
    return {
        email.raw.split(b"Subject: ")[1].split(b"\r\n")[0].decode(): (
            {paths[m] for m in email.mailbox_ids},
            set(email.keywords),
            email.received_at,
        )
        for email in server.accounts["A1"].emails
    }


async def fill_mail(source):
    server = source.server
    server.add_mailbox("A1", "p", "Projects")
    server.add_mailbox("A1", "pa", "Alpha", parent_id="p")
    server.add_mailbox("A1", "ia", "Sub", parent_id="inbox")
    server.add_mailbox("A1", "ib", "Deep", parent_id="ia")
    server.add_mailbox("A1", "empty", "Empty")
    server.add_email("A1", message("one"), mailboxes=["inbox"], keywords=["$seen", "custom"])
    server.add_email("A1", message("two"), mailboxes=["pa", "ib"])
    server.add_email("A1", message("three", message_id=False), mailboxes=["ia"])
    await source.backup("mail")


async def test_mail_dry_run_writes_nothing_and_says_what_it_would(source, writable, destination):
    await fill_mail(source)
    before = snapshot(destination)
    result = await restore(destination, "mail", apply=False)
    assert (result.created, result.skipped, result.exit_code) == (3, 0, 0)
    assert result.containers_created == [
        "Empty", "Inbox/Sub", "Inbox/Sub/Deep", "Projects", "Projects/Alpha",
    ]  # fmt: skip
    assert result.placements["Projects/Alpha"] == 1
    assert writable.writes() == []
    assert snapshot(destination) == before


async def test_mail_round_trip_keeps_mailboxes_keywords_and_dates(source, writable, destination):
    await fill_mail(source)
    # The target's ids mean other things: matching must not go by them.
    writable.accounts["A1"].mailboxes = [
        {"id": "inbox", "name": "Empty", "parentId": None, "role": None, "sortOrder": 1},
        {"id": "p", "name": "INBOX", "parentId": None, "role": "inbox", "sortOrder": 1},
    ]
    result = await restore(destination, "mail")
    assert (result.created, result.problems, result.exit_code) == (3, [], 0)
    restored, original = mail_by_subject(writable), mail_by_subject(source.server)
    assert restored.pop("one") == ({"INBOX"}, {"$seen", "custom"}, original.pop("one")[2])
    assert restored == original
    names = [str(m["name"]) for m in writable.accounts["A1"].mailboxes]
    assert sorted(names) == ["Alpha", "Archive", "Deep", "Empty", "INBOX", "Projects", "Sub"]

    again = await restore(destination, "mail")
    assert (again.created, again.skipped, again.containers_created) == (0, 3, [])
    assert len(writable.accounts["A1"].emails) == 3


async def test_only_missing_mail_is_restored_and_separate_copies_stay_two(
    source, writable, destination
):
    source.server.add_email("A1", message("twice"), mailboxes=["inbox"])
    source.server.add_email("A1", message("twice"), mailboxes=["archive"])
    await source.backup("mail")
    writable.add_email("A1", message("twice"), mailboxes=["archive"])
    result = await restore(destination, "mail")
    assert (result.created, result.skipped) == (1, 1)
    assert [set(e.mailbox_ids) for e in writable.accounts["A1"].emails] == [{"archive"}, {"inbox"}]


async def test_same_size_and_no_message_id_is_compared_by_content(source, writable, destination):
    source.server.add_email("A1", message("aaa", message_id=False))
    await source.backup("mail")
    writable.add_email("A1", message("bbb", message_id=False))
    assert (await restore(destination, "mail")).created == 1


async def test_mail_replace_and_duplicate(source, writable, destination):
    source.server.add_email("A1", message("one"), mailboxes=["archive"], keywords=["$seen"])
    await source.backup("mail")
    writable.add_email("A1", message("one"), mailboxes=["inbox"])
    assert (await restore(destination, "mail")).skipped == 1
    assert mail_by_subject(writable)["one"][0] == {"Inbox"}

    result = await restore(destination, "mail", conflict=Conflict.replace)
    assert (result.replaced, result.created) == (1, 0)
    assert mail_by_subject(writable)["one"][:2] == ({"Archive"}, {"$seen"})
    assert (await restore(destination, "mail", conflict=Conflict.replace)).replaced == 0

    assert (await restore(destination, "mail", conflict=Conflict.duplicate)).created == 1
    assert len(writable.accounts["A1"].emails) == 2


async def test_mail_into_a_folder_beside_live_mail(source, writable, destination):
    await fill_mail(source)
    writable.add_email("A1", message("one"))
    result = await restore(destination, "mail", into="Restored/2026", containers=("Inbox",))
    assert (result.created, result.skipped) == (1, 0)
    assert result.containers_created == ["Restored", "Restored/2026", "Restored/2026/Inbox"]
    assert [m["role"] for m in writable.accounts["A1"].mailboxes[2:]] == [None, None, None]
    again = await restore(destination, "mail", into="Restored/2026", containers=("Inbox",))
    assert (again.created, again.skipped) == (0, 1)


async def test_deleted_mail_is_restored_once_and_trash_is_pointed_out(
    source, writable, destination
):
    server = source.server
    server.add_mailbox("A1", "tr", "Trash", role="trash")
    keep = server.add_email("A1", message("keep"))
    gone = [server.add_email("A1", message("gone"), mailboxes=["tr"]) for _ in range(2)]
    moved = server.add_email("A1", message("moved"))
    await source.backup("mail")
    for email in [*gone, moved]:
        server.destroy_email("A1", email.id)
    await source.backup("mail")
    writable.add_email("A1", message("moved"), mailboxes=["archive"])

    result = await restore(destination, "mail", deleted=True)
    assert (result.created, result.skipped) == (1, 1)
    assert set(mail_by_subject(writable)) == {"gone", "moved"}
    assert "trash" in result.notes[0]
    unknown = await restore(destination, "mail", ids=("nope",))
    assert unknown.exit_code == 2
    assert "not in the backup: nope" in (unknown.fatal or "")
    assert (await restore(destination, "mail", ids=(keep.id,), apply=False)).created == 1


async def test_mail_from_an_older_copy_of_a_vault_that_purges(
    source, writable, destination, tmp_path
):
    """allow_delete without a grace period, with history kept by restic."""
    import shutil

    email = source.server.add_email("A1", message("gone"))
    source.server.add_email("A1", message("kept"))
    await source.backup("mail", allow_delete=True, delete_grace_days=0)
    old = tmp_path / "snapshot"
    shutil.copytree(destination, old)
    source.server.destroy_email("A1", email.id)
    await source.backup("mail", allow_delete=True, delete_grace_days=0)
    writable.add_email("A1", message("kept"))

    result = await restore(old, "mail")
    assert (result.created, result.skipped) == (1, 1)
    assert set(mail_by_subject(writable)) == {"gone", "kept"}


async def test_date_selection(source, writable, destination):
    from datetime import UTC, datetime

    for day in (1, 2, 3):
        source.server.add_email("A1", message(f"d{day}"), received_at=f"2026-05-0{day}T10:00:00Z")
    await source.backup("mail")
    result = await restore(
        destination,
        "mail",
        since=datetime(2026, 5, 2, tzinfo=UTC),
        before=datetime(2026, 5, 3, tzinfo=UTC),
    )
    assert result.created == 1
    assert set(mail_by_subject(writable)) == {"d2"}


async def test_failures_are_per_item_except_hopeless_ones(source, writable, destination):
    source.server.add_email("A1", message("good"))
    source.server.add_email("A1", message("damaged"))
    await source.backup("mail")
    digest = hashlib.sha256(message("damaged")).hexdigest()
    next(p for p in object_files(destination) if digest in p.name).write_bytes(b"junk")
    result = await restore(destination, "mail")
    assert (result.created, len(result.problems), result.exit_code) == (1, 1, 1)

    writable.accounts["A1"].emails.clear()
    writable.set_refusals["Email/import"] = {"type": "overQuota"}
    result = await restore(destination, "mail")
    assert result.exit_code == 2
    assert "overQuota" in (result.fatal or "")

    writable.set_refusals.clear()
    writable.api_failures["Email/import"] = "accountReadOnly"
    assert (await restore(destination, "mail")).exit_code == 2


async def test_a_refused_role_does_not_cost_the_mailbox(source, writable, destination):
    source.server.add_mailbox("A1", "r", "Odd", role="refused")
    source.server.add_email("A1", message("one"), mailboxes=["r"])
    await source.backup("mail")
    result = await restore(destination, "mail")
    assert result.problems == []
    assert mail_by_subject(writable)["one"][0] == {"Odd"}


async def test_target_account_rules(source, writable, destination):
    source.server.add_email("A1", message("one"))
    source.server.add_email("A2", message("shared"))
    await source.backup("mail", accounts="all")
    with pytest.raises(JmapvaultError, match="--account"):
        await restore(destination, "mail")
    result = await restore(destination, "mail", account="A2", apply=False)
    assert result.target_account == "A2"
    del writable.accounts["A2"]
    with pytest.raises(RestoreError, match="--to-account"):
        await restore(destination, "mail", account="A2")
    writable.accounts["A1"].is_read_only = True
    with pytest.raises(RestoreError, match="read-only"):
        await restore(destination, "mail", account="A2", to_account="A1")


async def fill_contacts(source):
    server = source.server
    server.add_address_book("A1", "ab1", "Alice's default")
    server.add_address_book("A1", "ab2", "Work")
    photo = {"p": {"kind": "photo", "blobId": server.add_blob(b"photo"), "mediaType": "image/png"}}
    ada = server.add_contact("A1", "Ada", media=photo)
    server.add_contact("A1", "Bob", books=["ab1", "ab2"])
    group = {f"urn:uuid:{ada}": True}
    server.add_contact("A1", "Team", books=["ab2"], kind="group", members=group)
    await source.backup("contacts")


def cards(server):
    return {card["name"]["full"]: card for card in server.cards["A1"].values()}


async def test_contacts_round_trip_with_photos_and_default_book(source, writable, destination):
    await fill_contacts(source)
    writable.add_address_book("A1", "x", "Bob's default")
    result = await restore(destination, "contacts")
    assert (result.created, result.problems) == (3, [])
    assert result.containers_created == ["Work"]
    restored = cards(writable)
    photo = restored["Ada"]["media"]["p"]["blobId"]
    assert writable.uploads[photo] == b"photo"
    assert writable.upload_types[photo] == "image/png"
    assert restored["Ada"]["addressBookIds"] == {"x": True}
    assert len(restored["Bob"]["addressBookIds"]) == 2
    assert (await restore(destination, "contacts")).skipped == 3


async def test_contact_copies_get_their_own_uid_and_groups_follow(source, writable, destination):
    await fill_contacts(source)
    await restore(destination, "contacts")
    result = await restore(destination, "contacts", into="Old")
    assert (result.created, result.problems) == (3, [])
    copies = [c for c in writable.cards["A1"].values() if c["name"]["full"] in ("Ada", "Team")]
    ada, team = (c for c in copies[2:])
    assert ada["uid"] != copies[0]["uid"]
    assert team["members"] == {ada["uid"]: True}
    assert (await restore(destination, "contacts", into="Old")).skipped == 3
    assert (await restore(destination, "contacts", conflict=Conflict.duplicate)).created == 3
    assert (await restore(destination, "contacts", conflict=Conflict.duplicate)).skipped == 3


async def test_contact_replace_brings_back_the_old_version(source, writable, destination):
    await fill_contacts(source)
    await restore(destination, "contacts")
    card = cards(writable)["Bob"]
    card.update(name={"full": "Bob"}, nicknames={"n": {"name": "B"}}, titles={"t": {"name": "x"}})
    result = await restore(destination, "contacts", conflict=Conflict.replace)
    assert result.problems == []
    # Bob changed; Ada's photo gets a new blob id every time.
    assert (result.replaced, result.skipped) == (2, 1)
    assert "nicknames" not in cards(writable)["Bob"]


async def test_a_blob_missing_from_the_backup_is_dropped_and_reported(
    source, writable, destination
):
    await fill_contacts(source)
    from jmapvault.state import StateDB, state_db_path

    with StateDB(state_db_path(destination)) as db:
        item = next(i for i in db.live_items("A1", "ContactCard") if i.meta["blobs"])
        db.upsert_item(
            "A1", "ContactCard", item.item_id, path=item.path, sha256=item.sha256,
            meta={**item.meta, "blobs": {}},
        )  # fmt: skip
    result = await restore(destination, "contacts")
    assert (result.created, result.exit_code) == (3, 1)
    assert "1 photo" in result.problems[0].message
    assert cards(writable)["Ada"]["media"] == {}


async def test_deleted_events_come_back_without_invitations(source, writable, destination):
    server = source.server
    server.add_calendar("A1", "cal1", "Mine")
    server.add_calendar("A1", "cal2", "Gone")
    server.add_event("A1", "Live", isOrigin=True, utcStart="2026-03-01T09:00:00Z")
    event = server.add_event("A1", "Deleted", calendars=["cal2"], isOrigin=True)
    await source.backup("calendars")
    server.destroy_event("A1", event)
    server.calendars["A1"].pop()
    server.accounts["A1"].record("Calendar", "destroyed", "cal2")
    await source.backup("calendars")

    result = await restore(destination, "calendars", deleted=True)
    assert (result.created, result.problems) == (1, [])
    assert result.containers_created == ["Gone"]
    assert [e["title"] for e in writable.events["A1"].values()] == ["Deleted"]
    assert all(c["sendSchedulingMessages"] is False for c in writable.calls("CalendarEvent/set"))
    assert (await restore(destination, "calendars")).created == 1


async def test_sieve_scripts_come_back_inactive(source, writable, destination):
    source.server.add_sieve_script("A1", "s1", "main", b"keep;", active=True)
    source.server.add_sieve_script("A1", "s2", "other", b"stop;")
    await source.backup("sieve")
    result = await restore(destination, "sieve")
    assert result.created == 2
    assert "'main' was the active one" in result.notes[0]
    scripts = {s["name"]: s for s in writable.sieve_scripts["A1"].values()}
    assert not any(s["isActive"] for s in scripts.values())
    assert writable.sieve_blobs[scripts["main"]["blobId"]] == b"keep;"

    assert (await restore(destination, "sieve")).skipped == 2
    chosen = {"containers": ("main",)}
    assert (await restore(destination, "sieve", conflict=Conflict.replace, **chosen)).replaced == 1
    await restore(destination, "sieve", conflict=Conflict.duplicate, **chosen)
    names = {s["name"] for s in writable.sieve_scripts["A1"].values()}
    assert names == {"main", "other", "main (restored)"}


async def test_settings(source, writable, destination):
    server = source.server
    server.identities["A1"] = [
        {"id": "i1", "name": "Al", "email": "al@x", "textSignature": "bye", "mayDelete": True}
    ]
    server.vacation["A1"].update(isEnabled=True, subject="Away", textBody="gone")
    server.add_email("A1", message("one"))
    await source.backup("mail", "settings")
    result = await restore(destination, "settings")
    assert (result.created, result.replaced, result.problems) == (1, 1, [])
    assert writable.identities["A1"][0]["textSignature"] == "bye"
    assert writable.vacation["A1"]["subject"] == "Away"
    assert writable.vacation["A1"]["isEnabled"] is False
    assert (await restore(destination, "settings")).skipped == 2

    writable.vacation["A1"]["subject"] = "Mine"
    assert "another vacation" in (await restore(destination, "settings")).notes[0]
    await restore(destination, "settings", conflict=Conflict.replace)
    assert writable.vacation["A1"]["subject"] == "Away"


async def test_settings_are_found_without_any_item_in_the_backup(source, writable, destination):
    source.server.identities["A1"] = [{"id": "i1", "name": "Al", "email": "al@x"}]
    await source.backup("settings")
    assert (await restore(destination, "settings")).created == 1


async def test_cli_restores_a_snapshot_with_another_profile(
    source, writable, destination, tmp_path, monkeypatch
):
    source.server.add_email("A1", message("one"))
    await source.backup("mail")
    monkeypatch.setenv("JMAPVAULT_PASSWORD", "pw")
    config = tmp_path / "config.toml"
    config.write_text(
        "".join(
            f'[profiles.{name}]\nserver = "{BASE}"\nuser = "alice@example.com"\n'
            f'destination = "{tmp_path / name}"\n'
            for name in ("ro", "rw")
        )
    )

    def run(*args):
        import threading

        results = []
        command = ["--config", str(config), "--profile", "ro", "restore", *args]
        worker = threading.Thread(target=lambda: results.append(CliRunner().invoke(app, command)))
        worker.start()
        worker.join()
        return results[0]

    dry = run("mail", "--from", str(destination), "--to", "rw")
    assert dry.exit_code == 0, dry.output
    assert "Would restore mail" in dry.output
    assert "--apply" in dry.output
    assert writable.writes() == []
    done = run("mail", "--from", str(destination), "--to", "rw", "--apply")
    assert done.exit_code == 0, done.output
    assert "1 created" in done.output
    assert run("mail").exit_code == 2
    assert run("mail", "--from", str(destination), "--into", "a//b").exit_code == 2
    assert run("settings", "--on-conflict", "duplicate").exit_code == 2
