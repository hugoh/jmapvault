import hashlib
import json
import shutil
from compression import zstd
from pathlib import Path

import pytest

from jmapvault.lock import run_lock
from jmapvault.state import StateDB, state_db_path
from jmapvault.store import Store, atomic_write_jsonl
from jmapvault.verify import Problem, verify_backup
from tests.mail_helpers import put_bytes

ACCOUNT = "A1"


class Backup:
    def __init__(self, destination: Path) -> None:
        self.destination = destination
        self.store = Store(destination)
        self.db = StateDB(state_db_path(destination))

    def write(self, relpath: str, data: bytes) -> None:
        target = self.destination / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def add_mail(self, item_id: str, data: bytes, *, compress: bool = False, **meta) -> str:
        digest, relpath = put_bytes(self.store, ACCOUNT, data, compress=compress)
        self.db.upsert_item(ACCOUNT, "Email", item_id, path=relpath, sha256=digest, meta=meta)
        return relpath

    def add_contact(self, item_id: str, data: bytes, *, vcf: bool = False) -> list[str]:
        path = self.store.contact_path(ACCOUNT, "B1", item_id)
        files = [path]
        self.write(path, data)
        if vcf:
            vcf_path = self.store.contact_path(ACCOUNT, "B1", item_id, suffix=".vcf")
            self.write(vcf_path, b"BEGIN:VCARD")
            files.append(vcf_path)
        self.db.upsert_item(
            ACCOUNT,
            "ContactCard",
            item_id,
            path=path,
            sha256=hashlib.sha256(data).hexdigest(),
            meta={"files": files},
        )
        return files

    def add_sieve(self, script_id: str, data: bytes) -> str:
        path = self.store.sieve_path(ACCOUNT, script_id)
        self.write(path, data)
        self.db.upsert_item(
            ACCOUNT,
            "SieveScript",
            script_id,
            path=path,
            sha256=hashlib.sha256(data).hexdigest(),
            meta={},
        )
        return path

    def write_mail_index(self) -> None:
        rows = [
            {"id": item.item_id, "sha256": item.sha256, "path": item.path, **item.meta}
            for item in self.db.live_items(ACCOUNT, "Email")
        ]
        atomic_write_jsonl(self.destination / self.store.mail_index_path(ACCOUNT), rows)

    def verify(self, *, deep: bool = False):
        self.db.close()
        return verify_backup(self.destination, deep=deep)


@pytest.fixture
def backup(tmp_path):
    return Backup(tmp_path / "dest")


def kinds(report, severity=None) -> list[str]:
    return sorted(p.kind for p in report.problems if severity in (None, p.severity))


def test_clean_backup_has_no_problems(backup):
    backup.add_mail("e1", b"hello", subject="x")
    backup.add_mail("e2", b"zipped", compress=True)
    backup.add_contact("c1", b"{}", vcf=True)
    backup.add_sieve("s1", b"keep;")
    backup.write_mail_index()
    backup.write(f"{ACCOUNT}/mail/mailboxes.json", b"[]")
    backup.write(f"{ACCOUNT}/contacts/addressbooks.json", b"[]")
    backup.write(f"{ACCOUNT}/sieve/scripts.json", b"[]")

    report = backup.verify(deep=True)

    assert report.problems == []
    assert report.exit_code == 0
    assert report.checked["A1/Email"] == 2
    assert report.checked["A1/ContactCard"] == 1
    assert report.checked["A1/SieveScript"] == 1
    assert report.integrity_ok


def test_missing_file_is_an_error(backup):
    relpath = backup.add_mail("e1", b"hello")
    backup.write_mail_index()
    (backup.destination / relpath).unlink()

    report = backup.verify()

    assert kinds(report) == ["missing"]
    assert report.problems[0].severity == "error"
    assert report.problems[0].item_id == "e1"
    assert report.exit_code == 1


def test_missing_secondary_file_is_reported(backup):
    files = backup.add_contact("c1", b"{}", vcf=True)
    (backup.destination / files[1]).unlink()

    report = backup.verify()

    assert [(p.kind, p.path) for p in report.problems] == [("missing", files[1])]


def test_lost_email_kept_after_deletion_is_an_error(backup):
    relpath = backup.add_mail("e1", b"kept")
    backup.db.tombstone_items(ACCOUNT, "Email", ["e1"])
    assert "missing-deleted" not in kinds(verify_backup(backup.destination, deep=True))

    (backup.destination / relpath).unlink()

    report = verify_backup(backup.destination, deep=False)
    assert kinds(report, "error") == ["missing-deleted"]
    assert report.exit_code == 1


