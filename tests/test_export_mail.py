import mailbox
import os

import pytest

from jmapvault.export import ExportError, ExportFormat, export_mail
from jmapvault.store import CompressionUnavailableError
from tests.export_helpers import (
    CHILD,
    INBOX,
    PARENT,
    RECEIVED_EPOCH,
    FakeBackup,
)

RAW = b"From: bob@example.com\r\nSubject: one\r\n\r\nhello\r\nFrom here on\r\n>From quoted\r\n"
RAW_2 = b"From: eve@example.com\r\nSubject: two\r\n\r\nsecond\r\n"


@pytest.fixture
def backup(destination):
    fake = FakeBackup(destination)
    fake.mailboxes([INBOX, PARENT, CHILD])
    yield fake
    fake.close()


@pytest.fixture
def output(tmp_path):
    return tmp_path / "out"


def messages_in(path) -> list[bytes]:
    return [
        (path / sub / name).read_bytes()
        for sub in ("cur", "new")
        if (path / sub).is_dir()
        for name in sorted(os.listdir(path / sub))
    ]


def test_maildir_uses_maildir_plus_plus_folders(backup, destination, output):
    digest = backup.email("e1", RAW, mailboxes=["m-inbox"])
    backup.email("e2", RAW_2, mailboxes=["m-child"])

    result = export_mail(destination, output, ExportFormat.maildir)

    assert result.exit_code == 0
    assert (result.containers, result.items) == (3, 2)
    expected = f"{RECEIVED_EPOCH}.{digest[:16]}.jmapvault:2,"
    assert sorted(os.listdir(output / "cur")) == [expected]
    for folder in ("tmp", "new"):
        assert (output / folder).is_dir()
    child = output / ".Parent.Child"
    assert (child / "maildirfolder").is_file()
    assert messages_in(child) == [RAW_2]
    assert sorted(mailbox.Maildir(output).list_folders()) == ["Parent", "Parent.Child"]
    assert messages_in(output) == [RAW]


def test_maildir_flags_come_from_keywords_in_alphabetical_order(backup, destination, output):
    backup.email(
        "e1",
        RAW,
        mailboxes=["m-inbox"],
        keywords=["$seen", "$flagged", "$draft", "$answered", "custom"],
    )

    export_mail(destination, output, ExportFormat.maildir)

    (name,) = os.listdir(output / "cur")
    assert name.endswith(".jmapvault:2,DFRS")


def test_maildir_without_keywords_has_empty_flags(backup, destination, output):
    backup.email("e1", RAW, mailboxes=["m-inbox"])

    export_mail(destination, output, ExportFormat.maildir)

    (name,) = os.listdir(output / "cur")
    assert name.endswith(".jmapvault:2,")


def test_maildir_escapes_dots_and_slashes_in_names(destination, output):
    fake = FakeBackup(destination)
    fake.mailboxes(
        [
            {"id": "m1", "name": "a.b/c", "parentId": None, "role": None},
            {"id": "m2", "name": "..", "parentId": None, "role": None},
        ]
    )
    fake.email("e1", RAW, mailboxes=["m1", "m2"])
    fake.close()

    export_mail(destination, output, ExportFormat.maildir)

    assert sorted(p.name for p in output.iterdir() if p.name.startswith(".")) == [
        ".%2E%2E",
        ".a%2Eb%2Fc",
    ]


def test_message_in_several_mailboxes_is_linked_and_dated(backup, destination, output):
    backup.email("e1", RAW, mailboxes=["m-inbox", "m-child"])

    result = export_mail(destination, output, ExportFormat.maildir)

    assert (result.items, result.copies) == (1, 2)
    (first,) = (output / "cur").iterdir()
    (second,) = (output / ".Parent.Child" / "cur").iterdir()
    assert first.stat().st_ino == second.stat().st_ino
    assert int(first.stat().st_mtime) == RECEIVED_EPOCH
    assert second.read_bytes() == RAW


def test_maildir_decompresses_zstd_blobs(backup, destination, output):
    pytest.importorskip("zstandard")
    backup.email("e1", RAW, mailboxes=["m-inbox"], compress=True)

    result = export_mail(destination, output, ExportFormat.maildir)

    assert result.exit_code == 0
    assert messages_in(output) == [RAW]


def test_two_emails_with_the_same_content_and_date_do_not_collide(backup, destination, output):
    backup.email("e1", RAW, mailboxes=["m-inbox"])
    backup.email("e2", RAW, mailboxes=["m-inbox"])

    result = export_mail(destination, output, ExportFormat.maildir)

    assert result.items == 2
    assert len(os.listdir(output / "cur")) == 2


def test_mbox_writes_one_mboxrd_file_per_mailbox(backup, destination, output):
    backup.email("e1", RAW, mailboxes=["m-inbox", "m-child"])
    backup.email("e2", RAW_2, mailboxes=["m-inbox"], sender=None, received="2026-01-02T03:04:05Z")

    result = export_mail(destination, output, ExportFormat.mbox)

    assert result.exit_code == 0
    assert (result.containers, result.items, result.copies) == (3, 2, 3)
    assert sorted(str(p.relative_to(output)) for p in output.rglob("*.mbox")) == [
        "Inbox.mbox",
        "Parent.mbox",
        "Parent/Child.mbox",
    ]
    text = (output / "Inbox.mbox").read_bytes()
    assert b"From bob@example.com Sat Dec  5 10:00:00 2026\n" in text
    assert b"From MAILER-DAEMON Fri Jan  2 03:04:05 2026\n" in text
    assert b"\r" not in text
    assert b"\n>From here on\n" in text
    assert b"\n>>From quoted\n" in text
    assert text.endswith(b"quoted\n\n")
    parsed = list(mailbox.mbox(output / "Inbox.mbox"))
    assert sorted(m["Subject"] for m in parsed) == ["one", "two"]
    assert len(mailbox.mbox(output / "Parent" / "Child.mbox")) == 1
    assert len(mailbox.mbox(output / "Parent.mbox")) == 0


