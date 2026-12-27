"""Blobs of contacts and events, and containers gone from the server."""

import hashlib
import json

import pytest

from jmapvault.blobrefs import blob_references, replace_blob_ids
from jmapvault.export import ExportFormat, export_mail
from jmapvault.state import StateDB, state_db_path
from jmapvault.verify import verify_backup
from tests.mail_helpers import RAW_1, backup, make_profile

pytestmark = pytest.mark.anyio

PHOTO = b"\x89PNG photo"


def with_photo(blob_id):
    return {"media": {"p": {"kind": "photo", "blobId": blob_id, "mediaType": "image/png"}}}


def item(destination, item_id, data_type="ContactCard"):
    with StateDB(state_db_path(destination), read_only=True) as db:
        return db.get_item("A1", data_type, item_id)


def blob_files(destination):
    return sorted(destination.rglob("*.blob"))


def test_blob_references_are_found_and_replaced_everywhere():
    wire = {
        "links": {"a": {"blobId": "b1", "contentType": "image/png"}, "b": {"blobId": "b2"}},
        "recurrenceOverrides": {"2026-01-01T00:00:00": {"links/c/blobId": "b3", "title": "x"}},
        "title": "blobId",
    }
    assert blob_references(wire) == {"b1": "image/png", "b2": None, "b3": None}
    assert replace_blob_ids(wire, {"b1": "n1"}) == {
        "links": {"a": {"blobId": "n1", "contentType": "image/png"}},
        "recurrenceOverrides": {"2026-01-01T00:00:00": {"title": "x"}},
        "title": "blobId",
    }


async def test_a_photo_is_stored_verified_and_follows_its_contact(writable, destination):
    profile = make_profile(destination, types=["contacts"])
    card = writable.add_contact("A1", "Ada", **with_photo(writable.add_blob(PHOTO)))
    assert (await backup(profile)).exit_code == 0

    (stored,) = blob_files(destination)
    assert stored.read_bytes() == PHOTO
    assert hashlib.sha256(PHOTO).hexdigest() in stored.name
    assert verify_backup(destination, deep=True).problems == []

    writable.update_contact("A1", card, addressBookIds={"ab2": True})
    downloads = len(writable.downloads)
    assert (await backup(profile)).exit_code == 0
    assert len(writable.downloads) == downloads
    (moved,) = blob_files(destination)
    assert moved.parent.name == "ab2"

    moved.write_bytes(b"damaged")
    assert [p.kind for p in verify_backup(destination, deep=True).problems] == ["corrupt"]
    moved.write_bytes(PHOTO)
    writable.destroy_contact("A1", card)
    assert (await backup(profile)).exit_code == 0
    assert [".trash" in str(path) for path in blob_files(destination)] == [True]


async def test_a_missing_blob_is_reported_and_retried(writable, destination):
    profile = make_profile(destination, types=["contacts"])
    blob_id = writable.add_blob(PHOTO)
    card = writable.add_contact("A1", "Ada", **with_photo(blob_id))
    writable.failing_blobs.add(blob_id)
    report = await backup(profile)
    assert report.exit_code == 1
    assert blob_id in report.errors[0].message
    assert item(destination, card).meta["missingBlobs"] == [blob_id]

    writable.failing_blobs.clear()
    assert (await backup(profile)).exit_code == 0
    assert "missingBlobs" not in item(destination, card).meta
    assert len(blob_files(destination)) == 1


async def test_the_previous_photo_is_kept_until_the_new_one_is_saved(writable, destination):
    profile = make_profile(destination, types=["contacts"])
    card = writable.add_contact("A1", "Ada", **with_photo(writable.add_blob(PHOTO)))
    await backup(profile)
    new = writable.add_blob(b"new photo")
    writable.failing_blobs.add(new)
    writable.update_contact("A1", card, **with_photo(new))
    for _ in range(2):
        assert (await backup(profile)).exit_code == 1
        assert [path.read_bytes() for path in blob_files(destination)] == [PHOTO]
        assert verify_backup(destination, deep=True).problems == []

    writable.failing_blobs.clear()
    assert (await backup(profile)).exit_code == 0
    assert [path.read_bytes() for path in blob_files(destination)] == [b"new photo"]


