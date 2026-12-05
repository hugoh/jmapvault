import tomllib
from datetime import UTC, datetime
from pathlib import Path

import tomli_w

from jmapvault.errors import ConfigError
from jmapvault.store import atomic_write_bytes

FORMAT_VERSION = 1
META_DIR = ".jmapvault"
META_FILE = "meta.toml"


def meta_path(destination: Path) -> Path:
    return destination / META_DIR / META_FILE


def ensure_meta(destination: Path, *, server: str | None, user: str) -> None:
    path = meta_path(destination)
    if path.exists():
        _check_identity(path, server=server, user=user)
        return
    meta: dict[str, object] = {"user": user, "format_version": FORMAT_VERSION}
    if server:
        meta["server"] = server
    meta["created_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    atomic_write_bytes(path, tomli_w.dumps(meta).encode())


def _check_identity(path: Path, *, server: str | None, user: str) -> None:
    try:
        recorded = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"cannot read {path}: {error}") from error
    recorded_server = recorded.get("server")
    server_differs = bool(server and recorded_server and server != recorded_server)
    if server_differs or recorded.get("user") != user:
        raise ConfigError(
            f"{path.parent.parent} belongs to a different server/user "
            f"({recorded_server or 'discovered'}, {recorded.get('user')}); "
            "choose another destination"
        )