def test_emptied_trash_is_only_a_warning(backup):
    files = backup.add_contact("c1", b"{}", vcf=True)
    backup.db.tombstone_items(ACCOUNT, "ContactCard", ["c1"])
    for relpath in files:
        backup.store.move_to_trash(relpath)
    assert verify_backup(backup.destination, deep=True).problems == []

    shutil.rmtree(backup.destination / "^a1/.trash")

    report = verify_backup(backup.destination, deep=True)
    assert kinds(report, "warning") == ["missing-deleted", "missing-deleted"]
    assert report.exit_code == 0


def test_deep_detects_corruption_in_the_trash(backup):
    path = backup.add_contact("c1", b"{}")[0]
    backup.db.tombstone_items(ACCOUNT, "ContactCard", ["c1"])
    trashed = backup.store.move_to_trash(path)
    (backup.destination / trashed).write_bytes(b"damaged")

    report = verify_backup(backup.destination, deep=True)

    assert [(p.kind, p.path) for p in report.problems] == [("corrupt", trashed)]


def test_shallow_verify_ignores_corruption(backup):
    relpath = backup.add_mail("e1", b"hello")
    backup.write_mail_index()
    backup.write(relpath, b"tampered")

    assert backup.verify(deep=False).problems == []


@pytest.mark.parametrize("compress", [False, True])
def test_deep_detects_corrupt_mail(backup, compress):
    relpath = backup.add_mail("e1", b"hello", compress=compress)
    backup.write_mail_index()
    tampered = b"tampered"
    backup.write(relpath, zstd.compress(tampered) if compress else tampered)

    report = backup.verify(deep=True)

    assert kinds(report) == ["corrupt"]
    assert report.exit_code == 1


def test_deep_reports_undecodable_zstd_as_corrupt(backup):
    relpath = backup.add_mail("e1", b"hello", compress=True)
    backup.write_mail_index()
    backup.write(relpath, b"not zstd at all")

    assert kinds(backup.verify(deep=True)) == ["corrupt"]


def test_deep_reports_truncated_zstd_as_corrupt(backup):
    relpath = backup.add_mail("e1", b"hello", compress=True)
    backup.write_mail_index()
    stored = backup.destination / relpath
    stored.write_bytes(stored.read_bytes()[:-1])

    assert kinds(backup.verify(deep=True)) == ["corrupt"]


def test_deep_reads_messages_compressed_by_earlier_versions(backup):
    """Written by the ``zstandard`` package: a stream, so without the content size."""
    relpath = backup.add_mail("e1", b"Subject: old\r\n\r\nbody\r\n", compress=True)
    backup.write_mail_index()
    backup.write(
        relpath,
        bytes.fromhex("28b52ffd0058b100005375626a6563743a206f6c640d0a0d0a626f64790d0a"),
    )

    assert backup.verify(deep=True).problems == []


def test_deep_detects_corrupt_contact_and_sieve(backup):
    contact_files = backup.add_contact("c1", b"{}")
    sieve_path = backup.add_sieve("s1", b"keep;")
    backup.write(contact_files[0], b"{ }")
    backup.write(sieve_path, b"discard;")

    report = backup.verify(deep=True)

    assert sorted(p.path for p in report.problems) == sorted([contact_files[0], sieve_path])
    assert kinds(report) == ["corrupt", "corrupt"]


def test_orphan_files_are_warnings(backup):
    backup.add_mail("e1", b"hello")
    backup.write_mail_index()
    backup.write(f"{ACCOUNT}/mail/objects/ab/cd/{'a' * 64}.eml", b"stray")
    backup.write(f"{ACCOUNT}/contacts/B1/ghost.json", b"{}")
    backup.write(f"{ACCOUNT}/sieve/ghost.sieve", b"")
    backup.write(f"{ACCOUNT}/calendars/C1/ghost.ics", b"")

    report = backup.verify()

    assert kinds(report) == ["orphan"] * 4
    assert {p.severity for p in report.problems} == {"warning"}
    assert report.exit_code == 0


def test_tombstoned_item_files_are_not_orphans(backup):
    relpath = backup.add_mail("e1", b"hello")
    backup.write_mail_index()
    backup.db.tombstone_items(ACCOUNT, "Email", ["e1"])
    backup.write_mail_index()
    assert (backup.destination / relpath).exists()

    assert backup.verify().problems == []


def test_trash_meta_and_container_files_are_ignored(backup):
    backup.write(f"{ACCOUNT}/.trash/contacts/B1/old.json", b"{}")
    backup.write(f"{ACCOUNT}/settings/vacation.json", b"{}")
    backup.write(f"{ACCOUNT}/calendars/calendars.json", b"[]")
    backup.write(f"{ACCOUNT}/mail/mailboxes.json", b"[]")
    backup.write(f"{ACCOUNT}/mail/mailboxes-removed.json", b"[]")
    backup.write(f"{ACCOUNT}/mail/index.jsonl", b"")
    backup.write(".jmapvault/runs/x.json", b"{}")
    backup.write(".jmapvault/meta.toml", b"")

    assert backup.verify().problems == []


