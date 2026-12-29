import hashlib
from compression import zstd
from pathlib import Path

import httpx

from jmapvault.config import ProfileConfig
from jmapvault.engine import run_backup
from jmapvault.progress import QuietReporter
from jmapvault.session import connect
from jmapvault.store import Store, encode_component
from tests.fake_jmap import BASE

RAW_1 = b"From: bob@example.com\r\nSubject: one\r\n\r\nfirst\r\n"
RAW_2 = b"From: bob@example.com\r\nSubject: two\r\n\r\nsecond\r\n"
RAW_3 = b"From: bob@example.com\r\nSubject: three\r\n\r\nthird\r\n"


class RecordingReporter:
    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.messages: list[str] = []
        self.total_bytes: dict[str, int | None] = {}

    def start(self, data_type: str, total: int | None, total_bytes: int | None = None) -> None:
        self.events.append(("start", data_type, total))
        self.total_bytes[data_type] = total_bytes

    def advance(self, data_type: str, n: int = 1, bytes: int = 0) -> None:
        self.events.append(("advance", data_type, n, bytes))

    def finish(self, data_type: str) -> None:
        self.events.append(("finish", data_type))

    def log(self, message: str) -> None:
        self.messages.append(message)


def make_profile(destination: Path, **overrides) -> ProfileConfig:
    values = {
        "user": "alice@example.com",
        "server": BASE,
        "destination": str(destination),
        "types": ["mail"],
        **overrides,
    }
    return ProfileConfig.model_validate(values)


async def backup(
    profile: ProfileConfig,
    *,
    only=None,
    dry_run=False,
    reporter=None,
    repair=False,
    deadline=None,
):
    client = await connect(profile, httpx.BasicAuth("alice@example.com", "pw"))
    async with client:
        return await run_backup(
            profile,
            client,
            only=only,
            dry_run=dry_run,
            reporter=reporter or QuietReporter(),
            repair=repair,
            deadline=deadline,
        )


def snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def object_files(destination: Path, account: str = "A1") -> list[Path]:
    return sorted((destination / encode_component(account) / "mail" / "objects").rglob("*.eml*"))


def put_bytes(
    store: Store, account: str, data: bytes, *, compress: bool = False
) -> tuple[str, str]:
    digest = hashlib.sha256(data).hexdigest()
    payload = zstd.compress(data) if compress else data
    temp = store.temp_dir(account, "mail") / ".put.tmp"
    temp.write_bytes(payload)
    return digest, store.put_blob_file(account, temp, digest, compressed=compress)
