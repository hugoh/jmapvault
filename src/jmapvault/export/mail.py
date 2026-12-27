import hashlib
import os
import re
import tempfile
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from jmapvault.export.common import (
    ExportFormat,
    ExportProblem,
    ExportResult,
    choose_account,
    escape_name,
    parse_timestamp,
    prepare_output,
    read_items,
    safe_path,
    unique_name,
)
from jmapvault.export.containers import Container, ContainerTree
from jmapvault.state import Item
from jmapvault.store import TEMP_SUFFIX, ZSTD_SUFFIX, require_readable, require_zstandard
from jmapvault.syncers.mail import EMAIL_STATE

INBOX_ROLE = "inbox"
FLAG_LETTERS = {"$draft": "D", "$flagged": "F", "$answered": "R", "$seen": "S"}
FALLBACK_SENDER = "MAILER-DAEMON"
MAILDIR_SUBDIRECTORIES = ("cur", "new", "tmp")
UNIQUE_PART = "jmapvault"
_FROM_LINE = re.compile(rb"^(>*From )", re.MULTILINE)
_SENDER_FORBIDDEN = re.compile(r"[\s\x00-\x1f\x7f]")


@dataclass
class _Message:
    item: Item
    received: datetime

    @property
    def sha256(self) -> str:
        return self.item.sha256 or ""

    @property
    def flags(self) -> str:
        keywords = self.item.meta.get("keywords") or {}
        return "".join(
            sorted(letter for keyword, letter in FLAG_LETTERS.items() if keywords.get(keyword))
        )

    @property
    def sender(self) -> str:
        senders = self.item.meta.get("from") or []
        address = (
            _SENDER_FORBIDDEN.sub("", str((senders[0] or {}).get("email") or "")) if senders else ""
        )
        return address or FALLBACK_SENDER


def export_mail(
    destination: Path,
    output: Path,
    fmt: ExportFormat,
    *,
    account: str | None = None,
    mailboxes: Iterable[str] = (),
    include_deleted: bool = False,
    force: bool = False,
) -> ExportResult:
    items = read_items(destination)
    account_id = choose_account(items, EMAIL_STATE, account)
    emails = [
        item
        for item in items
        if item.account_id == account_id
        and item.data_type == EMAIL_STATE
        and (include_deleted or item.deleted_at is None)
    ]
    referenced = {mailbox_id for item in emails for mailbox_id in _mailbox_ids(item)}
    tree = ContainerTree(destination, account_id, "mail", "mailboxes", referenced)
    selectors = list(mailboxes)
    chosen = tree.select(selectors) if selectors else tree.containers
    require_readable(item.path for item in emails)
    prepare_output(output, destination, force=force)
    by_mailbox: dict[str, list[_Message]] = defaultdict(list)
    for item in emails:
        message = _Message(item, parse_timestamp(item.meta.get("receivedAt"), item.first_seen))
        for mailbox_id in _mailbox_ids(item):
            by_mailbox[mailbox_id].append(message)

    exporter = _Exporter(destination, output, fmt, tree)
    for container in chosen:
        exporter.export_mailbox(
            container, sorted(by_mailbox[container.id], key=lambda m: (m.received, m.item.item_id))
        )
    return exporter.result


def _mailbox_ids(item: Item) -> list[str]:
    return sorted(key for key, member in (item.meta.get("mailboxIds") or {}).items() if member)


