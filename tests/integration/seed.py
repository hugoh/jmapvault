"""Raw-JMAP helpers that create and mutate data on a real Stalwart server.

Deliberately independent of jmapvault and jmaplib: they are the test oracle.
"""

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any

import httpx

JMAP = "urn:ietf:params:jmap:"
STALWART_URN = "urn:stalwart:jmap"
MAIL = f"{JMAP}mail"
CONTACTS = f"{JMAP}contacts"
CALENDARS = f"{JMAP}calendars"
SIEVE = f"{JMAP}sieve"
USING = [f"{JMAP}core", MAIL, CONTACTS, CALENDARS, SIEVE, STALWART_URN]
USER_PASSWORD = "it-user-password-1"


class JmapCallError(RuntimeError):
    pass


def _check(method: str, response: dict[str, Any]) -> dict[str, Any]:
    for key in ("notCreated", "notUpdated", "notDestroyed"):
        if response.get(key):
            raise JmapCallError(f"{method} {key}: {json.dumps(response[key])}")
    return response


class JmapSession:
    def __init__(self, base_url: str, username: str, password: str) -> None:
        self.http = httpx.Client(base_url=base_url, auth=(username, password), timeout=60)
        self.session = self.http.get("/jmap/session").raise_for_status().json()

    def close(self) -> None:
        self.http.close()

    def call(self, method: str, args: dict[str, Any], *, using: list[str] | None = None) -> dict:
        body = {"using": using or USING, "methodCalls": [[method, args, "c"]]}
        response = self.http.post("/jmap/", json=body).raise_for_status().json()
        name, result, _ = response["methodResponses"][0]
        if name == "error":
            raise JmapCallError(f"{method}: {json.dumps(result)}")
        return _check(method, result)


class StalwartAdmin(JmapSession):
    def create_user(self, name: str, password: str = USER_PASSWORD, domain: str = "itest.local"):
        domain_id = self._domain_id(domain)
        self.call(
            "x:Account/set",
            {
                "create": {
                    "u": {
                        "@type": "User",
                        "name": name,
                        "domainId": domain_id,
                        "credentials": {"0": {"@type": "Password", "secret": password}},
                        "roles": {"@type": "User"},
                    }
                }
            },
        )
        return f"{name}@{domain}", password

    def _domain_id(self, domain: str) -> str:
        listing = self.call("x:Domain/get", {"ids": None})["list"]
        return next(item["id"] for item in listing if item["name"] == domain)


def build_message(subject: str, body: str, *, sender: str, recipient: str, index: int) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message["Date"] = format_datetime(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=index))
    message["Message-ID"] = f"<{uuid.uuid4()}@itest.local>"
    message.set_content(body)
    return message.as_bytes()


@dataclass
class Seeded:
    mailboxes: dict[str, str] = field(default_factory=dict)
    emails: dict[str, str] = field(default_factory=dict)
    cards: dict[str, str] = field(default_factory=dict)
    address_book_id: str = ""
    script_id: str = ""
    event_ids: list[str] = field(default_factory=list)
    calendar_id: str = ""


