"""``FakeJMAPServer`` extended with contacts, Sieve, identities, vacation and quotas.

Account ``A1`` advertises every capability below; ``A2`` stays mail-only. Remove an
entry from ``server.accounts["A1"].capabilities`` to simulate a server without it.
Address books, cards and Sieve scripts share the account's version counter and
change log with mail, so ``expire_changes_before`` forces ``cannotCalculateChanges``
for ``ContactCard`` and ``AddressBook`` too; calendars and events (the experimental
calendars capability, advertised for ``A1``) do the same for ``CalendarEvent`` and
``Calendar``.
"""

import json
import re
from typing import Any

import httpx

from tests.fake_jmap import CONTACTS, DOWNLOAD_RE, MAIL, FakeAccount, FakeJMAPServer

SIEVE = "urn:ietf:params:jmap:sieve"
SUBMISSION = "urn:ietf:params:jmap:submission"
VACATION = "urn:ietf:params:jmap:vacationresponse"
QUOTA = "urn:ietf:params:jmap:quota"
MASKED_EMAIL = "https://www.fastmail.com/dev/maskedemail"
CALENDARS = "urn:ietf:params:jmap:calendars"
PIM_CAPABILITIES = (CONTACTS, SIEVE, SUBMISSION, VACATION, QUOTA, CALENDARS)

STATE_PREFIXES = {"ContactCard": "cs", "AddressBook": "as", "CalendarEvent": "ce", "Calendar": "cl"}


