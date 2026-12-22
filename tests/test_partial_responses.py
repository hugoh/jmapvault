"""Responses that are malformed or incomplete cost only the objects concerned."""

import pytest

from jmapvault.state import StateDB, state_db_path
from tests.mail_helpers import RAW_1, RAW_2, backup, make_profile

pytestmark = pytest.mark.anyio

ILL_FORMED = "cut \ud83d"


def stored_ids(destination, object_type):
    with StateDB(state_db_path(destination)) as db:
        return db.live_item_ids("A1", object_type), set(db.pending_ids("A1", object_type))


async def test_one_malformed_email_does_not_block_its_batch(server, destination):
    bad = server.add_email("A1", RAW_1, subject=ILL_FORMED)
    good = {server.add_email("A1", RAW_2 + str(n).encode()).id for n in range(20)}

    report = await backup(make_profile(destination))

    assert report.exit_code == 1
    assert [error.item_id for error in report.errors] == [bad.id]
    assert stored_ids(destination, "Email") == (good, {bad.id})


async def test_new_mail_is_stored_beside_a_pending_malformed_email(server, destination):
    bad = server.add_email("A1", RAW_1, subject=ILL_FORMED)
    await backup(make_profile(destination))
    new = server.add_email("A1", RAW_2)

    await backup(make_profile(destination))
    assert stored_ids(destination, "Email") == ({new.id}, {bad.id})

    server.email("A1", bad.id).subject = "fixed"
    report = await backup(make_profile(destination))
    assert report.exit_code == 0
    assert stored_ids(destination, "Email") == ({new.id, bad.id}, set())


async def test_one_malformed_contact_does_not_block_its_batch(pim, destination):
    pim.add_address_book("A1", "ab1", "Personal")
    bad = pim.add_contact("A1", ILL_FORMED)
    good = {pim.add_contact("A1", f"Person {n}") for n in range(5)}

    report = await backup(make_profile(destination, types=["contacts"]))

    assert report.exit_code == 1
    assert stored_ids(destination, "ContactCard") == (good, {bad})


async def test_ids_the_server_ignores_are_kept_pending(server, destination, monkeypatch):
    kept = server.add_email("A1", RAW_1)
    ignored = server.add_email("A1", RAW_2)
    complete = server._email_get

    def incomplete(account, arguments):
        result = complete(account, arguments)
        result["list"] = [wire for wire in result["list"] if wire["id"] != ignored.id]
        return result

    monkeypatch.setattr(server, "_email_get", incomplete)
    report = await backup(make_profile(destination))

    assert report.exit_code == 1
    assert "neither in list nor in notFound" in report.errors[0].message
    assert stored_ids(destination, "Email") == ({kept.id}, {ignored.id})

    monkeypatch.setattr(server, "_email_get", complete)
    assert (await backup(make_profile(destination))).exit_code == 0
    assert stored_ids(destination, "Email") == ({kept.id, ignored.id}, set())
