"""A small in-memory JMAP server for respx-based tests.

Usage:

    server = FakeJMAPServer()
    server.add_email("A1", b"raw message", mailboxes=["inbox"])
    with respx.mock:
        server.install()
        ...  # run code that talks to https://mail.example.com

The server serves the session document, ``/jmap/api`` (dispatching on each
method name in ``methodCalls``) and the blob download URL. Mutable fields let
tests inject faults: ``failing_blobs`` makes a download return 404 and
``api_failures`` maps a method name to a method error type. ``api_calls`` and
``downloads`` record what was requested.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import respx

BASE = "https://mail.example.com"
SESSION_URL = f"{BASE}/.well-known/jmap"
API_URL = f"{BASE}/jmap/api"
DOWNLOAD_RE = re.compile(
    rf"^{re.escape(BASE)}/jmap/download/(?P<account>[^/]+)/(?P<blob>[^/]+)/.*$"
)
MAIL = "urn:ietf:params:jmap:mail"
CONTACTS = "urn:ietf:params:jmap:contacts"
CORE = "urn:ietf:params:jmap:core"


@dataclass
class FakeEmail:
    id: str
    blob_id: str
    raw: bytes
    mailbox_ids: dict[str, bool]
    keywords: dict[str, bool]
    received_at: str
    subject: str
    sender: str
    thread_id: str

    def to_wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "blobId": self.blob_id,
            "threadId": self.thread_id,
            "mailboxIds": self.mailbox_ids,
            "keywords": self.keywords,
            "receivedAt": self.received_at,
            "size": len(self.raw),
            "subject": self.subject,
            "from": [{"name": None, "email": self.sender}],
        }


@dataclass
class FakeAccount:
    id: str
    name: str
    capabilities: dict[str, Any]
    is_personal: bool = True
    is_read_only: bool = False
    mailboxes: list[dict[str, Any]] = field(default_factory=list)
    emails: list[FakeEmail] = field(default_factory=list)
    email_state: str = "es1"
    mailbox_state: str = "ms1"


class FakeJMAPServer:
    def __init__(self, *, max_objects_in_get: int = 500) -> None:
        self.max_objects_in_get = max_objects_in_get
        self.accounts: dict[str, FakeAccount] = {}
        self.add_account("A1", "alice@example.com", {MAIL: {}})
        self.add_account("A2", "shared@example.com", {MAIL: {}}, is_personal=False)
        self.failing_blobs: set[str] = set()
        self.api_failures: dict[str, str] = {}
        self.api_calls: list[tuple[str, dict[str, Any]]] = []
        self.downloads: list[str] = []
        self._counter = 0

    def add_account(
        self,
        account_id: str,
        name: str,
        capabilities: dict[str, Any],
        *,
        is_personal: bool = True,
    ) -> FakeAccount:
        account = FakeAccount(account_id, name, capabilities, is_personal=is_personal)
        if MAIL in capabilities:
            account.mailboxes = [
                {"id": "inbox", "name": "Inbox", "parentId": None, "role": "inbox", "sortOrder": 1},
                {
                    "id": "archive",
                    "name": "Archive",
                    "parentId": None,
                    "role": "archive",
                    "sortOrder": 2,
                },
            ]
        self.accounts[account_id] = account
        return account

    def add_email(
        self,
        account_id: str,
        raw: bytes,
        *,
        mailboxes: list[str] | None = None,
        keywords: list[str] | None = None,
        received_at: str | None = None,
        subject: str | None = None,
        sender: str = "bob@example.com",
    ) -> FakeEmail:
        self._counter += 1
        number = self._counter
        email = FakeEmail(
            id=f"e{number}",
            blob_id=f"b{number}",
            raw=raw,
            mailbox_ids=dict.fromkeys(mailboxes or ["inbox"], True),
            keywords=dict.fromkeys(keywords or [], True),
            received_at=received_at or f"2026-01-{number:02d}T10:00:00Z",
            subject=subject or f"Subject {number}",
            sender=sender,
            thread_id=f"t{number}",
        )
        account = self.accounts[account_id]
        account.emails.append(email)
        account.email_state = f"es{len(account.emails) + 1}"
        return email

    @staticmethod
    def sha256_of(raw: bytes) -> str:
        return hashlib.sha256(raw).hexdigest()

    def session(self) -> dict[str, Any]:
        return {
            "capabilities": {
                CORE: {
                    "maxObjectsInGet": self.max_objects_in_get,
                    "maxConcurrentRequests": 4,
                },
                MAIL: {},
            },
            "accounts": {
                account.id: {
                    "name": account.name,
                    "isPersonal": account.is_personal,
                    "isReadOnly": account.is_read_only,
                    "accountCapabilities": account.capabilities,
                }
                for account in self.accounts.values()
            },
            "primaryAccounts": {MAIL: "A1"},
            "username": "alice@example.com",
            "apiUrl": API_URL,
            "downloadUrl": f"{BASE}/jmap/download/{{accountId}}/{{blobId}}/{{name}}",
            "uploadUrl": f"{BASE}/jmap/upload/{{accountId}}",
            "eventSourceUrl": f"{BASE}/jmap/events",
            "state": "s1",
        }

    def install(self, router: Any = respx) -> None:
        router.get(SESSION_URL).mock(side_effect=lambda request: self._session_response())
        router.post(API_URL).mock(side_effect=self._api_response)
        router.get(url__regex=DOWNLOAD_RE).mock(side_effect=self._download_response)

    def methods_called(self) -> list[str]:
        return [name for name, _ in self.api_calls]

    def _session_response(self) -> httpx.Response:
        return httpx.Response(200, json=self.session())

    def _download_response(self, request: httpx.Request, **_groups: str) -> httpx.Response:
        match = DOWNLOAD_RE.match(str(request.url))
        assert match
        blob_id = match["blob"]
        self.downloads.append(blob_id)
        if blob_id in self.failing_blobs:
            return httpx.Response(404, text="gone")
        account = self.accounts[match["account"]]
        for email in account.emails:
            if email.blob_id == blob_id:
                return httpx.Response(200, content=email.raw)
        return httpx.Response(404, text="no such blob")

    def _api_response(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        responses = [self._dispatch(call) for call in body["methodCalls"]]
        return httpx.Response(200, json={"methodResponses": responses, "sessionState": "s1"})

    def _dispatch(self, call: list[Any]) -> list[Any]:
        name, arguments, call_id = call
        self.api_calls.append((name, arguments))
        if name in self.api_failures:
            return ["error", {"type": self.api_failures[name]}, call_id]
        handler = {
            "Mailbox/get": self._mailbox_get,
            "Email/get": self._email_get,
            "Email/query": self._email_query,
        }.get(name)
        account = self.accounts.get(arguments.get("accountId"))
        if handler is None or account is None:
            return ["error", {"type": "unknownMethod"}, call_id]
        return [name, {"accountId": account.id, **handler(account, arguments)}, call_id]

    def _mailbox_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"state": account.mailbox_state, "list": account.mailboxes, "notFound": []}

    def _email_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        ids = arguments["ids"]
        by_id = {email.id: email for email in account.emails}
        wanted = list(by_id) if ids is None else ids
        properties = arguments.get("properties")
        listed = []
        for email_id in wanted:
            if email_id not in by_id:
                continue
            wire = by_id[email_id].to_wire()
            if properties is not None:
                wire = {key: value for key, value in wire.items() if key in {"id", *properties}}
            listed.append(wire)
        not_found = [email_id for email_id in wanted if email_id not in by_id]
        return {"state": account.email_state, "list": listed, "notFound": not_found}

    def _email_query(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        ordered = sorted(account.emails, key=lambda email: (email.received_at, email.id))
        position = arguments.get("position", 0)
        limit = min(arguments.get("limit") or self.max_objects_in_get, self.max_objects_in_get)
        result: dict[str, Any] = {
            "queryState": f"q-{account.email_state}",
            "canCalculateChanges": False,
            "position": position,
            "ids": [email.id for email in ordered[position : position + limit]],
        }
        if arguments.get("calculateTotal"):
            result["total"] = len(ordered)
        return result
