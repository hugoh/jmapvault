import fcntl
import hashlib
import json
import os
from collections import defaultdict
from collections.abc import Iterator
from compression import zstd
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, computed_field

from jmapvault.errors import JmapvaultError
from jmapvault.exit_codes import ExitCode
from jmapvault.lock import LOCK_FILE
from jmapvault.meta import META_DIR
from jmapvault.state import Item, StateDB, state_db_path
from jmapvault.store import (
    TEMP_SUFFIX,
    TRASH_DIR,
    ZSTD_SUFFIX,
    Store,
    decode_component,
)
from jmapvault.syncers.mail import EMAIL_STATE
from jmapvault.syncers.retire import item_files

INDEX_FILES = {
    "mail": {"mailboxes.json", "mailboxes-removed.json", "index.jsonl"},
    "contacts": {"addressbooks.json", "addressbooks-removed.json"},
    "calendars": {"calendars.json", "calendars-removed.json"},
    "sieve": {"scripts.json"},
}
DATA_AREAS = ("mail", "contacts", "calendars", "sieve")

Severity = Literal["error", "warning"]


class Problem(BaseModel):
    kind: str
    severity: Severity
    account_id: str
    data_type: str | None = None
    item_id: str | None = None
    path: str | None = None
    message: str


class VerifyReport(BaseModel):
    deep: bool
    integrity_errors: list[str] = Field(default_factory=list)
    lock_held: bool = False
    checked: dict[str, int] = Field(default_factory=dict)
    problems: list[Problem] = Field(default_factory=list)

    @property
    def integrity_ok(self) -> bool:
        return not self.integrity_errors

    @computed_field
    @property
    def exit_code(self) -> int:
        has_errors = not self.integrity_ok or any(p.severity == "error" for p in self.problems)
        return ExitCode.PARTIAL if has_errors else ExitCode.OK


def verify_backup(destination: Path, *, deep: bool) -> VerifyReport:
    db_path = state_db_path(destination)
    if not db_path.exists():
        raise JmapvaultError(f"no state.db at {db_path}; nothing to verify")
    report = VerifyReport(deep=deep, lock_held=_lock_is_held(destination))
    with StateDB(db_path, read_only=True) as db:
        report.integrity_errors = db.integrity_check()
        if not report.integrity_ok:
            return report
        items = db.all_items()
    _Verifier(destination, report, deep).run(items)
    return report


