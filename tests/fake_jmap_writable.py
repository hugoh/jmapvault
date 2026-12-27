"""``FakePimServer`` that also takes uploads, ``/set`` and ``Email/import``.

It enforces what a restore has to cope with: ``uid`` is unique per account, mailbox names
are unique under a parent and roles in an account, blobs must exist, and server-set
properties are refused. ``set_refusals`` maps a method to a ``SetError`` for every object.
"""

import json
import re
from typing import Any

import httpx

from tests.fake_jmap import BASE, DOWNLOAD_RE, FakeAccount, FakeEmail
from tests.fake_jmap_pim import FakePimServer

UPLOAD_RE = re.compile(rf"^{re.escape(BASE)}/jmap/upload/(?P<account>[^/]+)$")
UNIQUE_UID = {"ContactCard": "addressBookIds", "CalendarEvent": "calendarIds"}


class FakeWritableServer(FakePimServer):
    def __init__(self) -> None:
        super().__init__()
        self.uploads: dict[str, bytes] = {}
        self.upload_types: dict[str, str | None] = {}
        self.set_refusals: dict[str, dict[str, Any]] = {}
        self._handlers.update(
            {
                "Email/import": self._email_import,
                "Email/set": self._email_set,
                "Mailbox/set": self._mailbox_set,
                "AddressBook/set": self._container_set("AddressBook", self.address_books),
                "Calendar/set": self._container_set("Calendar", self.calendars),
                "ContactCard/set": self._object_set("ContactCard", self.cards),
                "CalendarEvent/set": self._object_set("CalendarEvent", self.events),
                "SieveScript/set": self._sieve_set,
                "Identity/set": self._identity_set,
                "VacationResponse/set": self._vacation_set,
            }
        )

    def install(self, router: Any = None) -> None:
        import respx

        router = router or respx
        super().install(router)
        router.post(url__regex=UPLOAD_RE).mock(side_effect=self._upload)

    def add_blob(self, data: bytes) -> str:
        blob_id = f"up{self._next()}"
        self.uploads[blob_id] = data
        return blob_id

    def calls(self, method: str) -> list[dict[str, Any]]:
        return [arguments for name, arguments in self.api_calls if name == method]

    def writes(self) -> list[str]:
        return [name for name in self.methods_called() if name.endswith(("/set", "/import"))]

    def _upload(self, request: httpx.Request, **_groups: str) -> httpx.Response:
        blob_id = self.add_blob(request.content)
        self.upload_types[blob_id] = request.headers.get("content-type")
        return httpx.Response(
            201, json={"accountId": "A1", "blobId": blob_id, "type": "x", "size": 1}
        )

    def _download_response(self, request: httpx.Request, **groups: str) -> httpx.Response:
        match = DOWNLOAD_RE.match(str(request.url))
        assert match
        if match["blob"] in self.uploads and match["blob"] not in self.failing_blobs:
            self.downloads.append(match["blob"])
            return httpx.Response(200, content=self.uploads[match["blob"]])
        return super()._download_response(request, **groups)

    def _email_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        result = super()._email_get(account, arguments)
        if "messageId" in (arguments.get("properties") or []):
            for row in result["list"]:
                raw = self.email(account.id, row["id"]).raw
                row["messageId"] = [
                    m.decode() for m in re.findall(rb"(?im)^message-id: *<([^>]+)>", raw)
                ] or None
        return result

    def _results(
        self, method: str, arguments: dict[str, Any], create: Any, update: Any = None, key="create"
    ):
        result: dict[str, Any] = {"newState": "x"}
        for source, handler, done, refused in (
            (arguments.get(key), create, "created", "notCreated"),
            (arguments.get("update"), update, "updated", "notUpdated"),
        ):
            result[done], result[refused] = {}, {}
            for name, wire in (source or {}).items():
                error = self.set_refusals.get(method)
                answer = error or handler(name, wire)
                bucket = refused if answer and "type" in answer else done
                result[bucket][name] = answer
        return result

    def _email_import(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        def create(_name, wire):
            if wire["blobId"] not in self.uploads:
                return {"type": "blobNotFound"}
            known = {mailbox["id"] for mailbox in account.mailboxes}
            if not wire["mailboxIds"] or not wire["mailboxIds"].keys() <= known:
                return {"type": "invalidProperties", "properties": ["mailboxIds"]}
            email: FakeEmail = self.add_email(
                account.id,
                self.uploads[wire["blobId"]],
                mailboxes=list(wire["mailboxIds"]),
                keywords=list(wire["keywords"]),
                received_at=wire["receivedAt"],
            )
            return {"id": email.id}

        return self._results("Email/import", arguments, create, key="emails")

    def _email_set(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        def update(email_id, patch):
            email = self.email(account.id, email_id)
            email.mailbox_ids = patch["mailboxIds"]
            email.keywords = patch["keywords"]

        return self._results("Email/set", arguments, None, update)

    def _mailbox_set(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        def create(_name, wire):
            for mailbox in account.mailboxes:
                if (mailbox["parentId"], mailbox["name"]) == (wire["parentId"], wire["name"]):
                    return {"type": "alreadyExists", "existingId": mailbox["id"]}
            if wire.get("role") == "refused":
                return {"type": "invalidProperties", "properties": ["role"]}
            mailbox_id = f"new{self._next()}"
            self.add_mailbox(
                account.id,
                mailbox_id,
                wire["name"],
                parent_id=wire["parentId"],
                role=wire.get("role"),
            )
            return {"id": mailbox_id}

        return self._results("Mailbox/set", arguments, create)

    def _container_set(self, object_type: str, rows: dict[str, list[dict[str, Any]]]):
        def handle(account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
            def create(_name, wire):
                container_id = f"new{self._next()}"
                rows[account.id].append({"id": container_id, "isDefault": False, **wire})
                return {"id": container_id}

            return self._results(f"{object_type}/set", arguments, create)

        return handle

    def _object_set(self, object_type: str, objects: dict[str, dict[str, dict[str, Any]]]):
        prefix = "c" if object_type == "ContactCard" else "v"

        def refusal(account_id: str, wire: dict[str, Any]) -> dict[str, Any] | None:
            for name in ("id", "isOrigin", "utcStart"):
                if name in wire:
                    return {"type": "invalidProperties", "properties": [name]}
            for blob_id in re.findall(r'"blobId": "([^"]+)"', json.dumps(wire)):
                if blob_id not in self.uploads:
                    return {"type": "blobNotFound", "notFound": [blob_id]}
            return None

        def handle(account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
            mine = objects[account.id]

            def create(_name, wire):
                if any(other["uid"] == wire["uid"] for other in mine.values()):
                    return {"type": "invalidProperties", "properties": ["uid"]}
                if error := refusal(account.id, wire):
                    return error
                object_id = f"{prefix}{self._next()}"
                mine[object_id] = {"id": object_id, **wire}
                return {"id": object_id}

            def update(object_id, patch):
                if error := refusal(account.id, patch):
                    return error
                for key, value in patch.items():
                    if value is None:
                        mine[object_id].pop(key, None)
                    else:
                        mine[object_id][key] = value
                return None

            return self._results(f"{object_type}/set", arguments, create, update)

        return handle

    def _sieve_set(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        def create(_name, wire):
            script_id = f"s{self._next()}"
            self.add_sieve_script(account.id, script_id, wire["name"], self.uploads[wire["blobId"]])
            return {"id": script_id}

        def update(script_id, patch):
            self.replace_sieve_content(account.id, script_id, self.uploads[patch["blobId"]])

        return self._results("SieveScript/set", arguments, create, update)

    def _identity_set(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        def create(_name, wire):
            identity_id = f"i{self._next()}"
            self.identities[account.id].append({"id": identity_id, **wire})
            return {"id": identity_id}

        def update(identity_id, patch):
            next(i for i in self.identities[account.id] if i["id"] == identity_id).update(patch)

        return self._results("Identity/set", arguments, create, update)

    def _vacation_set(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        def update(_name, patch):
            self.vacation[account.id].update(patch)

        return self._results("VacationResponse/set", arguments, None, update)
