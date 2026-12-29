import json

import pytest

from jmapvault.state import StateDB, state_db_path
from jmapvault.store import encode_component
from jmapvault.syncers import mail as mail_syncer
from tests.mail_helpers import RAW_1, RAW_2, RAW_3, backup, make_profile, object_files

pytestmark = pytest.mark.anyio


def excluding(destination, *patterns, roles=(), **overrides):
    return make_profile(
        destination,
        mail={"exclude_mailboxes": list(patterns), "exclude_roles": list(roles)},
        **overrides,
    )


def index_ids(destination, account="A1"):
    text = (destination / encode_component(account) / "mail" / "index.jsonl").read_text()
    return [json.loads(line)["id"] for line in text.splitlines()]


def item(destination, email_id, account="A1"):
    with StateDB(state_db_path(destination)) as db:
        return db.get_item(account, "Email", email_id)


@pytest.fixture
def spam(server):
    server.add_mailbox("A1", "spam", "Spam", role="junk")
    server.add_mailbox("A1", "spam-old", "Old", parent_id="spam")
    return server


async def test_emails_only_in_excluded_mailboxes_are_not_downloaded(spam, destination):
    spam.add_email("A1", RAW_1, mailboxes=["inbox"])
    spam.add_email("A1", RAW_2, mailboxes=["spam-old"])
    spam.add_email("A1", RAW_3, mailboxes=["archive", "spam"])

    report = await backup(excluding(destination, "Spam"))

    assert report.exit_code == 0, report.errors
    stats = report.stats["A1/mail"]
    assert (stats.new, stats.excluded, stats.errors) == (2, 1, 0)
    assert "b2" not in spam.downloads
    assert index_ids(destination) == ["e1", "e3"]
    assert item(destination, "e2") is None


async def test_roles_exclude_too(spam, destination):
    spam.add_email("A1", RAW_1, mailboxes=["spam-old"])

    report = await backup(excluding(destination, roles=["junk"]))

    assert report.stats["A1/mail"].excluded == 1
    assert object_files(destination) == []


async def test_an_email_moved_out_of_an_excluded_mailbox_is_downloaded(spam, destination):
    spam.add_email("A1", RAW_1, mailboxes=["spam"])
    profile = excluding(destination, "Spam")
    await backup(profile)
    spam.add_email("A1", RAW_2, mailboxes=["spam"])

    second = await backup(profile)

    assert second.stats["A1/mail"].excluded == 1
    spam.move_email("A1", "e1", ["inbox"])

    third = await backup(profile)

    assert third.stats["A1/mail"].new == 1
    assert index_ids(destination) == ["e1"]


async def test_without_allow_delete_stored_emails_stay_when_excluded_later(spam, destination):
    spam.add_email("A1", RAW_1, mailboxes=["inbox"])
    await backup(make_profile(destination))
    spam.move_email("A1", "e1", ["spam"])

    report = await backup(excluding(destination, "Spam"))

    assert report.stats["A1/mail"].excluded == 0
    assert item(destination, "e1").deleted_at is None
    assert item(destination, "e1").meta["mailboxIds"] == {"spam": True}
    assert index_ids(destination) == ["e1"]


async def test_with_allow_delete_excluded_emails_are_removed_after_the_grace_period(
    spam, destination
):
    spam.add_email("A1", RAW_1, mailboxes=["archive"])
    spam.add_email("A1", RAW_2, mailboxes=["inbox"])
    await backup(make_profile(destination))

    plan = await backup(
        excluding(destination, "Archive", allow_delete=True, delete_grace_days=30), dry_run=True
    )
    assert "1 to remove (excluded mailboxes)" in plan.plan[0]

    report = await backup(excluding(destination, "Archive", allow_delete=True))

    assert report.stats["A1/mail"].excluded == 1
    assert item(destination, "e1").deleted_at is not None
    assert len(object_files(destination)) == 2
    assert index_ids(destination) == ["e2"]

    await backup(excluding(destination, "Archive", allow_delete=True, delete_grace_days=0))

    assert item(destination, "e1") is None
    assert [path.read_bytes() for path in object_files(destination)] == [RAW_2]