async def test_a_vault_from_before_blobs_is_filled_in_once(writable, destination):
    profile = make_profile(destination, types=["contacts"])
    card = writable.add_contact("A1", "Ada", **with_photo(writable.add_blob(PHOTO)))
    await backup(profile)
    old = item(destination, card)
    blob_files(destination)[0].unlink()
    meta = {k: v for k, v in old.meta.items() if k != "blobs"}
    meta["files"] = [f for f in meta["files"] if not f.endswith(".blob")]
    with StateDB(state_db_path(destination)) as db:
        db.upsert_item("A1", "ContactCard", card, path=old.path, sha256=old.sha256, meta=meta)

    assert (await backup(profile)).exit_code == 0
    assert len(blob_files(destination)) == 1
    writable.api_calls.clear()
    await backup(profile)
    assert "ContactCard/get" not in writable.methods_called()


async def test_a_mailbox_index_from_before_subscriptions_is_rewritten_once(server, destination):
    profile = make_profile(destination)
    await backup(profile)
    index = destination / "^a1/mail/mailboxes.json"
    old = [
        {k: v for k, v in r.items() if k != "isSubscribed"} for r in json.loads(index.read_text())
    ]
    index.write_text(json.dumps(old))
    await backup(profile)
    assert all("isSubscribed" in row for row in json.loads(index.read_text()))
    server.api_calls.clear()
    await backup(profile)
    assert "Mailbox/get" not in server.methods_called()


def drop_mailbox(server, mailbox_id):
    account = server.accounts["A1"]
    account.mailboxes = [m for m in account.mailboxes if m["id"] != mailbox_id]
    account.record("Mailbox", "destroyed", mailbox_id)


async def test_a_removed_mailbox_still_names_its_deleted_mail(server, destination, tmp_path):
    server.add_mailbox("A1", "p", "Projects")
    server.add_mailbox("A1", "p2", "Old", parent_id="p")
    email = server.add_email("A1", RAW_1, mailboxes=["p2"])
    profile = make_profile(destination)
    await backup(profile)
    server.destroy_email("A1", email.id)
    drop_mailbox(server, "p2")
    drop_mailbox(server, "p")
    await backup(profile)
    await backup(profile)

    removed = json.loads((destination / "^a1/mail/mailboxes-removed.json").read_text())
    assert [(r["id"], r["name"]) for r in removed] == [("p", "Projects"), ("p2", "Old")]
    out = tmp_path / "out"
    export_mail(destination, out, ExportFormat.mbox, include_deleted=True)
    assert (out / "Projects/Old.mbox").read_bytes().count(b"From bob") == 1
    export_mail(destination, tmp_path / "live", ExportFormat.mbox)
    assert not (tmp_path / "live/Projects").exists()

    server.add_mailbox("A1", "p", "Projects")
    await backup(profile)
    removed = json.loads((destination / "^a1/mail/mailboxes-removed.json").read_text())
    assert [r["id"] for r in removed] == ["p2"]


async def test_removed_mailboxes_are_forgotten_with_allow_delete(server, destination):
    server.add_mailbox("A1", "p", "Projects")
    await backup(make_profile(destination))
    drop_mailbox(server, "p")
    await backup(make_profile(destination))
    path = destination / "^a1/mail/mailboxes-removed.json"
    rows = json.loads(path.read_text())
    path.write_text(json.dumps([{**rows[0], "removedAt": "2020-01-01T00:00:00Z"}]))
    server.rename_mailbox("A1", "archive", "Archives")
    await backup(make_profile(destination, allow_delete=True))
    assert json.loads(path.read_text()) == []


async def test_removed_calendars_do_not_upset_verify(writable, destination):
    writable.add_calendar("A1", "cal1", "Work")
    event = writable.add_event("A1", "Standup")
    profile = make_profile(destination, types=["calendars"])
    await backup(profile)
    writable.destroy_event("A1", event)
    writable.calendars["A1"].clear()
    writable.accounts["A1"].record("Calendar", "destroyed", "cal1")
    await backup(profile)
    rows = json.loads((destination / "^a1/calendars/calendars-removed.json").read_text())
    assert [r["name"] for r in rows] == ["Work"]
    assert verify_backup(destination, deep=True).problems == []
