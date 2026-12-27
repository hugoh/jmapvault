"""Restores that must not lose, misplace or misreport anything."""

import httpx
import pytest

from jmapvault.meta import meta_path
from jmapvault.restore import Conflict, RestoreError
from jmapvault.state import StateDB, state_db_path
from tests.fake_jmap import BASE
from tests.test_restore import cards, fill_contacts, mail_by_subject, message, restore, source

__all__ = ["source"]

pytestmark = pytest.mark.anyio

REPLACE = Conflict.replace
DUPLICATE = Conflict.duplicate


def forget_blobs(destination):
    """As in a backup made before blobs were saved."""
    with StateDB(state_db_path(destination)) as db:
        for item in db.live_items("A1", "ContactCard"):
            meta = {k: v for k, v in item.meta.items() if k != "blobs"}
            db.upsert_item(
                "A1", "ContactCard", item.item_id, path=item.path, sha256=item.sha256, meta=meta
            )


def deleted_at(destination, item_id, day):
    """Backups made within a second of each other record the same time."""
    with StateDB(state_db_path(destination)) as db:
        db._connection.execute(
            "UPDATE items SET deleted_at = ? WHERE item_id = ?",
            (f"2026-01-{day:02}T00:00:00+00:00", item_id),
        )
        db._connection.commit()


async def test_replace_keeps_the_photos_the_backup_does_not_have(source, writable, destination):
    await fill_contacts(source)
    await restore(destination, "contacts")
    forget_blobs(destination)
    ada = cards(writable)["Ada"]
    ada["nicknames"] = {"n": {"name": "A"}}
    ada["media"]["later"] = {"kind": "logo", "blobId": writable.add_blob(b"logo")}
    media = dict(ada["media"])
    result = await restore(destination, "contacts", conflict=REPLACE)
    assert (result.replaced, len(result.problems)) == (1, 1)
    assert "nicknames" not in cards(writable)["Ada"]
    assert cards(writable)["Ada"]["media"] == media


@pytest.mark.parametrize("damage", ["delete", "corrupt"])
async def test_an_unreadable_photo_does_not_cost_the_contact(source, writable, destination, damage):
    await fill_contacts(source)
    (blob,) = destination.rglob("*.blob")
    blob.unlink() if damage == "delete" else blob.write_bytes(b"junk")
    result = await restore(destination, "contacts")
    assert (result.created, len(result.problems), result.exit_code) == (3, 1, 1)
    assert "1 photo" in result.problems[0].message


async def test_only_the_latest_deleted_script_of_a_name_is_restored(source, writable, destination):
    server = source.server
    for script_id, content in (("z1", b"old;"), ("a2", b"new;")):
        server.add_sieve_script("A1", script_id, "filters", content)
        await source.backup("sieve")
        server.remove_sieve_script("A1", script_id)
        await source.backup("sieve")
    deleted_at(destination, "z1", 1)
    deleted_at(destination, "a2", 2)
    # The target gave the old script's id to another one.
    writable.add_sieve_script("A1", "z1", "unrelated", b"keep;")

    def contents():
        scripts = writable.sieve_scripts["A1"].values()
        return {s["name"]: writable.sieve_blobs[s["blobId"]] for s in scripts}

    result = await restore(destination, "sieve", deleted=True, conflict=REPLACE)
    assert (result.created, result.replaced, result.problems) == (1, 0, [])
    assert contents() == {"unrelated": b"keep;", "filters": b"new;"}
    result = await restore(destination, "sieve", deleted=True, conflict=REPLACE)
    assert (result.created, result.replaced) == (0, 1)
    assert contents()["filters"] == b"new;"


def forget_server(destination):
    path = meta_path(destination)
    lines = path.read_text().splitlines(keepends=True)
    path.write_text("".join(line for line in lines if not line.startswith("server")))


async def test_a_shared_account_never_falls_back_to_the_personal_one(source, writable, destination):
    source.server.add_email("A2", message("shared"))
    await source.backup("mail", accounts=["A2"])
    forget_server(destination)
    with pytest.raises(RestoreError, match="--to-account"):
        await restore(destination, "mail")
    assert (await restore(destination, "mail", to_account="A2")).target_account == "A2"
    assert writable.accounts["A1"].emails == []


async def test_a_backup_made_by_discovery_restores_to_its_primary_account(
    source, writable, destination
):
    source.server.add_email("A1", message("one"))
    await source.backup("mail")
    forget_server(destination)
    assert (await restore(destination, "mail")).target_account == "A1"


async def test_another_server_still_gets_the_primary_account(source, writable, destination):
    source.server.add_email("A2", message("one"))
    await source.backup("mail", accounts=["A2"])
    path = meta_path(destination)
    path.write_text(path.read_text().replace(BASE, "https://old.example.org"))
    assert (await restore(destination, "mail")).target_account == "A1"


@pytest.mark.parametrize("latest", ["one", "two"])
async def test_the_latest_deleted_version_of_an_event_is_restored(
    source, writable, destination, latest
):
    server = source.server
    server.add_calendar("A1", "cal1", "Mine")
    events = {}
    for title in ("one", "two"):
        events[title] = server.add_event("A1", title, uid="same")
        await source.backup("calendars")
        server.destroy_event("A1", events[title])
        await source.backup("calendars")
    deleted_at(destination, events[latest], 2)
    deleted_at(destination, events["one" if latest == "two" else "two"], 1)
    for conflict in (Conflict.skip, REPLACE):
        result = await restore(destination, "calendars", deleted=True, conflict=conflict)
        assert result.problems == []
        assert [e["title"] for e in writable.events["A1"].values()] == [latest]


