import json
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from jmapvault.state import StateDB, state_db_path
from jmapvault.store import Store, atomic_write_json
from tests.mail_helpers import put_bytes

ACCOUNT = "A1"
RECEIVED = "2026-12-05T10:00:00Z"
RECEIVED_EPOCH = int(datetime(2026, 12, 5, 10, tzinfo=UTC).timestamp())

INBOX = {"id": "m-inbox", "name": "Inbox", "parentId": None, "role": "inbox"}
PARENT = {"id": "m-parent", "name": "Parent", "parentId": None, "role": None}
CHILD = {"id": "m-child", "name": "Child", "parentId": "m-parent", "role": None}


class FakeBackup:
    """A backup directory written straight through the store and state, no JMAP involved."""

    def __init__(self, destination: Path) -> None:
        self.destination = destination
        self.store = Store(destination)
        self.db = StateDB(state_db_path(destination))

    def close(self) -> None:
        self.db.close()

    def mailboxes(self, rows: Iterable[dict], account: str = ACCOUNT) -> None:
        path = self.store.container_index_path(account, "mail", "mailboxes")
        atomic_write_json(self.store.absolute(path), list(rows))

    def email(
        self,
        item_id: str,
        raw: bytes,
        *,
        mailboxes: Iterable[str],
        keywords: Iterable[str] = (),
        received: str = RECEIVED,
        sender: str | None = "bob@example.com",
        compress: bool = False,
        account: str = ACCOUNT,
        deleted: bool = False,
    ) -> str:
        digest, relpath = put_bytes(self.store, account, raw, compress=compress)
        meta = {
            "mailboxIds": {mailbox: True for mailbox in mailboxes},
            "keywords": {keyword: True for keyword in keywords},
            "receivedAt": received,
            "from": [{"name": None, "email": sender}] if sender else [],
        }
        self.db.upsert_item(account, "Email", item_id, path=relpath, sha256=digest, meta=meta)
        if deleted:
            self.db.tombstone_items(account, "Email", [item_id])
        return digest

    def json_object(
        self, data_type: str, item_id: str, relpath: str, wire: dict, meta: dict
    ) -> None:
        atomic_write_json(self.store.absolute(relpath), wire)
        self.db.upsert_item(ACCOUNT, data_type, item_id, path=relpath, sha256="0" * 64, meta=meta)

    def containers(self, area: str, name: str, rows: list[dict]) -> None:
        path = self.store.container_index_path(ACCOUNT, area, name)
        atomic_write_json(self.store.absolute(path), rows)


def read_json(path: Path):
    return json.loads(path.read_text())