async def test_an_email_moved_into_an_excluded_mailbox_is_removed_with_allow_delete(
    spam, destination
):
    spam.add_email("A1", RAW_1, mailboxes=["inbox"])
    profile = excluding(destination, "Spam", allow_delete=True, delete_grace_days=0)
    await backup(profile)
    spam.move_email("A1", "e1", ["spam-old"])

    report = await backup(profile)

    assert report.stats["A1/mail"].excluded == 1
    assert item(destination, "e1") is None
    assert object_files(destination) == []


async def test_removing_an_exclusion_lists_everything_and_fetches_what_was_skipped(
    spam, destination
):
    spam.add_email("A1", RAW_1, mailboxes=["spam"])
    spam.add_email("A1", RAW_2, mailboxes=["inbox"])
    await backup(excluding(destination, "Spam"))
    spam.api_calls.clear()

    report = await backup(make_profile(destination))

    assert "Email/query" in spam.methods_called()
    assert report.stats["A1/mail"].new == 1
    assert index_ids(destination) == ["e1", "e2"]
    spam.api_calls.clear()

    await backup(make_profile(destination))

    assert "Email/query" not in spam.methods_called()
    assert "Mailbox/get" not in spam.methods_called()


async def test_renaming_an_excluded_mailbox_so_it_no_longer_matches_fetches_its_emails(
    spam, destination
):
    spam.add_email("A1", RAW_1, mailboxes=["spam-old"])
    profile = excluding(destination, "Spam")
    await backup(profile)
    spam.rename_mailbox("A1", "spam", "Junk")

    report = await backup(profile)

    assert report.stats["A1/mail"].new == 1
    assert index_ids(destination) == ["e1"]


async def test_a_dry_run_reports_excluded_mailboxes_and_writes_nothing(spam, destination):
    spam.add_email("A1", RAW_1, mailboxes=["spam"])

    report = await backup(excluding(destination, "Spam"), dry_run=True)

    assert report.plan == [
        "A1 mail: 0 new, 0 deleted, 1 skipped (excluded mailboxes), 2 mailboxes excluded"
    ]
    assert not destination.exists()


async def test_the_exclusion_bookkeeping_is_not_listed_as_a_sync_state(spam, destination):
    await backup(excluding(destination, "Spam"))

    with StateDB(state_db_path(destination)) as db:
        assert {row.data_type for row in db.list_sync_states()} == {"Email", "Mailbox"}
        assert json.loads(db.get_sync_state("A1", "_mail_exclusions") or "null") == [
            "spam",
            "spam-old",
        ]


async def test_the_download_pager_filters_when_planning_could_not(spam, destination, monkeypatch):
    async def no_screening(*args, **kwargs):
        return None

    monkeypatch.setattr(mail_syncer, "screen_missing", no_screening)
    spam.add_email("A1", RAW_1, mailboxes=["spam"])
    spam.add_email("A1", RAW_2, mailboxes=["inbox"])

    report = await backup(excluding(destination, "Spam"))

    assert (report.stats["A1/mail"].new, report.stats["A1/mail"].excluded) == (1, 1)
    assert spam.downloads == ["b2"]


async def test_an_excluded_mailbox_deleted_on_the_server_does_not_list_everything(
    spam, destination
):
    spam.add_email("A1", RAW_1)
    profile = excluding(destination, "Spam")
    await backup(profile)
    account = spam.accounts["A1"]
    account.mailboxes = [m for m in account.mailboxes if not m["id"].startswith("spam")]
    account.record("Mailbox", "destroyed", "spam-old")
    account.record("Mailbox", "destroyed", "spam")
    spam.api_calls.clear()

    report = await backup(profile)

    assert report.exit_code == 0, report.errors
    assert "Email/query" not in spam.methods_called()


@pytest.mark.parametrize("dry_run", [True, False])
async def test_rules_that_match_nothing_are_warned_about(spam, destination, caplog, dry_run):
    profile = excluding(destination, "Spam", "Nope", roles=["trash"])

    report = await backup(profile, dry_run=dry_run)

    assert report.exit_code == 0
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert [record.getMessage() for record in warnings] == [
        "exclusion pattern 'Nope' matches none of the mailboxes",
        "exclusion role trash matches none of the mailboxes",
    ]
    assert {(record.account, record.data_type) for record in warnings} == {("A1", "mail")}


async def test_an_unmatched_rule_is_warned_about_on_every_run(spam, destination, caplog):
    profile = excluding(destination, "Nope")
    await backup(profile)
    caplog.clear()

    await backup(profile)

    assert "'Nope' matches none" in caplog.text