async def test_a_removed_calendar_does_not_take_the_place_of_a_live_one(
    source, writable, destination
):
    server = source.server
    server.add_calendar("A1", "a", "Work")
    gone = server.add_event("A1", "Gone", calendars=["a"])
    await source.backup("calendars")
    server.destroy_event("A1", gone)
    server.calendars["A1"].clear()
    server.accounts["A1"].record("Calendar", "destroyed", "a")
    server.add_calendar("A1", "b", "Work")
    server.add_event("A1", "Live", calendars=["b"])
    await source.backup("calendars")
    writable.add_calendar("A1", "w", "Work")

    for deleted in (False, True):
        result = await restore(destination, "calendars", deleted=deleted)
        assert (result.created, result.containers_created) == (1, [])
    assert [e["calendarIds"] for e in writable.events["A1"].values()] == [{"w": True}] * 2


@pytest.mark.parametrize("options", [{"into": "Recovered"}, {"conflict": DUPLICATE}])
async def test_a_refused_second_copy_is_a_problem(source, writable, destination, options):
    source.server.add_email("A1", message("one"))
    await source.backup("mail")
    writable.set_refusals["Email/import"] = {"type": "alreadyExists", "existingId": "e9"}
    result = await restore(destination, "mail", **options)
    assert (result.created, result.skipped, result.exit_code) == (0, 0, 1)
    assert "second copy" in result.problems[0].message
    assert (await restore(destination, "mail")).skipped == 1


def flaky_downloads(monkeypatch, server, failures, status):
    answer = server._download_response
    left = [failures]

    def respond(request: httpx.Request, **groups: str) -> httpx.Response:
        if left[0]:
            left[0] -= 1
            return httpx.Response(status, headers={"Retry-After": "0"})
        return answer(request, **groups)

    monkeypatch.setattr(server, "_download_response", respond)
    import respx

    respx.mock.routes.clear()
    server.install()


@pytest.mark.parametrize(
    ("failures", "status", "expected"), [(1, 503, (0, 1, 0)), (9, 403, (0, 0, 1))]
)
async def test_a_message_that_cannot_be_compared_is_not_imported_again(
    source, writable, destination, monkeypatch, failures, status, expected
):
    raw = message("scan", message_id=False)
    source.server.add_email("A1", raw)
    await source.backup("mail")
    writable.add_email("A1", raw)
    flaky_downloads(monkeypatch, writable, failures, status)
    result = await restore(destination, "mail")
    assert (result.created, result.skipped, len(result.problems)) == expected
    assert len(writable.accounts["A1"].emails) == 1


async def test_a_tombstone_does_not_move_a_live_message(source, writable, destination):
    email = source.server.add_email("A1", message("moved"), mailboxes=["inbox"])
    await source.backup("mail")
    source.server.destroy_email("A1", email.id)
    await source.backup("mail")
    writable.add_email("A1", message("moved"), mailboxes=["archive"], keywords=["$seen"])
    result = await restore(destination, "mail", deleted=True, conflict=REPLACE)
    assert (result.created, result.replaced, result.skipped) == (0, 0, 1)
    assert mail_by_subject(writable)["moved"][:2] == ({"Archive"}, {"$seen"})


async def test_duplicating_twice_makes_one_copy(source, writable, destination):
    await fill_contacts(source)
    assert (await restore(destination, "contacts", conflict=DUPLICATE)).created == 3
    again = await restore(destination, "contacts", conflict=DUPLICATE)
    assert (again.created, again.skipped) == (0, 3)
    restored = cards(writable)
    assert restored["Team"]["members"] == {restored["Ada"]["uid"]: True}


async def test_replace_clears_what_was_added_to_an_identity(source, writable, destination):
    identity = {"id": "i1", "name": "Al", "email": "al@x", "bcc": None, "textSignature": ""}
    source.server.identities["A1"] = [identity]
    await source.backup("settings")
    added = {"bcc": [{"name": None, "email": "spy@x"}], "htmlSignature": "<b>x</b>"}
    writable.identities["A1"] = [{**identity, **added}]
    result = await restore(destination, "settings", conflict=REPLACE)
    assert (result.replaced, result.problems) == (1, [])
    now = writable.identities["A1"][0]
    assert (now["bcc"], now["htmlSignature"]) == (None, "")
    assert (await restore(destination, "settings", conflict=REPLACE)).skipped == 1


async def test_what_was_created_before_the_quota_ran_out_is_reported(
    source, writable, destination, monkeypatch
):
    for name in ("one", "two", "three"):
        source.server.add_email("A1", message(name))
    await source.backup("mail")
    results = writable._results

    def full_after_two(method, arguments, create, update=None, key="create"):
        def limited(name, wire):
            if len(writable.accounts["A1"].emails) >= 2:
                return {"type": "overQuota"}
            return create(name, wire)

        return results(method, arguments, limited, update, key)

    monkeypatch.setattr(writable, "_results", full_after_two)
    result = await restore(destination, "mail")
    assert (result.created, result.exit_code) == (2, 2)
    assert "overQuota" in (result.fatal or "")
    assert result.placements["Inbox"] == 2