def test_tombstoned_emails_are_skipped_unless_asked(backup, destination, output, tmp_path):
    backup.email("e1", RAW, mailboxes=["m-inbox"])
    backup.email("e2", RAW_2, mailboxes=["m-inbox"], deleted=True)

    live = export_mail(destination, output, ExportFormat.maildir)
    everything = export_mail(
        destination, tmp_path / "all", ExportFormat.maildir, include_deleted=True
    )

    assert live.items == 1
    assert everything.items == 2


def test_mailbox_filter_matches_name_path_or_id(backup, destination, tmp_path):
    backup.email("e1", RAW, mailboxes=["m-inbox"])
    backup.email("e2", RAW_2, mailboxes=["m-child"])

    by_name = export_mail(destination, tmp_path / "a", ExportFormat.mbox, mailboxes=["Child"])
    by_path = export_mail(
        destination, tmp_path / "b", ExportFormat.mbox, mailboxes=["Parent/Child"]
    )
    by_id = export_mail(destination, tmp_path / "c", ExportFormat.mbox, mailboxes=["m-inbox"])

    assert (by_name.containers, by_name.items) == (1, 1)
    assert (by_path.containers, by_path.items) == (1, 1)
    assert (by_id.containers, by_id.items) == (1, 1)
    assert [p.name for p in (tmp_path / "c").rglob("*.mbox")] == ["Inbox.mbox"]


def test_unknown_mailbox_is_fatal(backup, destination, output):
    with pytest.raises(ExportError, match="nosuch"):
        export_mail(destination, output, ExportFormat.mbox, mailboxes=["nosuch"])


def test_missing_and_corrupt_blobs_are_listed_and_the_rest_exported(backup, destination, output):
    backup.email("e1", RAW, mailboxes=["m-inbox"])
    backup.email("e2", RAW_2, mailboxes=["m-inbox"])
    missing = backup.db.get_item("A1", "Email", "e1")
    corrupt = backup.db.get_item("A1", "Email", "e2")
    (destination / missing.path).unlink()
    (destination / corrupt.path).write_bytes(b"tampered")
    backup.email("e3", b"Subject: ok\r\n\r\nfine\r\n", mailboxes=["m-inbox"])

    result = export_mail(destination, output, ExportFormat.maildir)

    assert result.exit_code == 1
    assert result.items == 1
    assert sorted(problem.item_id for problem in result.problems) == ["e1", "e2"]


def test_non_empty_output_is_refused_unless_forced(backup, destination, output):
    backup.email("e1", RAW, mailboxes=["m-inbox"])
    output.mkdir()
    (output / "keep.txt").write_text("x")

    with pytest.raises(ExportError, match="not empty"):
        export_mail(destination, output, ExportFormat.maildir)
    result = export_mail(destination, output, ExportFormat.maildir, force=True)

    assert result.items == 1
    assert (output / "keep.txt").exists()


def test_forced_export_over_a_previous_export_replaces_files(backup, destination, output):
    backup.email("e1", RAW, mailboxes=["m-inbox", "m-child"])
    export_mail(destination, output, ExportFormat.maildir)

    result = export_mail(destination, output, ExportFormat.maildir, force=True)

    assert result.exit_code == 0
    assert len(os.listdir(output / "cur")) == 1


def test_output_inside_the_backup_is_refused(backup, destination):
    with pytest.raises(ExportError, match="inside the backup"):
        export_mail(destination, destination / "out", ExportFormat.maildir)


def test_several_accounts_need_an_explicit_choice(backup, destination, output):
    backup.mailboxes([INBOX], account="A2")
    backup.email("e1", RAW, mailboxes=["m-inbox"])
    backup.email("e9", RAW_2, mailboxes=["m-inbox"], account="A2")

    with pytest.raises(ExportError, match="--account"):
        export_mail(destination, output, ExportFormat.maildir)
    result = export_mail(destination, output, ExportFormat.maildir, account="A2")

    assert result.items == 1
    assert messages_in(output) == [RAW_2]


def test_unknown_account_is_fatal(backup, destination, output):
    backup.email("e1", RAW, mailboxes=["m-inbox"])

    with pytest.raises(ExportError, match="nosuch"):
        export_mail(destination, output, ExportFormat.maildir, account="nosuch")


def test_export_needs_a_state_db(tmp_path, output):
    with pytest.raises(ExportError, match=r"state\.db"):
        export_mail(tmp_path / "empty", output, ExportFormat.maildir)


def test_compressed_mail_without_zstandard_is_refused(backup, destination, output, monkeypatch):
    backup.email("e1", RAW, mailboxes=["m-inbox"], compress=True)
    monkeypatch.setattr("jmapvault.store._zstandard", lambda: None)

    with pytest.raises(CompressionUnavailableError):
        export_mail(destination, output, ExportFormat.maildir)

    assert not output.exists()