class JmapUser(JmapSession):
    def __init__(self, base_url: str, username: str, password: str) -> None:
        super().__init__(base_url, username, password)
        self.username = username
        self.account_id: str = self.session["primaryAccounts"][MAIL]

    @property
    def capabilities(self) -> set[str]:
        return set(self.session["accounts"][self.account_id]["accountCapabilities"])

    def call(self, method: str, args: dict[str, Any], *, using: list[str] | None = None) -> dict:
        return super().call(method, {"accountId": self.account_id, **args}, using=using)

    def upload(self, data: bytes, content_type: str = "message/rfc822") -> str:
        url = self.session["uploadUrl"].replace("{accountId}", self.account_id)
        response = self.http.post(url, content=data, headers={"Content-Type": content_type})
        return response.raise_for_status().json()["blobId"]

    def create_mailbox(self, name: str, parent_id: str | None = None) -> str:
        args = {"create": {"m": {"name": name, "parentId": parent_id}}}
        return self.call("Mailbox/set", args)["created"]["m"]["id"]

    def inbox_id(self) -> str:
        listing = self.call("Mailbox/get", {"ids": None})["list"]
        return next(box["id"] for box in listing if box["role"] == "inbox")

    def import_email(
        self,
        subject: str,
        body: str,
        mailbox_ids: list[str],
        *,
        index: int = 0,
        keywords: list[str] | None = None,
    ) -> str:
        raw = build_message(
            subject, body, sender="sender@example.org", recipient=self.username, index=index
        )
        blob_id = self.upload(raw)
        created = self.call(
            "Email/import",
            {
                "emails": {
                    "e": {
                        "blobId": blob_id,
                        "mailboxIds": {mailbox: True for mailbox in mailbox_ids},
                        "keywords": {keyword: True for keyword in keywords or []},
                        "receivedAt": (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=index))
                        .isoformat()
                        .replace("+00:00", "Z"),
                    }
                }
            },
        )
        return created["created"]["e"]["id"]

    def update_email(self, email_id: str, patch: dict[str, Any]) -> None:
        self.call("Email/set", {"update": {email_id: patch}})

    def destroy_email(self, email_id: str) -> None:
        self.call("Email/set", {"destroy": [email_id]})

    def create_address_book(self, name: str) -> str:
        args = {"create": {"b": {"name": name}}}
        return self.call("AddressBook/set", args, using=[f"{JMAP}core", CONTACTS])["created"]["b"][
            "id"
        ]

    def default_address_book_id(self) -> str:
        listing = self.call("AddressBook/get", {"ids": None}, using=[f"{JMAP}core", CONTACTS])
        defaults = [book for book in listing["list"] if book.get("isDefault")]
        return (defaults or listing["list"])[0]["id"]

    def create_card(self, address_book_id: str, full_name: str, email: str) -> str:
        card = {
            "@type": "Card",
            "version": "1.0",
            "kind": "individual",
            "addressBookIds": {address_book_id: True},
            "name": {"full": full_name},
            "emails": {"e1": {"address": email}},
        }
        created = self.call(
            "ContactCard/set", {"create": {"c": card}}, using=[f"{JMAP}core", CONTACTS]
        )
        return created["created"]["c"]["id"]

    def update_card(self, card_id: str, patch: dict[str, Any]) -> None:
        self.call("ContactCard/set", {"update": {card_id: patch}}, using=[f"{JMAP}core", CONTACTS])

    def destroy_card(self, card_id: str) -> None:
        self.call("ContactCard/set", {"destroy": [card_id]}, using=[f"{JMAP}core", CONTACTS])

    def create_sieve_script(self, name: str, text: str) -> str:
        blob_id = self.upload(text.encode(), "application/sieve")
        created = self.call(
            "SieveScript/set",
            {"create": {"s": {"name": name, "blobId": blob_id}}},
            using=[f"{JMAP}core", SIEVE],
        )
        return created["created"]["s"]["id"]

    def create_calendar(self, name: str) -> str:
        created = self.call(
            "Calendar/set",
            {"create": {"k": {"name": name}}},
            using=[f"{JMAP}core", CALENDARS],
        )
        return created["created"]["k"]["id"]

    def create_event(self, calendar_id: str, title: str, start: str) -> str:
        event = {
            "@type": "Event",
            "calendarIds": {calendar_id: True},
            "uid": str(uuid.uuid4()),
            "title": title,
            "start": start,
            "duration": "PT1H",
            "timeZone": "UTC",
            "updated": "2026-01-01T00:00:00Z",
        }
        created = self.call(
            "CalendarEvent/set", {"create": {"v": event}}, using=[f"{JMAP}core", CALENDARS]
        )
        return created["created"]["v"]["id"]

    def destroy_event(self, event_id: str) -> None:
        self.call("CalendarEvent/set", {"destroy": [event_id]}, using=[f"{JMAP}core", CALENDARS])


MAILBOX_NAMES = ("Projects", "Receipts", "Travel")
SUBJECT_COUNT = 20


def seed_account(user: JmapUser) -> Seeded:
    seeded = Seeded()
    seeded.mailboxes["Inbox"] = user.inbox_id()
    for name in MAILBOX_NAMES:
        seeded.mailboxes[name] = user.create_mailbox(name)
    seeded.mailboxes["Projects/Alpha"] = user.create_mailbox("Alpha", seeded.mailboxes["Projects"])
    placement = [
        seeded.mailboxes["Inbox"],
        seeded.mailboxes["Projects"],
        seeded.mailboxes["Receipts"],
        seeded.mailboxes["Travel"],
        seeded.mailboxes["Projects/Alpha"],
    ]
    for index in range(SUBJECT_COUNT):
        subject = f"Seed message {index:02d}"
        keywords = ["$seen"] if index % 2 == 0 else []
        if index % 5 == 0:
            keywords.append("$flagged")
        seeded.emails[subject] = user.import_email(
            subject,
            f"Body of message {index}\n",
            [placement[index % len(placement)]],
            index=index,
            keywords=keywords,
        )
    seeded.emails["Shared message"] = user.import_email(
        "Shared message",
        "I live in two mailboxes\n",
        [seeded.mailboxes["Inbox"], seeded.mailboxes["Projects"]],
        index=100,
    )
    if CONTACTS in user.capabilities:
        seeded.address_book_id = user.default_address_book_id()
        for name in ("Ada Lovelace", "Grace Hopper", "Alan Turing"):
            seeded.cards[name] = user.create_card(
                seeded.address_book_id, name, f"{name.split()[0].lower()}@example.org"
            )
    if SIEVE in user.capabilities:
        seeded.script_id = user.create_sieve_script(
            "seed-filter",
            'require ["fileinto"];\n'
            'if header :contains "subject" "invoice" { fileinto "Receipts"; }\n',
        )
    if CALENDARS in user.capabilities:
        seeded.calendar_id = user.create_calendar("Seed calendar")
        seeded.event_ids = [
            user.create_event(seeded.calendar_id, "Standup", "2026-03-02T09:00:00"),
            user.create_event(seeded.calendar_id, "Planning", "2026-03-03T14:00:00"),
        ]
    return seeded
