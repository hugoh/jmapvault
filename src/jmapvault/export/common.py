import hashlib
import re
from compression import zstd
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from jmapvault.errors import JmapvaultError
from jmapvault.exit_codes import ExitCode
from jmapvault.state import Item, StateDB, state_db_path
from jmapvault.store import ZSTD_SUFFIX

_ESCAPED = re.compile(r"[\x00-\x1f\x7f/%]")
_ESCAPED_WITH_DOTS = re.compile(r"[\x00-\x1f\x7f/%.]")
_FALLBACK_NAME = "_"


class ExportError(JmapvaultError):
    pass


class ExportFormat(StrEnum):
    maildir = "maildir"
    mbox = "mbox"


@dataclass(frozen=True)
class ExportProblem:
    item_id: str
    message: str


@dataclass
class ExportResult:
    containers: int = 0
    items: int = 0
    copies: int = 0
    bytes: int = 0
    problems: list[ExportProblem] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return ExitCode.PARTIAL if self.problems else ExitCode.OK


def read_items(destination: Path) -> list[Item]:
    db_path = state_db_path(destination)
    if not db_path.exists():
        raise ExportError(f"no state.db at {db_path}; no backup to read")
    with StateDB(db_path, read_only=True) as db:
        return db.all_items()


def mailbox_ids(item: Item) -> list[str]:
    return sorted(key for key, member in (item.meta.get("mailboxIds") or {}).items() if member)


def choose_account(items: list[Item], data_type: str, requested: str | None) -> str | None:
    known = sorted({item.account_id for item in items})
    if requested is not None:
        if requested not in known:
            raise ExportError(f"account {requested!r} not in the backup; known: {', '.join(known)}")
        return requested
    holding = sorted({item.account_id for item in items if item.data_type == data_type})
    if len(holding) > 1:
        raise ExportError(f"several accounts have data ({', '.join(holding)}); pass --account")
    return holding[0] if holding else None


def prepare_output(output: Path, destination: Path, *, force: bool) -> None:
    resolved = output.resolve()
    backup = destination.resolve()
    if resolved == backup or backup in resolved.parents:
        raise ExportError(f"output {output} is inside the backup directory")
    if resolved.exists():
        if not resolved.is_dir():
            raise ExportError(f"output {output} is not a directory")
        if not force and any(resolved.iterdir()):
            raise ExportError(f"output {output} is not empty; use --force to export into it")
    resolved.mkdir(parents=True, exist_ok=True)


def escape_name(name: str, *, escape_dots: bool = False) -> str:
    pattern = _ESCAPED_WITH_DOTS if escape_dots else _ESCAPED
    escaped = pattern.sub(lambda match: f"%{ord(match.group()):02X}", name)
    if not escape_dots and escaped.startswith("."):
        escaped = "%2E" + escaped[1:]
    return escaped or _FALLBACK_NAME


def unique_name(name: str, used: set[str], disambiguator: str) -> str:
    candidate = name
    if candidate.casefold() in used:
        candidate = f"{name}~{disambiguator}"
    used.add(candidate.casefold())
    return candidate


def parse_timestamp(*candidates: Any) -> datetime:
    for candidate in candidates:
        try:
            moment = datetime.fromisoformat(str(candidate))
        except ValueError:
            continue
        return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return datetime.fromtimestamp(0, UTC)


def safe_path(destination: Path, relpath: str) -> Path:
    path = Path(relpath)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"unsafe path {relpath!r}")
    return destination / path


def read_message(destination: Path, item: Item) -> bytes:
    """An email's raw content, decompressed and checked against its recorded hash."""
    path = safe_path(destination, item.path)
    raw = path.read_bytes()
    if path.name.endswith(ZSTD_SUFFIX):
        raw = zstd.decompress(raw)
    check_hash(raw, item.sha256)
    return raw


def check_hash(data: bytes, expected: str | None) -> None:
    actual = hashlib.sha256(data).hexdigest()
    if expected and actual != expected:
        raise ValueError(f"content hash is {actual}, expected {expected}")
