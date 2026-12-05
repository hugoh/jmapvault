import mailbox

import pytest
from typer.testing import CliRunner

from jmapvault.cli import app
from jmapvault.exit_codes import ExitCode
from tests.export_helpers import INBOX, FakeBackup

runner = CliRunner()
RAW = b"From: bob@example.com\r\nSubject: one\r\n\r\nhello\r\n"


def invoke(config_path, *args):
    return runner.invoke(app, ["--config", str(config_path), *args])


@pytest.fixture
def destination(tmp_path):
    return tmp_path / "backup"


@pytest.fixture
def config_path(tmp_path, destination):
    path = tmp_path / "cfg" / "config.toml"
    result = invoke(
        path,
        "init",
        "--server",
        "https://mail.example.com",
        "--user",
        "alice@example.com",
        "--destination",
        str(destination),
    )
    assert result.exit_code == 0, result.output
    return path


@pytest.fixture
def backup(config_path, destination):
    fake = FakeBackup(destination)
    fake.mailboxes([INBOX])
    fake.email("e1", RAW, mailboxes=["m-inbox"])
    fake.close()


def test_export_mail_mbox_prints_a_summary(config_path, backup, tmp_path):
    out = tmp_path / "out"

    result = invoke(config_path, "export", "mail", "--format", "mbox", "--output", str(out))

    assert result.exit_code == ExitCode.OK, result.output
    assert "1 message" in result.stdout
    assert "1 mailbox" in result.stdout
    assert len(mailbox.mbox(out / "Inbox.mbox")) == 1


def test_export_mail_maildir_with_mailbox_filter(config_path, backup, tmp_path):
    out = tmp_path / "out"

    result = invoke(
        config_path,
        "export",
        "mail",
        "--format",
        "maildir",
        "--output",
        str(out),
        "--mailbox",
        "Inbox",
    )

    assert result.exit_code == ExitCode.OK, result.output
    assert len(mailbox.Maildir(out)) == 1


def test_export_mail_lists_missing_blobs_with_exit_1(config_path, backup, destination, tmp_path):
    for blob in destination.rglob("*.eml"):
        blob.unlink()

    result = invoke(
        config_path, "export", "mail", "--format", "mbox", "--output", str(tmp_path / "out")
    )

    assert result.exit_code == ExitCode.PARTIAL, result.output
    assert "e1" in result.stdout


def test_export_mail_refuses_a_non_empty_output_with_exit_2(config_path, backup, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "x").write_text("x")

    result = invoke(config_path, "export", "mail", "--format", "mbox", "--output", str(out))

    assert result.exit_code == ExitCode.FATAL
    assert "not empty" in result.stderr
    forced = invoke(
        config_path, "export", "mail", "--format", "mbox", "--output", str(out), "--force"
    )
    assert forced.exit_code == ExitCode.OK


def test_export_without_a_backup_is_fatal(config_path, tmp_path):
    result = invoke(
        config_path, "export", "mail", "--format", "mbox", "--output", str(tmp_path / "out")
    )

    assert result.exit_code == ExitCode.FATAL
    assert "state.db" in result.stderr


def test_export_contacts_and_calendars_run_offline(config_path, backup, tmp_path):
    contacts = invoke(config_path, "export", "contacts", "--output", str(tmp_path / "c"))
    calendars = invoke(config_path, "export", "calendars", "--output", str(tmp_path / "k"))

    assert contacts.exit_code == ExitCode.OK, contacts.output
    assert calendars.exit_code == ExitCode.OK, calendars.output
    assert (tmp_path / "c" / "contacts.vcf").exists()