class FakePimServer(FakeJMAPServer):
    def __init__(self, *, max_objects_in_get: int = 500) -> None:
        super().__init__(max_objects_in_get=max_objects_in_get)
        self.accounts["A1"].capabilities.update({urn: {} for urn in PIM_CAPABILITIES})
        self.address_books: dict[str, list[dict[str, Any]]] = {"A1": []}
        self.cards: dict[str, dict[str, dict[str, Any]]] = {"A1": {}}
        self.calendars: dict[str, list[dict[str, Any]]] = {"A1": []}
        self.events: dict[str, dict[str, dict[str, Any]]] = {"A1": {}}
        self.sieve_scripts: dict[str, dict[str, dict[str, Any]]] = {"A1": {}}
        self.sieve_blobs: dict[str, bytes] = {}
        self.identities: dict[str, list[dict[str, Any]]] = {"A1": []}
        self.vacation: dict[str, dict[str, Any]] = {
            "A1": {"id": "singleton", "isEnabled": False, "subject": None, "textBody": None}
        }
        self.quotas: dict[str, list[dict[str, Any]]] = {"A1": []}
        self.masked_emails: dict[str, list[dict[str, Any]]] = {"A1": []}
        self.using_seen: list[list[str]] = []
        self._pim_counter = 0
        self._handlers = {
            "AddressBook/get": self._address_book_get,
            "AddressBook/changes": self._pim_changes("AddressBook"),
            "ContactCard/get": self._card_get,
            "ContactCard/query": self._card_query,
            "ContactCard/changes": self._pim_changes("ContactCard"),
            "Calendar/get": self._calendar_get,
            "Calendar/changes": self._pim_changes("Calendar"),
            "CalendarEvent/get": self._event_get,
            "CalendarEvent/query": self._event_query,
            "CalendarEvent/changes": self._pim_changes("CalendarEvent"),
            "SieveScript/get": self._sieve_get,
            "Identity/get": self._identity_get,
            "VacationResponse/get": self._vacation_get,
            "Quota/get": self._quota_get,
            "MaskedEmail/get": self._masked_email_get,
        }

    def _next(self) -> int:
        self._pim_counter += 1
        return self._pim_counter

    @staticmethod
    def contact_state(account: FakeAccount) -> str:
        return f"cs{account.version}"

    @staticmethod
    def address_book_state(account: FakeAccount) -> str:
        return f"as{account.version}"

    def add_address_book(self, account_id: str, book_id: str, name: str) -> None:
        self.address_books[account_id].append(
            {"id": book_id, "name": name, "isDefault": not self.address_books[account_id]}
        )
        self.accounts[account_id].record("AddressBook", "created", book_id)

    def add_contact(
        self,
        account_id: str,
        full_name: str,
        *,
        books: list[str] | None = None,
        **fields: Any,
    ) -> str:
        card_id = f"c{self._next()}"
        self.cards[account_id][card_id] = {
            "id": card_id,
            "@type": "Card",
            "version": "1.0",
            "uid": f"urn:uuid:{card_id}",
            "addressBookIds": dict.fromkeys(books or ["ab1"], True),
            "name": {"full": full_name},
            **fields,
        }
        self.accounts[account_id].record("ContactCard", "created", card_id)
        return card_id

    def update_contact(self, account_id: str, card_id: str, **fields: Any) -> None:
        self.cards[account_id][card_id].update(fields)
        self.accounts[account_id].record("ContactCard", "updated", card_id)

    def destroy_contact(self, account_id: str, card_id: str) -> None:
        del self.cards[account_id][card_id]
        self.accounts[account_id].record("ContactCard", "destroyed", card_id)

    @staticmethod
    def event_state(account: FakeAccount) -> str:
        return f"ce{account.version}"

    @staticmethod
    def calendar_state(account: FakeAccount) -> str:
        return f"cl{account.version}"

    def add_calendar(self, account_id: str, calendar_id: str, name: str) -> None:
        self.calendars[account_id].append(
            {"id": calendar_id, "name": name, "isDefault": not self.calendars[account_id]}
        )
        self.accounts[account_id].record("Calendar", "created", calendar_id)

    def add_event(
        self,
        account_id: str,
        title: str,
        *,
        calendars: list[str] | None = None,
        **fields: Any,
    ) -> str:
        event_id = f"v{self._next()}"
        self.events[account_id][event_id] = {
            "id": event_id,
            "@type": "Event",
            "uid": f"uid-{event_id}",
            "calendarIds": dict.fromkeys(calendars or ["cal1"], True),
            "title": title,
            "start": "2026-03-01T10:00:00",
            "duration": "PT1H",
            "timeZone": "Europe/Paris",
            **fields,
        }
        self.accounts[account_id].record("CalendarEvent", "created", event_id)
        return event_id

    def update_event(self, account_id: str, event_id: str, **fields: Any) -> None:
        self.events[account_id][event_id].update(fields)
        self.accounts[account_id].record("CalendarEvent", "updated", event_id)

    def destroy_event(self, account_id: str, event_id: str) -> None:
        del self.events[account_id][event_id]
        self.accounts[account_id].record("CalendarEvent", "destroyed", event_id)

    def add_sieve_script(
        self, account_id: str, script_id: str, name: str, content: bytes, *, active: bool = False
    ) -> None:
        blob_id = f"sb{self._next()}"
        self.sieve_blobs[blob_id] = content
        self.sieve_scripts[account_id][script_id] = {
            "id": script_id,
            "name": name,
            "blobId": blob_id,
            "isActive": active,
        }

    def replace_sieve_content(self, account_id: str, script_id: str, content: bytes) -> None:
        blob_id = f"sb{self._next()}"
        self.sieve_blobs[blob_id] = content
        self.sieve_scripts[account_id][script_id]["blobId"] = blob_id

    def remove_sieve_script(self, account_id: str, script_id: str) -> None:
        del self.sieve_scripts[account_id][script_id]

    def session(self) -> dict[str, Any]:
        session = super().session()
        session["capabilities"].update({urn: {} for urn in PIM_CAPABILITIES})
        session["primaryAccounts"] = {MAIL: "A1", **dict.fromkeys(PIM_CAPABILITIES, "A1")}
        return session

    def _download_response(self, request: httpx.Request, **groups: str) -> httpx.Response:
        match = DOWNLOAD_RE.match(str(request.url))
        assert match
        blob_id = match["blob"]
        if re.fullmatch(r"sb\d+", blob_id):
            self.downloads.append(blob_id)
            if blob_id in self.failing_blobs or blob_id not in self.sieve_blobs:
                return httpx.Response(404, text="no such blob")
            return httpx.Response(200, content=self.sieve_blobs[blob_id])
        return super()._download_response(request, **groups)

    def _dispatch(self, call: list[Any]) -> list[Any]:
        name, arguments, call_id = call
        handler = self._handlers.get(name)
        if handler is None:
            return super()._dispatch(call)
        self.api_calls.append((name, arguments))
        if name in self.api_failures:
            return ["error", {"type": self.api_failures[name]}, call_id]
        account = self.accounts.get(arguments.get("accountId"))
        if account is None:
            return ["error", {"type": "accountNotFound"}, call_id]
        if name.endswith("/changes") and int(arguments["sinceState"][2:]) < account.expired_before:
            return ["error", {"type": "cannotCalculateChanges"}, call_id]
        return [name, {"accountId": account.id, **handler(account, arguments)}, call_id]

    def _pim_changes(self, data_type: str):
        def handle(account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
            result = self._changes(data_type, account, arguments)
            result["newState"] = STATE_PREFIXES[data_type] + result["newState"][2:]
            return result

        return handle

    def _address_book_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "state": self.address_book_state(account),
            "list": self.address_books[account.id],
            "notFound": [],
        }

    def _card_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        cards = self.cards[account.id]
        wanted = list(cards) if arguments["ids"] is None else arguments["ids"]
        return {
            "state": self.contact_state(account),
            "list": [cards[card_id] for card_id in wanted if card_id in cards],
            "notFound": [card_id for card_id in wanted if card_id not in cards],
        }

    def _card_query(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        ordered = sorted(self.cards[account.id], key=lambda card_id: int(card_id[1:]))
        position = arguments.get("position", 0)
        limit = min(arguments.get("limit") or self.max_objects_in_get, self.max_objects_in_get)
        result: dict[str, Any] = {
            "queryState": f"q-{self.contact_state(account)}",
            "canCalculateChanges": False,
            "position": position,
            "ids": ordered[position : position + limit],
        }
        if arguments.get("calculateTotal"):
            result["total"] = len(ordered)
        return result

    def _calendar_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "state": self.calendar_state(account),
            "list": self.calendars[account.id],
            "notFound": [],
        }

    def _event_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        events = self.events[account.id]
        wanted = list(events) if arguments["ids"] is None else arguments["ids"]
        return {
            "state": self.event_state(account),
            "list": [events[event_id] for event_id in wanted if event_id in events],
            "notFound": [event_id for event_id in wanted if event_id not in events],
        }

    def _event_query(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        ordered = sorted(self.events[account.id], key=lambda event_id: int(event_id[1:]))
        position = arguments.get("position", 0)
        limit = min(arguments.get("limit") or self.max_objects_in_get, self.max_objects_in_get)
        result: dict[str, Any] = {
            "queryState": f"q-{self.event_state(account)}",
            "canCalculateChanges": False,
            "position": position,
            "ids": ordered[position : position + limit],
        }
        if arguments.get("calculateTotal"):
            result["total"] = len(ordered)
        return result

    def _sieve_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "state": f"ss{account.version}",
            "list": list(self.sieve_scripts[account.id].values()),
            "notFound": [],
        }

    def _identity_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"state": "is1", "list": self.identities[account.id], "notFound": []}

    def _vacation_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"state": "vs1", "list": [self.vacation[account.id]], "notFound": []}

    def _quota_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"state": "qs1", "list": self.quotas[account.id], "notFound": []}

    def _masked_email_get(self, account: FakeAccount, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"state": "ms1", "list": self.masked_emails[account.id], "notFound": []}

    def _api_response(self, request: httpx.Request) -> httpx.Response:
        self.using_seen.append(json.loads(request.content)["using"])
        return super()._api_response(request)
