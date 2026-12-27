import json
import os
import re
import tempfile
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO

from jmapvault.errors import JmapvaultError

TRASH_DIR = ".trash"
TEMP_SUFFIX = ".tmp"
ZSTD_SUFFIX = ".zst"
_SAFE_COMPONENT = re.compile(r"[A-Za-z0-9_-]+")
_SAFE_NAME = re.compile(r"[A-Za-z0-9_.-]+")


class CompressionUnavailableError(JmapvaultError):
    pass


def validate_component(value: str) -> str:
    if not _SAFE_COMPONENT.fullmatch(value):
        raise ValueError(f"unsafe path component {value!r}: expected [A-Za-z0-9_-]+")
    return value


def encode_component(value: str) -> str:
    """Case-insensitive-filesystem-safe path form: ``A`` becomes ``^a``."""
    validate_component(value)
    return "".join(f"^{c.lower()}" if c.isupper() else c for c in value)


def decode_component(value: str) -> str:
    out: list[str] = []
    chars = iter(value)
    for char in chars:
        if char != "^":
            if char.isupper():
                raise ValueError(f"malformed encoded component {value!r}")
            out.append(char)
            continue
        following = next(chars, "")
        if not following.isascii() or not following.isalpha() or not following.islower():
            raise ValueError(f"malformed encoded component {value!r}")
        out.append(following.upper())
    return "".join(out)


def _validate_name(value: str) -> str:
    if value in {".", ".."} or not _SAFE_NAME.fullmatch(value):
        raise ValueError(f"unsafe file name {value!r}")
    return value


def _zstandard() -> Any:
    try:
        import zstandard
    except ImportError:
        return None
    return zstandard


def require_zstandard() -> Any:
    zstandard = _zstandard()
    if zstandard is None:
        raise CompressionUnavailableError(
            "zstd-compressed messages need the 'zstandard' package, which is missing; "
            "install jmapvault[zstd]"
        )
    return zstandard


def require_readable(paths: Iterable[str]) -> None:
    """Fail early when stored files are compressed and cannot be read here, so that
    a missing package is never mistaken for a corrupt file."""
    if any(path.endswith(ZSTD_SUFFIX) for path in paths):
        require_zstandard()


def _fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _atomic_file(path: Path, *, mode: int | None = None) -> Generator[BinaryIO]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=TEMP_SUFFIX)
    try:
        with os.fdopen(fd, "wb") as handle:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise
    _fsync_directory(path.parent)


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    with _atomic_file(path, mode=mode) as handle:
        handle.write(data)


def ensure_private_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()


def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_bytes(path, json_bytes(value))


def write_bytes_if_changed(path: Path, data: bytes) -> bool:
    """Atomically write ``data`` unless the file already holds exactly that."""
    try:
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    atomic_write_bytes(path, data)
    return True