def _lock_is_held(destination: Path) -> bool:
    path = destination / META_DIR / LOCK_FILE
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _content_sha256(path: Path) -> str:
    opener = zstd.open if path.name.endswith(ZSTD_SUFFIX) else open
    with opener(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class _Verifier:
    def __init__(self, destination: Path, report: VerifyReport, deep: bool) -> None:
        self.destination = destination
        self.report = report
        self.deep = deep
        self.store = Store(destination)

    def run(self, items: list[Item]) -> None:
        live = [item for item in items if item.deleted_at is None]
        counts: dict[str, int] = defaultdict(int)
        for item in items:
            if item.deleted_at is None:
                counts[f"{item.account_id}/{item.data_type}"] += 1
                self._check_item(item)
            else:
                self._check_deleted_item(item)
        self.report.checked = dict(sorted(counts.items()))
        self._check_mail_indexes(live)
        self._check_orphans(items)

    def _add(self, kind: str, severity: Severity, account_id: str, message: str, **fields) -> None:
        self.report.problems.append(
            Problem(kind=kind, severity=severity, account_id=account_id, message=message, **fields)
        )

    def _check_item(self, item: Item) -> None:
        identity = {"data_type": item.data_type, "item_id": item.item_id}
        present = True
        for relpath in item_files(item):
            if not self.store.absolute(relpath).is_file():
                present = False
                self._add(
                    "missing",
                    "error",
                    item.account_id,
                    "file recorded in state.db does not exist",
                    path=relpath,
                    **identity,
                )
        if self.deep and present:
            for relpath, expected in _hashed_files(item).items():
                self._check_hash(item, relpath, expected, identity)

    def _check_deleted_item(self, item: Item) -> None:
        """An item deleted on the server is kept until purged, in place or in ``.trash/``.

        A lost email is an error. Other types are only a warning, since emptying
        ``.trash/`` by hand is a reasonable thing to do.
        """
        identity = {"data_type": item.data_type, "item_id": item.item_id}
        hashes = _hashed_files(item)
        for relpath in item_files(item):
            candidates = (relpath, self.store.trash_path(relpath))
            kept = next((p for p in candidates if self.store.absolute(p).is_file()), None)
            if kept is None:
                self._add(
                    "missing-deleted",
                    "error" if item.data_type == EMAIL_STATE else "warning",
                    item.account_id,
                    "file kept for an item deleted on the server does not exist",
                    path=relpath,
                    **identity,
                )
            elif self.deep and relpath in hashes:
                self._check_hash(item, kept, hashes[relpath], identity)

    def _check_hash(
        self, item: Item, relpath: str, expected: str, identity: dict[str, str]
    ) -> None:
        try:
            actual = _content_sha256(self.store.absolute(relpath))
        except Exception as error:
            actual, reason = None, f"unreadable: {error}"
        else:
            reason = f"sha256 is {actual}, expected {expected}"
        if actual != expected:
            self._add("corrupt", "error", item.account_id, reason, path=relpath, **identity)

    def _check_mail_indexes(self, live: list[Item]) -> None:
        by_account: dict[str, dict[str, str | None]] = defaultdict(dict)
        for item in live:
            if item.data_type == EMAIL_STATE:
                by_account[item.account_id][item.item_id] = item.sha256
        for account_id, expected in sorted(by_account.items()):
            relpath = self.store.mail_index_path(account_id)
            problem = self._index_problem(self.store.absolute(relpath), expected)
            if problem:
                self._add("index-stale", "warning", account_id, problem, path=relpath)

    @staticmethod
    def _index_problem(path: Path, expected: dict[str, str | None]) -> str | None:
        try:
            # Not str.splitlines(), which also splits on U+2028 or U+0085 inside a subject.
            with path.open(encoding="utf-8") as lines:
                rows = [json.loads(line) for line in lines if line.strip()]
            listed = {row["id"]: row.get("sha256") for row in rows}
        except FileNotFoundError:
            return "index.jsonl is missing"
        except OSError, ValueError, KeyError, TypeError:
            return "index.jsonl cannot be parsed"
        if listed != expected:
            extra = len(listed.keys() - expected.keys())
            absent = len(expected.keys() - listed.keys())
            return (
                f"index.jsonl is out of date ({absent} live emails missing, "
                f"{extra} unknown, {_differing(listed, expected)} with a different sha256)"
            )
        return None

    def _check_orphans(self, items: list[Item]) -> None:
        referenced = {relpath for item in items for relpath in item_files(item)}
        for account_dir in sorted(self._account_dirs()):
            for area in DATA_AREAS:
                for file in self._files(account_dir / area):
                    self._classify_file(_account_id(account_dir.name), file, referenced)

    def _account_dirs(self) -> Iterator[Path]:
        for entry in self.destination.iterdir():
            if entry.is_dir() and not entry.name.startswith("."):
                yield entry

    def _files(self, root: Path) -> Iterator[Path]:
        if not root.is_dir():
            return
        for current, dirs, names in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d != TRASH_DIR)
            for name in sorted(names):
                yield Path(current, name)

    def _classify_file(self, account_id: str, file: Path, referenced: set[str]) -> None:
        relpath = file.relative_to(self.destination).as_posix()
        if file.name.startswith(".") and file.name.endswith(TEMP_SUFFIX):
            self._add(
                "stale-temp",
                "warning",
                account_id,
                "leftover temp file from an interrupted write",
                path=relpath,
            )
            return
        area = relpath.split("/")[1]
        if file.parent.name == area and file.name in INDEX_FILES.get(area, set()):
            return
        if relpath not in referenced:
            self._add(
                "orphan",
                "warning",
                account_id,
                "file is not referenced by state.db",
                path=relpath,
            )


def _hashed_files(item: Item) -> dict[str, str]:
    """The item's files whose content hash is recorded: its own and its blobs."""
    hashes = {blob["path"]: blob["sha256"] for blob in (item.meta.get("blobs") or {}).values()}
    return {item.path: item.sha256, **hashes} if item.sha256 else hashes


def _account_id(directory_name: str) -> str:
    try:
        return decode_component(directory_name)
    except ValueError:
        return directory_name


def _differing(listed: dict[str, str | None], expected: dict[str, str | None]) -> int:
    return sum(1 for key in listed.keys() & expected.keys() if listed[key] != expected[key])
