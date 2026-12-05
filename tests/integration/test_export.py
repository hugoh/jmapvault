"""Offline Maildir and mbox exports of one backed-up, seeded account."""

import mailbox
from pathlib import Path

import pytest

from jmapvault.exit_codes import ExitCode
from tests.integration.conftest import Account
from tests.integration.test_backup_cycle import MAIL_COUNT, read_index

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def backup_first(cli, destination: Path):
    if not (destination / ".jmapvault" / "state.db").exists():
        assert cli("backup", "--progress", "none").exit_code == ExitCode.OK


def walk_maildir(root: Path) -> int:
    total = len(mailbox.Maildir(root, factory=None))
    for name in mailbox.Maildir(root, factory=None).list_folders():
        total += len(mailbox.Maildir(root, factory=None).get_folder(name))
    return total


def test_export_maildir_matches_the_live_emails(cli, account: Account, destination: Path, workdir):
    output = workdir / "maildir"

    result = cli("export", "mail", "--format", "maildir", "--output", str(output))

    assert result.exit_code == ExitCode.OK, result.output
    index = read_index(destination, account.user.account_id)
    assert len(index) == MAIL_COUNT
    assert f"Exported {MAIL_COUNT} messages" in result.stdout
    folders = mailbox.Maildir(output, factory=None).list_folders()
    assert "Projects" in folders
    expected_copies = sum(len(row["mailboxIds"]) for row in index.values())
    assert walk_maildir(output) == expected_copies


def test_export_mbox_matches_the_live_emails(cli, account: Account, destination: Path, workdir):
    output = workdir / "mbox"

    result = cli("export", "mail", "--format", "mbox", "--output", str(output))

    assert result.exit_code == ExitCode.OK, result.output
    index = read_index(destination, account.user.account_id)
    parsed = [m for path in output.rglob("*.mbox") for m in mailbox.mbox(path)]
    assert len(parsed) == sum(len(row["mailboxIds"]) for row in index.values())
    subjects = {m["Subject"] for m in parsed}
    assert {row["subject"] for row in index.values()} == subjects


def test_export_contacts_and_calendars(cli, workdir: Path):
    contacts = cli("export", "contacts", "--output", str(workdir / "contacts"))
    calendars = cli("export", "calendars", "--output", str(workdir / "calendars"))

    assert contacts.exit_code == ExitCode.OK, contacts.output
    assert calendars.exit_code == ExitCode.OK, calendars.output
    assert (workdir / "contacts" / "contacts.vcf").read_text().count("BEGIN:VCARD") == 3
    assert list((workdir / "calendars").glob("*.ics"))