def atomic_write_jsonl(path: Path, rows: Iterable[Any]) -> None:
    with _atomic_file(path) as handle:
        for row in rows:
            handle.write((json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n").encode())


def remove_stale_temp_files(destination: Path) -> None:
    """Delete temp files an interrupted run left behind; the run lock must be held.

    They sit next to their final file: downloads and account-level files two levels
    down, contacts and events three. Mail objects never get a temp file of their own.
    """
    for pattern in (f"*/*/.*{TEMP_SUFFIX}", f"*/*/*/.*{TEMP_SUFFIX}"):
        for stale in destination.glob(pattern):
            stale.unlink(missing_ok=True)


class Store:
    """Filesystem layout under a backup destination; all returned paths are relative to it."""

    def __init__(self, destination: Path) -> None:
        self.destination = destination

    def absolute(self, relpath: str) -> Path:
        return self.destination / relpath

    def mail_object_path(self, account_id: str, sha256: str, *, compressed: bool) -> str:
        account = encode_component(account_id)
        digest = validate_component(sha256)
        suffix = f".eml{ZSTD_SUFFIX}" if compressed else ".eml"
        return f"{account}/mail/objects/{digest[:2]}/{digest[2:4]}/{digest}{suffix}"

    def container_index_path(self, account_id: str, area: str, name: str) -> str:
        return f"{encode_component(account_id)}/{_validate_name(area)}/{_validate_name(name)}.json"

    def mail_index_path(self, account_id: str) -> str:
        return f"{encode_component(account_id)}/mail/index.jsonl"

    def contact_path(
        self, account_id: str, address_book_id: str, contact_id: str, *, suffix: str = ".json"
    ) -> str:
        return self._object_path(account_id, "contacts", address_book_id, contact_id, suffix)

    def event_path(
        self, account_id: str, calendar_id: str, event_id: str, *, suffix: str = ".json"
    ) -> str:
        return self._object_path(account_id, "calendars", calendar_id, event_id, suffix)

    def sieve_path(self, account_id: str, script_id: str) -> str:
        return f"{encode_component(account_id)}/sieve/{encode_component(script_id)}.sieve"

    def settings_path(self, account_id: str, name: str) -> str:
        return f"{encode_component(account_id)}/settings/{encode_component(name)}.json"

    def _object_path(
        self, account_id: str, area: str, container_id: str, object_id: str, suffix: str
    ) -> str:
        return (
            f"{encode_component(account_id)}/{area}/{encode_component(container_id)}/"
            f"{encode_component(object_id)}{_validate_name(suffix)}"
        )

    def temp_dir(self, account_id: str, area: str) -> Path:
        """Directory for in-flight downloads, on the same filesystem as the final files."""
        directory = self.absolute(f"{encode_component(account_id)}/{_validate_name(area)}")
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def put_blob_file(
        self,
        account_id: str,
        temp_path: Path,
        sha256: str,
        *,
        compressed: bool,
        durable: bool = True,
    ) -> str:
        """Move a fully written temp file to its content-addressed name.

        With ``durable=False`` the caller must call ``sync_files`` on the result before
        recording it anywhere. A file already at the same path is replaced, since one
        left by a crash before its fsync may be damaged; when only the other
        compression variant exists, it is kept and the temp file is discarded.
        """
        relpath = self.mail_object_path(account_id, sha256, compressed=compressed)
        other = self.mail_object_path(account_id, sha256, compressed=not compressed)
        if not self.absolute(relpath).exists() and self.absolute(other).exists():
            temp_path.unlink(missing_ok=True)
            return other
        self._install(temp_path, self.absolute(relpath), durable=durable)
        return relpath

    def sync_files(self, relpaths: Iterable[str]) -> None:
        """fsync each file once, then each containing directory once."""
        targets = [self.absolute(relpath) for relpath in dict.fromkeys(relpaths)]
        for target in targets:
            fd = os.open(target, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        for directory in dict.fromkeys(target.parent for target in targets):
            _fsync_directory(directory)

    def replace_file(self, temp_path: Path, relpath: str) -> None:
        self._checked_parts(relpath)
        self._install(temp_path, self.absolute(relpath))

    @staticmethod
    def _install(temp_path: Path, target: Path, *, durable: bool = True) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(temp_path, target)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
        if durable:
            _fsync_directory(target.parent)

    @staticmethod
    def _checked_parts(relpath: str) -> tuple[str, ...]:
        parts = Path(relpath).parts
        if Path(relpath).is_absolute() or ".." in parts or len(parts) < 2:
            raise ValueError(f"unsafe relative path {relpath!r}")
        return parts

    def delete_file(self, relpath: str) -> None:
        self._checked_parts(relpath)
        target = self.absolute(relpath)
        target.unlink(missing_ok=True)
        if target.parent.exists():
            _fsync_directory(target.parent)

    def trash_path(self, relpath: str) -> str:
        account, *rest = self._checked_parts(relpath)
        return "/".join([account, TRASH_DIR, *rest])

    def move_to_trash(self, relpath: str) -> str | None:
        trashed = self.trash_path(relpath)
        source = self.absolute(relpath)
        if not source.exists():
            return None
        target = self.absolute(trashed)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, target)
        _fsync_directory(target.parent)
        _fsync_directory(source.parent)
        return trashed
