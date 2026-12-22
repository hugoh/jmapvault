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
``api_failures`` maps a method name to a method error type. ``unauthorized_blobs``
answers 401 for those downloads and ``reject_after`` maps a method name to the number
of calls served before it answers 401 (``www_authenticate`` is the challenge sent).
``api_calls`` and ``downloads``` record what was requested.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from functools import partial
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
    version: int = 1
    change_log: list[tuple[int, str, str, str]] = field(default_factory=list)
    expired_before: int = 0

    @property
    def email_state(self) -> str:
        return f"es{self.version}"

    @property
    def mailbox_state(self) -> str:
        return f"ms{self.version}"

    def record(self, data_type: str, kind: str, object_id: str) -> None:
        self.version += 1
        self.change_log.append((self.version, data_type, kind, object_id))


class FakeJMAPServer:
    def __init__(self, *, max_objects_in_get: int = 500) -> None:
        self.max_objects_in_get = max_objects_in_get
        self.accounts: dict[str, FakeAccount] = {}
        self.add_account("A1", "alice@example.com", {MAIL: {}})
        self.add_account("A2", "shared@example.com", {MAIL: {}}, is_personal=False)
        self.failing_blobs: set[str] = set()
        self.api_failures: dict[str, str] = {}
        self.unauthorized_blobs: set[str] = set()
        self.reject_after: dict[str, int] = {}
        self.rejected: list[str] = []
        self.www_authenticate = 'Basic realm="jmap"'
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
        account.record("Email", "created", email.id)
        return email

    def email(self, account_id: str, email_id: str) -> FakeEmail:
        return next(e for e in self.accounts[account_id].emails if e.id == email_id)

    def set_keywords(self, account_id: str, email_id: str, keywords: list[str]) -> None:
        self.email(account_id, email_id).keywords = dict.fromkeys(keywords, True)
        self.accounts[account_id].record("Email", "updated", email_id)

    def move_email(self, account_id: str, email_id: str, mailboxes: list[str]) -> None:
        self.email(account_id, email_id).mailbox_ids = dict.fromkeys(mailboxes, True)
        self.accounts[account_id].record("Email", "updated", email_id)

    def destroy_email(self, account_id: str, email_id: str) -> None:
        account = self.accounts[account_id]
        account.emails.remove(self.email(account_id, email_id))
        account.record("Email", "destroyed", email_id)

    def add_mailbox(
        self,
        account_id: str,
        mailbox_id: str,
        name: str,
        *,
        parent_id: str | None = None,
        role: str | None = None,
    ) -> None:
        account = self.accounts[account_id]
        account.mailboxes.append(
            {"id": mailbox_id, "name": name, "parentId": parent_id, "role": role, "sortOrder": 5}
        )
        account.record("Mailbox", "created", mailbox_id)

    def rename_mailbox(self, account_id: str, mailbox_id: str, name: str) -> None:
        account = self.accounts[account_id]
        next(m for m in account.mailboxes if m["id"] == mailbox_id)["name"] = name
        account.record("Mailbox", "updated", mailbox_id)

    def expire_changes_before(self, account_id: str, state: str) -> None:
        """Make ``*/changes`` fail with ``cannotCalculateChanges`` for older states."""
        self.accounts[account_id].expired_before = int(state[2:])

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
        if blob_id in self.unauthorized_blobs:
            return self._unauthorized()
        if blob_id in self.failing_blobs:
            return httpx.Response(404, text="gone")
        account = self.accounts[match["account"]]
        for email in account.emails:
            if email.blob_id == blob_id:
                return httpx.Response(200, content=email.raw)
        return httpx.Response(404, text="no such blob")

    def _unauthorized(self) -> httpx.Response:
        return httpx.Response(401, headers={"WWW-Authenticate": self.www_authenticate})

    def _api_response(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        for name, _arguments, _call_id in body["methodCalls"]:
            if name in self.reject_after:
                if self.reject_after[name] <= 0:
                    self.rejected.append(name)
                    return self._unauthorized()
                self.reject_after[name] -= 1
        responses = [self._dispatch(call) for call in body["methodCalls"]]
        # json.dumps escapes non-ASCII, so tests can send unpaired surrogates.
        return httpx.Response(
            200,
            content=json.dumps({"methodResponses": responses, "sessionState": "s1"}).encode(),
            headers={"Content-Type": "application/json"},
        )

    def _dispatch(self, call: list[Any]) -> list[Any]:
        name, arguments, call_id = call
        self.api_calls.append((name, arguments))
        if name in self.api_failures:
            return ["error", {"type": self.api_failures[name]}, call_id]
        handler = {
            "Mailbox/get": self._mailbox_get,
            "Email/get": self._email_get,
            "Email/query": self._email_query,
            "Email/changes": partial(self._changes, "Email"),
            "Mailbox/changes": partial(self._changes, "Mailbox"),
        }.get(name)
        account = self.accounts.get(arguments.get("accountId"))
        if handler is None or account is None:
            return ["error", {"type": "unknownMethod"}, call_id]
        if name.endswith("/changes") and int(arguments["sinceState"][2:]) < account.expired_before:
            return ["error", {"type": "cannotCalculateChanges"}, call_id]
        return [name, {"accountId": account.id, **handler(account, arguments)}, call_id]

    def _changes(
        self, data_type: str, account: FakeAccount, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        since = int(arguments["sinceState"][2:])
        limit = arguments.get("maxChanges") or 10**9
        pending = [
            entry for entry in account.change_log if entry[0] > since and entry[1] == data_type
        ]
        page, rest = pending[:limit], pending[limit:]
        prefix = "es" if data_type == "Email" else "ms"
        new_version = page[-1][0] if rest else account.version
        result: dict[str, Any] = {
            "oldState": arguments["sinceState"],
            "newState": f"{prefix}{new_version}",
            "hasMoreChanges": bool(rest),
            "created": [],
            "updated": [],
            "destroyed": [],
        }
        for _, _, kind, object_id in page:
            result[kind].append(object_id)
        return result

    def _mailbox_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        listed = [
            {
                **mailbox,
                "totalEmails": sum(1 for e in account.emails if e.mailbox_ids.get(mailbox["id"])),
            }
            for mailbox in account.mailboxes
        ]
        return {"state": account.mailbox_state, "list": listed, "notFound": []}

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
