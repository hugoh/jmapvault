import pytest

from jmapvault.verify import verify_backup
from tests.mail_helpers import RAW_1, RAW_2, backup, make_profile, object_files

pytestmark = pytest.mark.anyio


async def test_repair_fetches_missing_mail_again(server, destination):
    server.add_email("A1", RAW_1)
    server.add_email("A1", RAW_2)
    profile = make_profile(destination)
    await backup(profile)
    lost = object_files(destination)[0]
    content = lost.read_bytes()
    lost.unlink()
    server.downloads.clear()

    planned = await backup(profile, repair=True, dry_run=True)
    assert planned.stats["A1/mail"].new == 1
    assert not lost.exists()

    report = await backup(profile, repair=True)

    assert report.exit_code == 0
    assert lost.read_bytes() == content
    assert len(server.downloads) == 1
    assert verify_backup(destination, deep=True).problems == []


@pytest.mark.parametrize("suffix", [".json", ".vcf"])
async def test_repair_fetches_missing_contact_files_again(pim, destination, suffix):
    pim.add_address_book("A1", "ab1", "Personal")
    card_id = pim.add_contact("A1", "Ada")
    profile = make_profile(destination, types=["contacts"])
    await backup(profile)
    lost = destination / f"^a1/contacts/ab1/{card_id}{suffix}"
    lost.unlink()

    assert (await backup(profile, repair=True)).exit_code == 0

    assert lost.exists()


async def test_repair_tombstones_an_item_the_server_no_longer_has(server, destination):
    email = server.add_email("A1", RAW_1)
    await backup(make_profile(destination))
    object_files(destination)[0].unlink()
    server.accounts["A1"].emails.remove(email)  # gone without a /changes entry

    report = await backup(make_profile(destination), repair=True)

    assert (report.exit_code, report.stats["A1/mail"].deleted) == (0, 1)


async def test_repair_leaves_excluded_items_alone(server, destination):
    server.add_email("A1", RAW_1, mailboxes=["archive"])
    await backup(make_profile(destination))
    object_files(destination)[0].unlink()
    profile = make_profile(destination, mail={"exclude_mailboxes": ["Archive"]})
    server.downloads.clear()

    assert (await backup(profile, repair=True)).exit_code == 0

    assert server.downloads == []