class _Exporter:
    def __init__(
        self, destination: Path, output: Path, fmt: ExportFormat, tree: ContainerTree
    ) -> None:
        self.destination = destination
        self.output = output
        self.fmt = fmt
        self.tree = tree
        self.result = ExportResult()
        self._used_names: set[str] = set()
        self._exported: set[str] = set()
        self._failed: dict[str, ExportProblem] = {}
        self._first_copies: dict[str, tuple[Path, int]] = {}
        self._used_files: set[tuple[Path, str]] = set()

    def export_mailbox(self, container: Container, messages: list[_Message]) -> None:
        self.result.containers += 1
        if self.fmt is ExportFormat.maildir:
            self._export_maildir(container, messages)
        else:
            self._export_mbox(container, messages)
        self.result.problems = list(self._failed.values())

    def _export_maildir(self, container: Container, messages: list[_Message]) -> None:
        folder = self._maildir_folder(container)
        for sub in MAILDIR_SUBDIRECTORIES:
            (folder / sub).mkdir(parents=True, exist_ok=True)
        if folder != self.output:
            (folder / "maildirfolder").touch()
        for message in messages:
            self._place_in_maildir(folder, message)

    def _maildir_folder(self, container: Container) -> Path:
        if container.role == INBOX_ROLE:
            return self.output
        components = ".".join(
            escape_name(n, escape_dots=True) for n in self.tree.path(container.id)
        )
        return self.output / unique_name(f".{components}", self._used_names, container.id)

    def _place_in_maildir(self, folder: Path, message: _Message) -> None:
        item_id = message.item.item_id
        if item_id in self._failed:
            return
        target = folder / "cur" / self._maildir_name(folder, message)
        staging = folder / "tmp" / _staging_name()
        first = self._first_copies.get(item_id)
        try:
            if first is not None and self._try_link(first[0], staging):
                size = first[1]
            else:
                data = self._read_message(message)
                _write_synced(staging, data, message.received)
                size = len(data)
            os.replace(staging, target)
        except Exception as error:
            staging.unlink(missing_ok=True)
            self._fail(item_id, error)
            return
        self._first_copies.setdefault(item_id, (target, size))
        self._count(item_id, size)

    def _maildir_name(self, folder: Path, message: _Message) -> str:
        epoch = int(message.received.timestamp())
        base = f"{epoch}.{message.sha256[:16]}"
        candidate, attempt = base, 1
        while (folder, candidate) in self._used_files:
            attempt += 1
            candidate = f"{base}_{attempt}"
        self._used_files.add((folder, candidate))
        return f"{candidate}.{UNIQUE_PART}:2,{message.flags}"

    @staticmethod
    def _try_link(source: Path, staging: Path) -> bool:
        try:
            os.link(source, staging)
        except OSError:
            return False
        return True

    def _export_mbox(self, container: Container, messages: list[_Message]) -> None:
        components = [escape_name(name) for name in self.tree.path(container.id)]
        relative = unique_name("/".join(components), self._used_names, container.id)
        path = self.output / f"{relative}.mbox"
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}.", suffix=TEMP_SUFFIX
        )
        try:
            with os.fdopen(handle, "wb") as out:
                for message in messages:
                    self._append_to_mbox(out, message)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp_name, path)
        except BaseException:
            Path(temp_name).unlink(missing_ok=True)
            raise

    def _append_to_mbox(self, out, message: _Message) -> None:
        item_id = message.item.item_id
        if item_id in self._failed:
            return
        try:
            body = _mboxrd_body(self._read_message(message))
        except Exception as error:
            self._fail(item_id, error)
            return
        stamp = time.asctime(message.received.utctimetuple())
        out.write(f"From {message.sender} {stamp}\n".encode() + body + b"\n")
        self._count(item_id, len(body))

    def _read_message(self, message: _Message) -> bytes:
        path = safe_path(self.destination, message.item.path)
        raw = path.read_bytes()
        if path.name.endswith(ZSTD_SUFFIX):
            raw = require_zstandard().ZstdDecompressor().stream_reader(raw).read()
        actual = hashlib.sha256(raw).hexdigest()
        if message.item.sha256 and actual != message.item.sha256:
            raise ValueError(f"content hash is {actual}, expected {message.item.sha256}")
        return raw

    def _fail(self, item_id: str, error: Exception) -> None:
        self._failed[item_id] = ExportProblem(item_id, f"{type(error).__name__}: {error}")
        self.result.problems = list(self._failed.values())

    def _count(self, item_id: str, size: int) -> None:
        self.result.copies += 1
        self.result.bytes += size
        if item_id not in self._exported:
            self._exported.add(item_id)
            self.result.items += 1


def _staging_name() -> str:
    return f"{os.getpid()}.{time.monotonic_ns()}.{os.urandom(4).hex()}"


def _write_synced(path: Path, data: bytes, received: datetime) -> None:
    with path.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    stamp = received.timestamp()
    os.utime(path, (stamp, stamp))


def _mboxrd_body(raw: bytes) -> bytes:
    body = _FROM_LINE.sub(rb">\1", raw.replace(b"\r\n", b"\n"))
    return body if body.endswith(b"\n") else body + b"\n"