@pytest.mark.parametrize("name", ["contacts/B1/.c1.json.abc123.tmp", "mail/.dl-abc123.tmp"])
def test_stale_temp_files_are_warnings(backup, name):
    backup.add_contact("c1", b"{}")
    stale = f"{ACCOUNT}/{name}"
    backup.write(stale, b"partial")

    report = backup.verify()

    assert [(p.kind, p.path, p.severity) for p in report.problems] == [
        ("stale-temp", stale, "warning")
    ]


def test_mail_index_missing_is_a_warning(backup):
    backup.add_mail("e1", b"hello")

    report = backup.verify()

    assert [(p.kind, p.severity) for p in report.problems] == [("index-stale", "warning")]
    assert report.exit_code == 0


def test_mail_index_with_extra_or_missing_rows_is_stale(backup):
    backup.add_mail("e1", b"one")
    backup.write_mail_index()
    backup.add_mail("e2", b"two")
    assert kinds(backup.verify()) == ["index-stale"]


def test_mail_index_listing_tombstoned_item_is_stale(backup):
    backup.add_mail("e1", b"one")
    backup.add_mail("e2", b"two")
    backup.write_mail_index()
    backup.db.tombstone_items(ACCOUNT, "Email", ["e2"])

    assert kinds(backup.verify()) == ["index-stale"]


def test_mail_index_with_wrong_sha_is_stale(backup):
    backup.add_mail("e1", b"one")
    (backup.destination / backup.store.mail_index_path(ACCOUNT)).parent.mkdir(
        parents=True, exist_ok=True
    )
    atomic_write_jsonl(
        backup.destination / backup.store.mail_index_path(ACCOUNT),
        [{"id": "e1", "sha256": "0" * 64}],
    )

    assert kinds(backup.verify()) == ["index-stale"]


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85", "\x0b", "\x1c", "\r"])
def test_mail_index_with_a_line_separator_in_a_subject_is_fine(backup, separator):
    relpath = backup.add_mail("e1", b"one")
    digest = Path(relpath).stem
    index = backup.destination / backup.store.mail_index_path(ACCOUNT)
    atomic_write_jsonl(index, [{"id": "e1", "sha256": digest, "subject": f"a{separator}b"}])

    assert verify_backup(backup.destination, deep=False).problems == []


def test_unparsable_mail_index_is_stale(backup):
    backup.add_mail("e1", b"one")
    backup.write(backup.store.mail_index_path(ACCOUNT), b"{not json\n")

    assert kinds(backup.verify()) == ["index-stale"]


def test_account_without_live_mail_needs_no_index(backup):
    backup.add_contact("c1", b"{}")

    assert backup.verify().problems == []


def test_corrupt_database_is_an_integrity_error(backup):
    backup.add_mail("e1", b"x" * 100)
    backup.db.close()
    path = state_db_path(backup.destination)
    data = bytearray(path.read_bytes())
    for offset in range(4096, len(data)):
        data[offset] = 0xFF
    path.write_bytes(bytes(data))

    report = verify_backup(backup.destination, deep=False)

    assert not report.integrity_ok
    assert report.exit_code == 1


def test_held_lock_adds_a_warning_but_still_checks(backup):
    relpath = backup.add_mail("e1", b"hello")
    backup.write_mail_index()
    (backup.destination / relpath).unlink()
    backup.db.close()

    with run_lock(backup.destination):
        report = verify_backup(backup.destination, deep=False)

    assert report.lock_held
    assert kinds(report) == ["missing"]


def test_lock_not_held_by_default(backup):
    assert not backup.verify().lock_held


def test_verify_leaves_destination_unchanged(backup):
    backup.add_mail("e1", b"hello")
    backup.write_mail_index()
    backup.db.close()

    def snapshot():
        return {p: p.stat().st_mtime_ns for p in backup.destination.rglob("*") if p.is_file()}

    before = snapshot()
    verify_backup(backup.destination, deep=True)

    assert snapshot() == before


def test_report_json_round_trips(backup):
    backup.add_mail("e1", b"hello")

    payload = json.loads(backup.verify().model_dump_json())

    assert payload["exit_code"] == 0
    assert payload["problems"][0]["kind"] == "index-stale"
    assert Problem(**payload["problems"][0]).severity == "warning"


def test_ids_differing_only_in_case_verify_clean_and_orphans_report_decoded_account(backup):
    backup.add_contact("Abc", b"{}")
    backup.add_contact("aBc", b"{}")
    backup.write_mail_index()
    assert backup.verify().problems == []

    backup.write(backup.store.sieve_path(ACCOUNT, "Ghost"), b"")
    report = backup.verify()

    assert kinds(report) == ["orphan"]
    assert report.problems[0].account_id == ACCOUNT
